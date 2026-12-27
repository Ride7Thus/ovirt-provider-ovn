# Copyright 2026 the ovirt-provider-ovn contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA
#
# Refer to the README and COPYING files for full details of the license

from __future__ import absolute_import

import logging
import uuid
from collections import namedtuple
from datetime import datetime
from netaddr import IPAddress
from netaddr import IPNetwork
import constants as ovnconst
import neutron.gateway_scheduler as gw_scheduler
import neutron.ip as ip_utils
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.mappers.ports import PortMapper
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.mappers.floating_ips import FloatingipMapper
from neutron.mappers.floating_ips import FloatingIP
from neutron.api.base import NeutronApiBase
from neutron.api.base import address_allocation_lock
from ovirt_provider_config_common import distributed_floating_ip


# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member


def _utc_timestamp():
    return datetime.utcnow().isoformat()


FloatingIpTarget = namedtuple(
    'FloatingIpTarget', ['port_id', 'router_id', 'logical_ip']
)


FloatingIpNatChange = namedtuple(
    'FloatingIpNatChange',
    ['floatingip', 'nat', 'logical_port', 'external_mac', 'new_values'],
)


_unmapped_chassis_warned = set()


def _optional(value):
    """The value of an optional column: python-ovs reads it as a list."""
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value or None


class FloatingIpsApi(NeutronApiBase):
    """Floating IPs."""

    def _list_router_floatingip_lsps(self, router_id):
        return [
            lsp
            for lsp in self._list_floatingip_lsps()
            if lsp.external_ids.get(FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID)
            == str(router_id)
        ]

    def _validate_router_has_no_floatingips(self, router_id):
        floatingips = self._list_router_floatingip_lsps(router_id)
        if floatingips:
            raise ConflictError(
                f'Router {router_id} is used by floating IPs '
                f'{", ".join(sorted(lsp.name for lsp in floatingips))}'
            )

    def _validate_gateway_change_keeps_floatingips(
        self, router_id, existing_gw_lsp_id, new_network_id
    ):
        existing_network_id = str(
            self._get_port_network(
                self.ovn_north.get_lsp(lsp_id=existing_gw_lsp_id)
            ).uuid
        )
        if new_network_id != existing_network_id:
            self._validate_router_has_no_floatingips(router_id)

    def _get_floatingip_port_network_id(self, floatingip_lsp):
        port_id = floatingip_lsp.external_ids.get(
            FloatingipMapper.OVN_FLOATINGIP_PORT_ID
        )
        try:
            port = self.ovn_north.get_lsp(lsp_id=port_id)
        except ElementNotFoundError:
            return None
        return str(self._get_port_network(port).uuid)

    def _validate_interface_not_used_by_floatingips(self, router_id, lsp):
        lr = self.ovn_north.get_lr(lr_id=router_id)
        gw_lsp_id = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        floatingips = self._list_router_floatingip_lsps(router_id)
        if str(lsp.name) != str(gw_lsp_id):
            network_id = str(self._get_port_network(lsp).uuid)
            floatingips = [
                fip
                for fip in floatingips
                if self._get_floatingip_port_network_id(fip) == network_id
            ]
        if floatingips:
            raise ConflictError(
                f'Router interface {lsp.name} is required by floating IPs '
                f'{", ".join(sorted(fip.name for fip in floatingips))}'
            )

    # Floating IPs
    #
    # A floating IP is stored as an (unbound) logical switch port on the
    # external network, holding the floating address statically. When it is
    # associated with a port, a dnat_and_snat NAT entry is added to the router
    # that connects the port's subnet to the floating IP network.

    def _is_floating_ip_port(self, port_row):
        return (
            port_row.external_ids.get(FloatingipMapper.OVN_FLOATINGIP_MARKER)
            == 'true'
        )

    def _list_floatingip_lsps(self):
        return [
            lsp
            for ls in self.ovn_north.list_ls()
            for lsp in ls.ports
            if self._is_floating_ip_port(lsp)
        ]

    def _get_floatingip_lsp(self, floatingip_id):
        try:
            lsp = self.ovn_north.get_lsp(lsp_id=floatingip_id)
        except (ElementNotFoundError, BadRequestError):
            lsp = None
        if lsp is None or not self._is_floating_ip_port(lsp):
            raise ElementNotFoundError(
                f'Floating IP {floatingip_id} does not exist'
            )
        return lsp

    def _get_floatingip(self, lsp):
        floatingip_port = None
        port_id = lsp.external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
        if port_id:
            try:
                floatingip_port = self._get_network_port(
                    self.ovn_north.get_lsp(lsp_id=port_id)
                )
            except ElementNotFoundError:
                floatingip_port = None
        ls = self._get_port_network(lsp)
        return FloatingIP(
            floatingip=lsp,
            floatingip_network=ls,
            floatingip_subnet=self._get_dhcp(lsp, ls),
            floatingip_port=floatingip_port,
        )

    @FloatingipMapper.map_to_rest
    def list_floatingips(self):
        return [
            self._get_floatingip(lsp) for lsp in self._list_floatingip_lsps()
        ]

    @FloatingipMapper.map_to_rest
    def get_floatingip(self, floatingip_id):
        return self._get_floatingip(self._get_floatingip_lsp(floatingip_id))

    def _get_floatingip_subnet(self, network_id):
        subnet = self.ovn_north.get_dhcp(ls_id=network_id)
        if subnet is None:
            raise BadRequestError(
                f'Network {network_id} has no subnet to allocate floating IPs'
            )
        if IPNetwork(subnet.cidr).version != SubnetMapper.IP_VERSION_4:
            raise BadRequestError('Floating IPs require an IPv4 subnet')
        return subnet

    def _get_floatingip_target(
        self,
        floatingip_network_id,
        port_id,
        floatingip_id=None,
        fixed_ip_address=None,
    ):
        """
        Validates that port_id can be associated with a floating IP on
        floatingip_network_id and returns where the NAT entry has to go.
        As in Neutron, a port with several IPv4 addresses needs
        fixed_ip_address, and each address has at most one floating IP
        (docs/specs/multiple_fixed_ips.md).
        """
        port = self._wait_for_dynamic_address(
            self.ovn_north.get_lsp(lsp_id=port_id)
        )
        if (
            not self._is_port_ovirt_controlled(port)
            or self._is_floating_ip_port(port)
            or self._is_lb_health_check_port(port)
            or port.type == ovnconst.LSP_TYPE_ROUTER
        ):
            raise BadRequestError(
                f'Port {port_id} can not be associated with a floating IP'
            )
        port_ip = self._floatingip_port_address(port, fixed_ip_address)

        subnet = self._get_dhcp(port, self._get_port_network(port))
        router_id = (
            self._get_subnet_gateway_router_id(subnet) if subnet else None
        )
        if not router_id:
            raise BadRequestError(
                f'Subnet of port {port_id} is not connected to a router'
            )
        lr = self.ovn_north.get_lr(lr_id=router_id)
        gw_port_id = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        gw_network_id = (
            str(
                self._get_port_network(
                    self.ovn_north.get_lsp(lsp_id=gw_port_id)
                ).uuid
            )
            if gw_port_id
            else None
        )
        if gw_network_id != str(floatingip_network_id):
            raise BadRequestError(
                f'Router {router_id} has no external gateway on '
                f'floating IP network {floatingip_network_id}'
            )
        gw_lrp = self.ovn_north.get_lrp(lsp_id=gw_port_id)
        if not self._ensure_gateway_chassis(gw_lrp.name, router_id):
            raise BadRequestError(
                f'The external gateway of router {router_id} is not bound '
                'to a gateway chassis. Set ovn-gateway-chassis in the '
                '[NETWORK] section of the provider configuration'
            )

        for other in self._list_floatingip_lsps():
            if (
                other.name != floatingip_id
                and other.external_ids.get(
                    FloatingipMapper.OVN_FLOATINGIP_PORT_ID
                )
                == str(port.name)
                and self._floatingip_fixed_ip(other, port) == port_ip
            ):
                raise ConflictError(
                    f'Fixed IP {port_ip} of port {port_id} already has '
                    f'floating IP {other.name}'
                )

        return FloatingIpTarget(
            port_id=str(port.name), router_id=str(lr.uuid), logical_ip=port_ip
        )

    @staticmethod
    def _floatingip_port_address(port, fixed_ip_address):
        """The IPv4 address of port a floating IP is associated with."""
        port_id = port.name
        addresses = [
            str(IPAddress(ip))
            for ip in ip_utils.get_port_ips(port)
            if ip_utils.get_ip_version(ip) == 'ip4'
        ]
        if fixed_ip_address:
            address = str(IPAddress(fixed_ip_address))
            if address not in addresses:
                raise BadRequestError(
                    f'Port {port_id} does not have fixed ip '
                    f'{fixed_ip_address}'
                )
            return address
        if not addresses:
            raise BadRequestError(f'Port {port_id} has no IPv4 address')
        if len(addresses) > 1:
            raise BadRequestError(
                f'Port {port_id} has multiple fixed IPv4 addresses. Must '
                'provide a specific IPv4 address when assigning a floating IP'
            )
        return addresses[0]

    def _floatingip_fixed_ip(self, floatingip_lsp, port=None):
        """
        The address of its port a floating IP is associated with: the one
        stored at the association, else the logical_ip of its NAT entry,
        else the first IPv4 address of port (floating IPs associated before
        ports had several addresses).
        """
        stored = floatingip_lsp.external_ids.get(
            FloatingipMapper.OVN_FLOATINGIP_FIXED_IP
        )
        if stored:
            return str(IPAddress(stored))
        nat = self._get_floatingip_nat_row(floatingip_lsp)
        if nat is not None:
            return str(IPAddress(nat.logical_ip))
        return next(
            (
                str(IPAddress(ip))
                for ip in (ip_utils.get_port_ips(port) if port else [])
                if ip_utils.get_ip_version(ip) == 'ip4'
            ),
            None,
        )

    def _port_floatingip_fixed_ips(self, port):
        """The addresses of port that floating IPs are associated with."""
        return {
            address
            for address in (
                self._floatingip_fixed_ip(lsp, port)
                for lsp in self._list_floatingip_lsps()
                if lsp.external_ids.get(
                    FloatingipMapper.OVN_FLOATINGIP_PORT_ID
                )
                == str(port.name)
            )
            if address
        }

    def _is_lb_vip_port_id(self, port_id):
        if not port_id:
            return False
        try:
            port = self.ovn_north.get_lsp(lsp_id=port_id)
        except (ElementNotFoundError, BadRequestError):
            return False
        return self._is_lb_vip_port(port)

    def _add_floatingip_nat(
        self, floatingip_ip, target, transaction, external_mac=None
    ):
        """
        Add the dnat_and_snat entry of the floating IP; with external_mac it
        is distributed: NATed on the chassis of the target port.
        """
        # A floating IP of a load balancer VIP is no NAT entry, but one more
        # VIP of the load balancer (LbSyncCommand)
        if self._is_lb_vip_port_id(target.port_id):
            return
        self.ovn_north.add_nat(
            lr_id=target.router_id,
            nat_type=ovnconst.NAT_BOTH,
            external_ip=floatingip_ip,
            logical_ip=target.logical_ip,
            logical_port=target.port_id if external_mac else None,
            external_mac=external_mac,
            transaction=transaction,
        )

    def _is_distributable(self, floatingip_network):
        """
        Whether floating IPs of the network are distributed: with
        ovn-distributed-floating-ip, on a network with a physical network,
        which the chassis of the VMs can reach.
        """
        return (
            distributed_floating_ip()
            and self._get_physical_network(floatingip_network) is not None
        )

    def _distributed_nat_mac(
        self, floatingip_network, target, external_ids, new_values, reserved=()
    ):
        """
        The external_mac of the floating IP's NAT entry for target, None
        when the entry is centralized or there is none (load balancer VIP).
        A floating IP keeps its MAC for its lifetime, in its external_ids;
        one that has none yet gets a new one in new_values, unique among the
        ports, the NAT entries and the reserved MACs.
        """
        if not self._is_distributable(
            floatingip_network
        ) or self._is_lb_vip_port_id(target.port_id):
            return None
        mac = external_ids.get(FloatingipMapper.OVN_FLOATINGIP_EXTERNAL_MAC)
        if not mac:
            mac = ip_utils.random_unique_mac(
                self.ovn_north.list_lsp(),
                self.ovn_north.list_lrp(),
                self.ovn_north.list_nats(),
                reserved,
            )
            new_values[FloatingipMapper.OVN_FLOATINGIP_EXTERNAL_MAC] = mac
        return mac

    def _remove_floatingip_nat(self, floatingip_lsp, transaction):
        router_id = floatingip_lsp.external_ids.get(
            FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID
        )
        floatingip_ip = ip_utils.get_port_ip(floatingip_lsp)
        if not router_id or not floatingip_ip:
            return
        if self._is_lb_vip_port_id(
            floatingip_lsp.external_ids.get(
                FloatingipMapper.OVN_FLOATINGIP_PORT_ID
            )
        ):
            return
        try:
            self.ovn_north.get_lr(lr_id=router_id)
        except ElementNotFoundError:
            return
        self.ovn_north.remove_nat(
            lr_id=router_id,
            nat_type=ovnconst.NAT_BOTH,
            match_ip=floatingip_ip,
            transaction=transaction,
        )

    def _set_floatingip_external_ids(
        self, floatingip_lsp, transaction, values=None, remove_keys=()
    ):
        values = dict(values or {})
        values[FloatingipMapper.OVN_FLOATINGIP_UPDATE_TS] = _utc_timestamp()
        transaction.add(
            self.idl.db_set(
                ovnconst.TABLE_LSP,
                floatingip_lsp.uuid,
                (ovnconst.ROW_LSP_EXTERNAL_IDS, values),
            )
        )
        for key in remove_keys:
            transaction.add(
                self.idl.db_remove(
                    ovnconst.TABLE_LSP,
                    floatingip_lsp.uuid,
                    ovnconst.ROW_LSP_EXTERNAL_IDS,
                    key,
                    if_exists=True,
                )
            )

    def _disassociate_floatingip(
        self, floatingip_lsp, transaction, values=None
    ):
        self._remove_floatingip_nat(floatingip_lsp, transaction)
        # A single external_ids write: a db_set following a db_remove on the
        # same column in one transaction would restore the removed keys.
        self._set_floatingip_external_ids(
            floatingip_lsp,
            transaction,
            values=values,
            remove_keys=(
                FloatingipMapper.OVN_FLOATINGIP_PORT_ID,
                FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID,
                FloatingipMapper.OVN_FLOATINGIP_FIXED_IP,
            ),
        )

    @FloatingipMapper.validate_add
    @FloatingipMapper.map_from_rest
    @FloatingipMapper.map_to_rest
    def add_floatingip(
        self,
        network_id,
        port_id=None,
        description=None,
        floating_ip_address=None,
        fixed_ip_address=None,
        **kwargs,
    ):
        network = self.ovn_north.get_ls(ls_id=network_id)
        subnet = self._get_floatingip_subnet(network_id)
        floatingip_id = str(uuid.uuid4())
        now = _utc_timestamp()
        external_ids = {
            FloatingipMapper.OVN_FLOATINGIP_MARKER: 'true',
            PortMapper.OVN_NIC_NAME: (
                FloatingipMapper.FLOATINGIP_PREFIX + floatingip_id
            ),
            PortMapper.OVN_DEVICE_OWNER: (
                FloatingipMapper.DEVICE_OWNER_FLOATING_IP
            ),
            PortMapper.OVN_DEVICE_ID: floatingip_id,
            FloatingipMapper.OVN_FLOATINGIP_DESCRIPTION: description or '',
            FloatingipMapper.OVN_FLOATINGIP_CREATE_TS: now,
            FloatingipMapper.OVN_FLOATINGIP_UPDATE_TS: now,
        }
        target = (
            self._get_floatingip_target(
                str(network.uuid), port_id, fixed_ip_address=fixed_ip_address
            )
            if port_id
            else None
        )
        if target:
            external_ids.update(self._association_external_ids(target))

        # The address is picked by the provider, so allocation and commit
        # have to be serialized to avoid handing out the same address twice.
        with address_allocation_lock:
            floatingip_ip = self._allocate_ip_address(
                network, subnet, floating_ip_address
            )
            mac = ip_utils.random_unique_mac(
                self.ovn_north.list_lsp(), self.ovn_north.list_lrp()
            )
            nat_mac = (
                self._distributed_nat_mac(
                    network,
                    target,
                    external_ids,
                    external_ids,
                    reserved=(mac,),
                )
                if target
                else None
            )
            with self.tx_manager.transaction() as tx:
                self.ovn_north.add_floatingip(
                    floatingip_id,
                    str(network.uuid),
                    addresses=[f'{mac} {floatingip_ip}'],
                    external_ids=external_ids,
                    transaction=tx,
                )
                if target:
                    self._add_floatingip_nat(
                        floatingip_ip, target, tx, external_mac=nat_mac
                    )
                    self._sync_load_balancers_of_ports([target.port_id], tx)
        return self._get_floatingip(self._get_floatingip_lsp(floatingip_id))

    @FloatingipMapper.validate_update
    @FloatingipMapper.map_from_rest
    @FloatingipMapper.map_to_rest
    def update_floatingip(self, floatingip_id, **kwargs):
        lsp = self._get_floatingip_lsp(floatingip_id)
        values = {}
        if kwargs.get('description') is not None:
            values[FloatingipMapper.OVN_FLOATINGIP_DESCRIPTION] = kwargs[
                'description'
            ]
        old_port_id = lsp.external_ids.get(
            FloatingipMapper.OVN_FLOATINGIP_PORT_ID
        )
        with self.tx_manager.transaction() as tx:
            if 'port_id' not in kwargs:
                self._set_floatingip_external_ids(lsp, tx, values)
            elif kwargs['port_id'] is None:
                self._disassociate_floatingip(lsp, tx, values)
            else:
                network = self._get_port_network(lsp)
                target = self._get_floatingip_target(
                    str(network.uuid),
                    kwargs['port_id'],
                    floatingip_id=lsp.name,
                    fixed_ip_address=kwargs.get('fixed_ip_address'),
                )
                if not self._is_floatingip_associated_with(lsp, target):
                    self._remove_floatingip_nat(lsp, tx)
                    self._add_floatingip_nat(
                        ip_utils.get_port_ip(lsp),
                        target,
                        tx,
                        external_mac=self._distributed_nat_mac(
                            network, target, lsp.external_ids, values
                        ),
                    )
                values.update(self._association_external_ids(target))
                self._set_floatingip_external_ids(lsp, tx, values)
            self._sync_load_balancers_of_ports(
                [old_port_id, kwargs.get('port_id')], tx
            )
        return self._get_floatingip(self._get_floatingip_lsp(floatingip_id))

    @staticmethod
    def _association_external_ids(target):
        return {
            FloatingipMapper.OVN_FLOATINGIP_PORT_ID: target.port_id,
            FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID: target.router_id,
            FloatingipMapper.OVN_FLOATINGIP_FIXED_IP: target.logical_ip,
        }

    def _is_floatingip_associated_with(self, floatingip_lsp, target):
        """
        Whether the floating IP is associated with target as it is: the
        same port and router, and a NAT entry, if any, on the same address.
        A NAT entry left on an old address of the port is rewritten.
        """
        external_ids = floatingip_lsp.external_ids
        if not (
            external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
            == target.port_id
            and external_ids.get(FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID)
            == target.router_id
        ):
            return False
        nat = self._get_floatingip_nat_row(floatingip_lsp)
        if nat is not None:
            return str(IPAddress(nat.logical_ip)) == target.logical_ip
        stored = external_ids.get(FloatingipMapper.OVN_FLOATINGIP_FIXED_IP)
        return not stored or str(IPAddress(stored)) == target.logical_ip

    def delete_floatingip(self, floatingip_id):
        lsp = self._get_floatingip_lsp(floatingip_id)
        with self.tx_manager.transaction() as tx:
            self._remove_floatingip_nat(lsp, tx)
            self.ovn_north.remove_lsp(str(lsp.name), transaction=tx)
            self._sync_load_balancers_of_ports(
                [
                    lsp.external_ids.get(
                        FloatingipMapper.OVN_FLOATINGIP_PORT_ID
                    )
                ],
                tx,
            )

    def _plan_floatingip_nats(self, chassis_rows=None):
        """
        The NAT entries of associated floating IPs to be made distributed or
        centralized according to ovn-distributed-floating-ip
        (docs/specs/gateway_scheduler.md, "Reconciliation", step 4), as
        FloatingIpNatChange. Only centralized entries are distributed, and
        only entries with the floating IP's own MAC are centralized: entries
        distributed by others are left alone. With chassis_rows, a warning
        is logged for a distributed floating IP whose port is requested on a
        chassis without the physical network.
        """
        changes = []
        reserved = set()
        for lsp in self._list_floatingip_lsps():
            change = self._plan_floatingip_nat(lsp, reserved, chassis_rows)
            if change:
                changes.append(change)
        return changes

    def _plan_floatingip_nat(self, lsp, reserved, chassis_rows):
        external_ids = lsp.external_ids
        port_id = external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
        nat = self._get_floatingip_nat_row(lsp)
        if nat is None:
            return None
        current_mac = _optional(nat.external_mac)
        current_port = _optional(nat.logical_port)
        stored = external_ids.get(FloatingipMapper.OVN_FLOATINGIP_EXTERNAL_MAC)
        network = self._get_port_network(lsp)
        if self._is_distributable(network):
            if current_mac and current_mac != stored:
                return None
            self._warn_unmapped_chassis(lsp, port_id, network, chassis_rows)
            new_values = {}
            mac = self._distributed_nat_mac(
                network,
                FloatingIpTarget(port_id, None, None),
                external_ids,
                new_values,
                reserved,
            )
            reserved.add(mac)
            if current_mac == mac and current_port == port_id:
                return None
            return FloatingIpNatChange(lsp, nat, port_id, mac, new_values)
        if stored and current_mac == stored:
            return FloatingIpNatChange(lsp, nat, None, None, {})
        return None

    def _get_floatingip_nat_row(self, lsp):
        """The dnat_and_snat entry of an associated floating IP, or None."""
        external_ids = lsp.external_ids
        router_id = external_ids.get(FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID)
        port_id = external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
        floatingip_ip = ip_utils.get_port_ip(lsp)
        if not (router_id and port_id and floatingip_ip):
            return None
        if self._is_lb_vip_port_id(port_id):
            return None
        try:
            lr = self.ovn_north.get_lr(lr_id=router_id)
        except ElementNotFoundError:
            return None
        return next(
            (
                nat
                for nat in lr.nat
                if nat.type == ovnconst.NAT_BOTH
                and nat.external_ip == floatingip_ip
            ),
            None,
        )

    def _warn_unmapped_chassis(self, lsp, port_id, network, chassis_rows):
        """
        Log a warning when the floating IP's port is requested on a chassis
        that does not map the physical network of the floating IP network:
        the distributed floating IP does not work while the VM runs there.
        Each floating IP, chassis and network is logged once.
        """
        if not chassis_rows:
            return
        try:
            port = self.ovn_north.get_lsp(lsp_id=port_id)
        except (ElementNotFoundError, BadRequestError):
            return
        requested = port.options.get(PortMapper.OVN_REQUESTED_CHASSIS)
        chassis = next(
            (
                row
                for row in chassis_rows
                if requested and requested in (row.name, row.hostname)
            ),
            None,
        )
        physical_network = self._get_physical_network(network)
        if chassis is None or physical_network in (
            gw_scheduler.physical_networks(chassis)
        ):
            return
        key = (str(lsp.name), chassis.name, physical_network)
        if key in _unmapped_chassis_warned:
            return
        _unmapped_chassis_warned.add(key)
        logging.warning(
            'Floating IP %s is distributed, but its port %s is requested on '
            'chassis %s, which does not map physical network %s in '
            'ovn-bridge-mappings: the floating IP does not work there',
            lsp.name,
            port_id,
            chassis.name,
            physical_network,
        )

    def _write_floatingip_nat(self, change, transaction):
        """Write a FloatingIpNatChange; the new MAC is kept by the IP."""
        nat_uuid = change.nat.uuid
        if change.external_mac:
            transaction.add(
                self.idl.db_set(
                    ovnconst.TABLE_NAT,
                    nat_uuid,
                    (ovnconst.ROW_NAT_LOGICAL_PORT, change.logical_port),
                    (ovnconst.ROW_NAT_EXTERNAL_MAC, change.external_mac),
                )
            )
        else:
            for column in (
                ovnconst.ROW_NAT_LOGICAL_PORT,
                ovnconst.ROW_NAT_EXTERNAL_MAC,
            ):
                transaction.add(
                    self.idl.db_clear(ovnconst.TABLE_NAT, nat_uuid, column)
                )
        if change.new_values:
            transaction.add(
                self.idl.db_set(
                    ovnconst.TABLE_LSP,
                    change.floatingip.uuid,
                    (ovnconst.ROW_LSP_EXTERNAL_IDS, change.new_values),
                )
            )

    @staticmethod
    def _log_floatingip_nat_changes(changes):
        for change in changes:
            if change.external_mac:
                logging.info(
                    'Floating IP %s distributed to the chassis of port %s',
                    change.floatingip.name,
                    change.logical_port,
                )
            else:
                logging.info(
                    'Floating IP %s centralized on the gateway chassis',
                    change.floatingip.name,
                )

    def _disassociate_port_floatingips(self, port_id, transaction):
        for lsp in self._list_floatingip_lsps():
            if (
                lsp.external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
                == port_id
            ):
                self._disassociate_floatingip(lsp, transaction)
