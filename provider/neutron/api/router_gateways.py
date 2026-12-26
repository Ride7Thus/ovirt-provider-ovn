# Copyright 2017-2021 Red Hat, Inc.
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
from netaddr import IPNetwork
from ovsdbapp.backend.ovs_idl.idlutils import RowNotFound
import constants as ovnconst
import neutron.gateway_scheduler as gw_scheduler
import neutron.ip as ip_utils
import neutron.validation as validate
import ovn_connection
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper
from handlers.base_handler import BadRequestError
from handlers.base_handler import ElementNotFoundError
from ovirt_provider_config import GATEWAY_SCHEDULER_STATIC
from ovirt_provider_config_common import gateway_chassis
from ovirt_provider_config_common import gateway_chassis_max
from ovirt_provider_config_common import gateway_nat_addresses
from ovirt_provider_config_common import gateway_scheduler
from ovndb.ovn_north import lsp_id_from_lrp_name
from neutron.api.base import NeutronApiBase


# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member


class RouterGatewaysApi(NeutronApiBase):
    """Router external gateways, their gateway chassis and SNAT."""

    def _add_external_gateway_to_router(
        self, gateway_ip, gateway_subnet_id, network_id, router_id, transaction
    ):
        if network_id:
            self._add_external_gateway_interface(
                router_id,
                network_id,
                gateway_subnet_id,
                gateway_ip,
                transaction,
            )
            subnet = self.ovn_north.get_dhcp(dhcp_id=gateway_subnet_id)
            self.ovn_north.add_route(
                lrp_id=router_id,
                prefix=ip_utils.get_default_route(subnet),
                nexthop=ip_utils.get_subnet_gateway(subnet),
                transaction=transaction,
            )

    def _resolve_external_gateway(
        self, network_id, gateway_subnet_id, gateway_ip, lr=None
    ):
        """
        Fill in the subnet and the address of an external gateway when the
        request leaves them out, as neutron does: the network's subnet and
        the first free address of it. Sending the router's current gateway
        network again without an address keeps the current address.
        """
        if not network_id:
            return gateway_subnet_id, gateway_ip
        if gateway_subnet_id is None:
            subnet = self.ovn_north.get_dhcp(ls_id=network_id)
            if subnet is None:
                raise BadRequestError(
                    f'Network {network_id} has no subnet for the external '
                    'gateway'
                )
            gateway_subnet_id = str(subnet.uuid)
        if gateway_ip is not None:
            return gateway_subnet_id, gateway_ip

        existing_gw_lsp_id = (
            lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
            if lr
            else None
        )
        if existing_gw_lsp_id:
            existing_subnet_id, existing_ip = self._get_gateway_subnet_and_ip(
                existing_gw_lsp_id
            )
            if existing_subnet_id == gateway_subnet_id:
                return gateway_subnet_id, existing_ip

        subnet = self.ovn_north.get_dhcp(dhcp_id=gateway_subnet_id)
        network = self.ovn_north.get_ls(ls_id=network_id)
        return gateway_subnet_id, self._allocate_ip_address(
            network, subnet, None
        )

    def _get_gateway_subnet_and_ip(self, gateway_lsp_id):
        # The gateway port id is the LSP name, not the OVSDB row uuid
        lsp_name = str(gateway_lsp_id)
        lsp = self.ovn_north.get_lsp(lsp_id=lsp_name)
        subnet = self.ovn_north.get_dhcp(lsp_id=lsp.uuid)
        ip = ip_utils.get_port_ip(lsp, self.ovn_north.get_lrp(lsp_id=lsp_name))
        return str(subnet.uuid), ip

    def _validate_external_gateway(
        self, gateway_ip, gateway_subnet_id, network_id
    ):
        if network_id:
            self._validate_create_routing_lsp_by_subnet(
                network_id, gateway_subnet_id, is_external_gateway=True
            )
            validate.ip_in_subnet(
                gateway_ip, self.ovn_north.get_dhcp(dhcp_id=gateway_subnet_id)
            )
            validate.ip_available_in_network(
                self.ovn_north.get_ls(ls_id=network_id), gateway_ip
            )

    def _is_gateway_unchanged(self, lr, gateway_subnet, gateway_ip):
        existing_gw_lsp_id = lr.external_ids.get(
            RouterMapper.OVN_ROUTER_GATEWAY_PORT
        )
        return bool(
            gateway_subnet
            and existing_gw_lsp_id
            and not self._is_updated_gw_different_than_existing(
                lr, gateway_subnet, gateway_ip, existing_gw_lsp_id
            )
        )

    def _is_updated_gw_different_than_existing(
        self, lr, new_gateway_subnet, new_gateway_ip, existing_lr_gw_lsp_id
    ):
        if not new_gateway_subnet:
            return False
        if not existing_lr_gw_lsp_id:
            return False

        existing_subnet_id, existing_ip = self._get_gateway_subnet_and_ip(
            existing_lr_gw_lsp_id
        )
        return (
            new_gateway_subnet != existing_subnet_id
            or new_gateway_ip != existing_ip
        )

    def _reserve_network_ip(self, network_id, gateway_ip, transaction):
        if not network_id:
            return
        self.ovn_north.update_exclude_ips(
            network_id, reserve=[gateway_ip], transaction=transaction
        )

    def _release_network_ip(self, network_id, ip, transaction):
        self.ovn_north.update_exclude_ips(
            network_id, release=[ip], transaction=transaction
        )

    def _add_external_gateway_interface(
        self, router_id, network_id, gateway_subnet_id, gateway_ip, tx
    ):
        port_ip = '{ip}/{netmask}'.format(
            ip=gateway_ip,
            netmask=ip_utils.get_mask_from_subnet(
                self.ovn_north.get_dhcp(dhcp_id=gateway_subnet_id)
            ),
        )

        lsp_id = self._create_port(
            ovnconst.ROUTER_SWITCH_PORT_NAME,
            network_id,
            transaction=tx,
        )
        lrp_name = self._create_router_port_name(lsp_id)
        mac = ip_utils.random_unique_mac(
            self.ovn_north.list_lsp(), self.ovn_north.list_lrp()
        )
        self.ovn_north.add_lrp(
            router_id, lrp_name, mac=mac, lrp_ip=port_ip, transaction=tx
        )
        self._bind_new_gateway_port(lrp_name, tx, network_id=network_id)
        self._connect_port_to_router(
            lsp_id,
            lrp_name,
            router_id,
            tx,
            name=ovnconst.ROUTER_SWITCH_PORT_NAME,
            is_enabled=True,
            is_external_gateway=True,
        )
        self.ovn_north.db_set(
            ovnconst.TABLE_LR,
            router_id,
            (
                ovnconst.ROW_LR_EXTERNAL_IDS,
                {RouterMapper.OVN_ROUTER_GATEWAY_PORT: str(lsp_id)},
            ),
            transaction=tx,
        )

    def _remove_lr_gw_port(self, lr, ls_id, lrp_ip, transaction):
        self.ovn_north.remove_key_from_column(
            ovnconst.TABLE_LR,
            str(lr.uuid),
            ovnconst.ROW_LR_EXTERNAL_IDS,
            RouterMapper.OVN_ROUTER_GATEWAY_PORT,
            transaction=transaction,
        )
        self.ovn_north.remove_static_route(
            lr, ovnconst.DEFAULT_ROUTE4, transaction=transaction
        )
        self.ovn_north.remove_static_route(
            lr, ovnconst.DEFAULT_ROUTE6, transaction=transaction
        )
        self._release_network_ip(ls_id, lrp_ip, transaction)

    def _bind_new_gateway_port(self, lrp_name, transaction, network_id=None):
        """
        Bind a gateway port created in this transaction to the configured
        gateway chassis, or to the ones the scheduler chooses for the
        external network network_id. The port is not in the IDL cache yet,
        so unlike _ensure_gateway_chassis() this does not look it up.
        """
        self._bind_gateway_port(
            lrp_name,
            lambda: self.ovn_north.get_ls(ls_id=network_id),
            transaction,
        )

    def _ensure_gateway_chassis(self, lrp_name):
        """
        Returns whether the router port is bound to a gateway chassis,
        binding it to the configured or scheduled ones if needed.
        """
        lrp = self.ovn_north.get_lrp(lrp_name=lrp_name)
        if self.ovn_north.lrp_has_gateway_chassis(lrp):
            return True
        return self._bind_gateway_port(
            lrp_name,
            lambda: self._get_port_network(
                self.ovn_north.get_lsp(lsp_id=lsp_id_from_lrp_name(lrp_name))
            ),
        )

    def _bind_gateway_port(self, lrp_name, get_network, transaction=None):
        """
        Bind the port to the chassis of the configured scheduler; returns
        whether there were chassis to bind it to. get_network returns the
        port's external network; it is called only by the schedulers.
        """
        scheduler = gateway_scheduler()
        if scheduler == GATEWAY_SCHEDULER_STATIC:
            chassis = gateway_chassis()
            if chassis:
                self.ovn_north.set_lrp_gateway_chassis(
                    lrp_name, chassis, transaction=transaction
                )
            return bool(chassis)
        chassis = self._schedule_gateway_chassis(scheduler, get_network())
        if chassis:
            self.ovn_north.set_scheduled_gateway_chassis(
                lrp_name,
                chassis,
                {gw_scheduler.SCHEDULER_MARKER: scheduler},
                transaction=transaction,
            )
        return bool(chassis)

    def _schedule_gateway_chassis(self, scheduler, network):
        """
        The chassis the scheduler chooses for a new binding of a gateway
        port on the external network; none without the southbound db.
        """
        chassis_rows = ovn_connection.list_chassis()
        if chassis_rows is None:
            return []
        eligible = gw_scheduler.eligible_chassis(
            chassis_rows,
            self._get_physical_network(network),
            gateway_chassis(),
        )
        return gw_scheduler.schedule(
            scheduler,
            [],
            eligible,
            gateway_chassis_max(),
            gw_scheduler.compute_loads(
                gw_scheduler.ordered_chassis(lrp.gateway_chassis)
                for lrp in self._list_router_ports()
            ),
        )

    def _list_router_ports(self):
        return [lrp for lr in self.ovn_north.list_lr() for lrp in lr.ports]

    def _get_physical_network(self, network):
        localnet = self._get_localnet_lsp(network) if network else None
        if not localnet:
            return None
        return localnet.options.get(ovnconst.LSP_OPTION_NETWORK_NAME)

    def reconcile_gateway_chassis(self):
        """
        Bring the gateway ports of the routers the provider owns in line
        with the scheduler and the southbound chassis
        (docs/specs/gateway_scheduler.md, "Reconciliation"), in one
        transaction. Returns the number of ports changed, None if the
        southbound db is not available and nothing was done. Does nothing
        with the static scheduler.
        """
        scheduler = gateway_scheduler()
        if scheduler == GATEWAY_SCHEDULER_STATIC:
            return 0
        chassis_rows = ovn_connection.list_chassis()
        if chassis_rows is None:
            return None
        allowed = gateway_chassis()
        count = gateway_chassis_max()
        loads = gw_scheduler.compute_loads(
            gw_scheduler.ordered_chassis(lrp.gateway_chassis)
            for lrp in self._list_router_ports()
        )
        networks = {
            str(lsp.name): ls
            for ls in self.ovn_north.list_ls()
            for lsp in ls.ports
        }
        changes = []
        for lr in self.ovn_north.list_lr():
            change = self._plan_gateway_port(
                scheduler, lr, chassis_rows, allowed, count, loads, networks
            )
            if change:
                changes.append(change)
        if not changes:
            return 0
        with self.tx_manager.transaction() as tx:
            for _, lrp_name, _, binding in changes:
                self.ovn_north.set_scheduled_gateway_chassis(
                    lrp_name,
                    binding,
                    {gw_scheduler.SCHEDULER_MARKER: scheduler},
                    transaction=tx,
                )
        for router_id, lrp_name, current, binding in changes:
            logging.info(
                'Router %s: gateway port %s moved from chassis %s to %s',
                router_id,
                lrp_name,
                ','.join(current) or '(none)',
                ','.join(binding),
            )
        return len(changes)

    def _plan_gateway_port(
        self, scheduler, lr, chassis_rows, allowed, count, loads, networks
    ):
        """
        (router id, port name, current chassis, new chassis) for the
        gateway port of the router, None if it is to be left alone. Moves
        the port's binding in loads to the new chassis.
        """
        gw_lsp_id = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        network = networks.get(str(gw_lsp_id)) if gw_lsp_id else None
        if network is None:
            return None
        try:
            lrp = self.ovn_north.get_lrp(lsp_id=gw_lsp_id)
        except (ElementNotFoundError, RowNotFound):
            lrp = None
        if lrp is None:
            logging.warning(
                'Router %s: gateway port of %s not found, not scheduled',
                lr.uuid,
                gw_lsp_id,
            )
            return None
        owner = gw_scheduler.binding_owner(lrp, allowed)
        current = gw_scheduler.ordered_chassis(lrp.gateway_chassis)
        eligible = gw_scheduler.eligible_chassis(
            chassis_rows, self._get_physical_network(network), allowed
        )
        gw_scheduler.update_loads(loads, current, -1)
        binding = gw_scheduler.plan_binding(
            scheduler, owner, current, eligible, count, loads
        )
        gw_scheduler.update_loads(loads, binding or current, 1)
        if binding is None:
            return None
        return str(lr.uuid), lrp.name, current, binding

    @staticmethod
    def _snat_flag_external_ids(enable_snat):
        if enable_snat is None:
            return {}
        return {
            RouterMapper.OVN_ROUTER_ENABLE_SNAT: str(bool(enable_snat)).lower()
        }

    def _set_router_snat_flag(self, router_id, enable_snat, transaction):
        if enable_snat is None:
            return
        self.ovn_north.db_set(
            ovnconst.TABLE_LR,
            router_id,
            (
                ovnconst.ROW_LR_EXTERNAL_IDS,
                self._snat_flag_external_ids(enable_snat),
            ),
            transaction=transaction,
        )

    def _get_router_snat_rules(self, lr):
        """
        The SNAT rules the router should have: every IPv4 subnet attached to
        it is translated to the IPv4 address of its external gateway.
        """
        gw_lsp_id = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        if not gw_lsp_id or not RouterMapper.is_snat_enabled(lr):
            return set()
        gw_lrp = self.ovn_north.get_lrp(lsp_id=gw_lsp_id)
        if not gw_lrp or not gw_lrp.networks:
            return set()
        gw_ip = ip_utils.get_ip_from_cidr(gw_lrp.networks[0])
        if ip_utils.get_ip_version(gw_ip) != 'ip4':
            return set()
        return {
            (gw_ip, str(IPNetwork(network).cidr))
            for lrp in lr.ports
            if lrp.uuid != gw_lrp.uuid
            for network in lrp.networks
            if IPNetwork(network).version == SubnetMapper.IP_VERSION_4
        }

    def _sync_router_snat(self, router_id):
        lr = self.ovn_north.get_lr(lr_id=router_id)
        wanted = self._get_router_snat_rules(lr)
        if wanted:
            gw_lrp = self.ovn_north.get_lrp(
                lsp_id=lr.external_ids[RouterMapper.OVN_ROUTER_GATEWAY_PORT]
            )
            if not self._ensure_gateway_chassis(gw_lrp.name):
                logging.warning(
                    'Router %s has SNAT enabled, but its external gateway '
                    'port %s is not bound to a gateway chassis: set '
                    'ovn-gateway-chassis in the [NETWORK] configuration '
                    'section for SNAT to take effect',
                    router_id,
                    gw_lrp.name,
                )
        existing = {
            (nat.external_ip, str(IPNetwork(nat.logical_ip).cidr))
            for nat in lr.nat
            if nat.type == ovnconst.NAT_SNAT
        }
        if wanted == existing:
            return
        with self.tx_manager.transaction() as tx:
            for _, logical_ip in existing - wanted:
                self.ovn_north.remove_nat(
                    lr_id=router_id,
                    nat_type=ovnconst.NAT_SNAT,
                    match_ip=logical_ip,
                    transaction=tx,
                )
            for external_ip, logical_ip in wanted - existing:
                self.ovn_north.add_nat(
                    lr_id=router_id,
                    nat_type=ovnconst.NAT_SNAT,
                    external_ip=external_ip,
                    logical_ip=logical_ip,
                    transaction=tx,
                )

    def sync_gateway_nat_addresses(self):
        """
        With ovn-gateway-nat-addresses, give the switch ports of existing
        router gateways options:nat-addresses=router, in one transaction;
        returns the names of the ports changed. Without it nothing is
        changed: the provider never set the option before, so a port that
        has it got it from an administrator.
        """
        if not gateway_nat_addresses():
            return []
        lsps = {str(lsp.name): lsp for lsp in self.ovn_north.list_lsp()}
        changed = []
        for lr in self.ovn_north.list_lr():
            lsp = lsps.get(
                str(lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT))
            )
            if lsp is None or lsp.type != ovnconst.LSP_TYPE_ROUTER:
                continue
            if (
                lsp.options.get(ovnconst.LSP_OPTION_NAT_ADDRESSES)
                != ovnconst.NAT_ADDRESSES_ROUTER
            ):
                changed.append(str(lsp.name))
        if not changed:
            return []
        with self.tx_manager.transaction() as tx:
            for name in changed:
                self.ovn_north.db_set(
                    ovnconst.TABLE_LSP,
                    name,
                    (
                        ovnconst.ROW_LSP_OPTIONS,
                        {
                            ovnconst.LSP_OPTION_NAT_ADDRESSES: (
                                ovnconst.NAT_ADDRESSES_ROUTER
                            )
                        },
                    ),
                    transaction=tx,
                )
        return changed

    def list_legacy_router_ports(self):
        """
        (router id, port name) of the router ports named with the legacy
        'lrp' prefix instead of 'lrp-'. ovn-bgp-agent expects 'lrp-': it
        skips such interfaces, and its southbound driver fails on the
        chassisredirect port 'cr-lrp<id>' of such a gateway port.
        """
        return [
            (str(lr.uuid), lrp.name)
            for lr in self.ovn_north.list_lr()
            for lrp in lr.ports
            if lrp.name.startswith(ovnconst.LEGACY_ROUTER_PORT_NAME_PREFIX)
            and not lrp.name.startswith(ovnconst.ROUTER_PORT_NAME_PREFIX)
        ]
