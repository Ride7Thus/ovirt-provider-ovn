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

import contextlib
import logging
import time
import uuid

from netaddr import IPAddress
from netaddr import IPNetwork
from ovsdbapp.backend.ovs_idl.idlutils import RowNotFound

import constants as ovnconst
import neutron.dns as dns
import neutron.ip as ip_utils
import neutron.service_proxy as service_proxy
import neutron.validation as validate
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.mappers.base import RestDataError
from neutron.mappers.networks import NetworkMapper
from neutron.mappers.ports import NetworkPort
from neutron.mappers.ports import PortMapper
from neutron.mappers.security_groups import SecurityGroupMapper
from neutron.mappers.subnets import SubnetMapper
from ovirt_provider_config_common import default_port_security_enabled
from ovirt_provider_config_common import gateway_nat_addresses
from ovirt_provider_config_common import ovs_version_29
from ovndb.ovn_north import optionally_use_transactions
from neutron.api.base import NeutronApiBase
from neutron.api.base import address_allocation_lock


# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member

DYNAMIC_ADDRESS_TIMEOUT = 5.0
DYNAMIC_ADDRESS_POLL_INTERVAL = 0.02


class PortsApi(NeutronApiBase):
    """Ports (OVN logical switch ports)."""

    def _wait_for_dynamic_address(self, lsp):
        """
        Return the port once ovn-northd has given it its dynamic address.

        A port created or updated without an address gets one from
        ovn-northd after the commit. Neutron answers with the address, and
        clients use it right away, e.g. associate a floating IP or attach
        the port to a router, so wait for northd, at most
        DYNAMIC_ADDRESS_TIMEOUT seconds; after that the port is returned
        without the address, as before.
        """
        deadline = time.monotonic() + DYNAMIC_ADDRESS_TIMEOUT
        while self._awaits_dynamic_address(lsp):
            if time.monotonic() >= deadline:
                logging.warning(
                    'Port %s got no dynamic address from ovn-northd within '
                    '%s seconds',
                    lsp.name,
                    DYNAMIC_ADDRESS_TIMEOUT,
                )
                break
            time.sleep(DYNAMIC_ADDRESS_POLL_INTERVAL)
            lsp = self.ovn_north.get_lsp(lsp_id=lsp.name)
        return lsp

    def _wait_for_pending_dynamic_addresses(self, network):
        """
        Return network once ovn-northd has given every port of it that asks
        for a dynamic address its address, waiting at most
        DYNAMIC_ADDRESS_TIMEOUT seconds in all. ovn-northd does not move a
        dynamic address that a static address written later collides with,
        so the provider has to see the dynamic addresses before it picks one
        (docs/specs/multiple_fixed_ips.md, "Allocation").
        """
        deadline = time.monotonic() + DYNAMIC_ADDRESS_TIMEOUT
        while any(self._awaits_dynamic_address(p) for p in network.ports):
            if time.monotonic() >= deadline:
                logging.warning(
                    'Ports of network %s got no dynamic address from '
                    'ovn-northd within %s seconds',
                    network.uuid,
                    DYNAMIC_ADDRESS_TIMEOUT,
                )
                break
            time.sleep(DYNAMIC_ADDRESS_POLL_INTERVAL)
            network = self.ovn_north.get_ls(ls_id=str(network.uuid))
        return network

    @staticmethod
    def _awaits_dynamic_address(lsp):
        return bool(
            lsp.addresses
            and ovnconst.LSP_ADDRESS_TYPE_DYNAMIC in lsp.addresses[0].split()
            and not lsp.dynamic_addresses
        )

    @PortMapper.map_to_rest
    def list_ports(self):
        return [
            self._get_network_port(lsp, ls)
            for ls in self.ovn_north.list_ls()
            for lsp in ls.ports
            if self._is_port_ovirt_controlled(lsp)
        ]

    @PortMapper.map_to_rest
    def get_port(self, port_id):
        return self._get_network_port(
            self.ovn_north.get_lsp(ovirt_lsp_id=port_id)
        )

    @PortMapper.map_to_rest
    def _serialize_port(self, port):
        return port

    def _get_network_port(self, lsp, ls=None):
        if ls is None:
            ls = self._get_port_network(lsp)
        dhcp_options = self._get_dhcp(lsp, ls)
        lrp = self._get_router_port_of(lsp)
        return NetworkPort(lsp=lsp, ls=ls, dhcp_options=dhcp_options, lrp=lrp)

    def _get_router_port_of(self, lsp):
        """
        The Logical_Router_Port a router LSP points to, or None.

        An LSP can point to an LRP that does not exist: versions before
        1.3.1 added a router interface in several transactions, so a request
        that failed in between left such a port behind, and another client
        can change the NB. Such a port is reported without the router's
        address instead of failing every request that lists ports.
        """
        lrp_name = lsp.options.get(ovnconst.LSP_OPTION_ROUTER_PORT)
        if not lrp_name:
            return None
        try:
            return self.ovn_north.get_lrp(lrp_name=lrp_name)
        except RowNotFound:
            return None

    def _get_dhcp(self, lsp, ls):
        dhcp_id = None
        if lsp.dhcpv4_options:
            dhcp_id = lsp.dhcpv4_options[0].uuid
        if lsp.dhcpv6_options:
            dhcp_id = lsp.dhcpv6_options[0].uuid

        if dhcp_id:
            return self.ovn_north.get_dhcp(dhcp_id=dhcp_id)
        else:
            return self.ovn_north.get_dhcp(ls_id=ls.uuid)

    @PortMapper.validate_add
    @PortMapper.map_from_rest
    def add_port(
        self,
        network_id,
        name,
        mac=None,
        is_enabled=None,
        device_id=None,
        device_owner=None,
        fixed_ips=None,
        binding_host=None,
        port_security=None,
        security_groups=None,
        description=None,
        dns_name=None,
    ):
        self._validate_dns_name(network_id, dns_name)
        with self._allocation_lock(
            fixed_ips
        ), self.tx_manager.transaction() as tx:
            port_id = self._create_port(name, network_id, transaction=tx)
            self._update_port_values(
                port_id,
                name,
                is_enabled,
                device_id,
                device_owner,
                binding_host,
                transaction=tx,
                description=description or None,
                dns_name=dns_name or None,
            )
            mac = mac or ip_utils.random_unique_mac(
                self.ovn_north.list_lsp(), self.ovn_north.list_lrp()
            )
            tx.add(
                self.get_update_port_addr_command(
                    port_id,
                    network_id=network_id,
                    mac=mac,
                    fixed_ips=fixed_ips,
                ).build_command()
            )
            port_security = (
                port_security
                if port_security is not None
                else self._get_port_security_from_network(network_id)
            )

            if security_groups is None and port_security:
                security_groups = [SecurityGroupMapper.DEFAULT_PG_NAME]
            elif security_groups is None:
                security_groups = []

            self.update_port_security(tx, port_id, mac, port_security)
            self.ovn_north.add_security_groups_to_port(
                port_id, security_groups, tx
            )
            self._update_port_security_groups_command(
                port_id, security_groups, tx
            )
        lsp = self._wait_for_dynamic_address(
            self.ovn_north.get_lsp(ovirt_lsp_id=port_id)
        )
        if dns_name:
            self.sync_dns(network_id)
        return self._serialize_port(self._get_network_port(lsp))

    @PortMapper.validate_update
    @PortMapper.map_from_rest
    def update_port(
        self,
        port_id,
        network_id=None,
        name=None,
        mac=None,
        is_enabled=None,
        device_id=None,
        device_owner=None,
        fixed_ips=None,
        binding_host=None,
        port_security=None,
        security_groups=None,
        description=None,
        dns_name=None,
    ):
        port = self.ovn_north.get_lsp(ovirt_lsp_id=port_id)
        network_id = self._get_validated_port_network_id(port, network_id)
        self._validate_dns_name(network_id, dns_name)
        current_mac = ip_utils.get_port_mac(port)
        mac = mac or current_mac
        if (fixed_ips is not None or mac != current_mac) and (
            self._is_lb_vip_port(port) or self._is_lb_health_check_port(port)
        ):
            raise ConflictError(
                f'The addresses of port {port_id} are used by a load '
                'balancer and can not be changed'
            )
        if fixed_ips is not None:
            validate.fixed_ips_keep_floating_ip_addresses(
                port_id, fixed_ips, self._port_floatingip_fixed_ips(port)
            )
        with self._allocation_lock(
            fixed_ips
        ), self.tx_manager.transaction() as tx:
            self._update_port_values(
                port.uuid,
                name,
                is_enabled,
                device_id,
                device_owner,
                binding_host,
                transaction=tx,
                description=description,
                dns_name=dns_name or None,
            )
            if dns_name == '' and dns.LSP_NAME in port.external_ids:
                tx.add(
                    self.idl.db_remove(
                        ovnconst.TABLE_LSP,
                        port.uuid,
                        ovnconst.ROW_LSP_EXTERNAL_IDS,
                        dns.LSP_NAME,
                    )
                )
            # Rewriting the addresses without fixed_ips would turn a static
            # address into a dynamic one, so only do it when they change.
            if fixed_ips is not None or mac != current_mac:
                tx.add(
                    self.get_update_port_addr_command(
                        port.name,
                        network_id=network_id,
                        mac=mac,
                        fixed_ips=fixed_ips,
                        port_type=port.type,
                        port=port,
                    ).build_command()
                )
            self.update_port_security(
                tx, port.name, mac, port_security, lsp=port
            )
            self._update_port_security_groups(
                port, security_groups, tx, port_security=port_security
            )
        self._wait_for_dynamic_address(
            self.ovn_north.get_lsp(ovirt_lsp_id=port_id)
        )
        if dns_name is not None or (
            fixed_ips is not None and dns.LSP_NAME in port.external_ids
        ):
            self.sync_dns(network_id)
        return self.get_port(port_id)

    def _validate_dns_name(self, network_id, dns_name):
        """
        A FQDN dns_name must be in the dns_domain of the network (neutron-lib
        _validate_dns_name_with_dns_domain).
        """
        if not dns_name:
            return
        ls = self.ovn_north.get_ls(ls_id=network_id)
        try:
            dns.validate_dns_name_for_domain(
                dns_name, ls.external_ids.get(dns.LS_DOMAIN, '')
            )
        except dns.DnsValueError as e:
            raise BadRequestError(
                'Invalid input for dns_name. Reason: {}.'.format(e)
            )

    def _update_lsp_bound_lrp(self, port_id, fixed_ips):
        if not fixed_ips:
            return
        if len(fixed_ips) > 1:
            raise BadRequestError(
                f'Router port {port_id} can have only one fixed IP'
            )
        lrp = self.ovn_north.get_lrp(lsp_id=port_id)
        subnet = self.ovn_north.get_dhcp(lsp_id=port_id)
        validate.fixed_ip_matches_port_subnet(fixed_ips, subnet)
        validate.fixed_ips_require_stateful_dhcp(subnet, fixed_ips)

        new_lrp_ip = '{ip}/{netmask}'.format(
            ip=fixed_ips[0].get(PortMapper.REST_PORT_IP_ADDRESS),
            netmask=ip_utils.get_mask_from_subnet(subnet),
        )

        self.ovn_north.db_set(
            ovnconst.TABLE_LRP,
            str(lrp.uuid),
            (ovnconst.ROW_LRP_NETWORKS, new_lrp_ip),
        )

    @optionally_use_transactions
    def _update_port_values(
        self,
        port,
        name=None,
        is_enabled=None,
        device_id=None,
        device_owner=None,
        binding_host=None,
        transaction=None,
        description=None,
        dns_name=None,
    ):
        return (
            self.ovn_north.create_ovn_update_command(ovnconst.TABLE_LSP, port)
            .add(
                ovnconst.ROW_LSP_EXTERNAL_IDS,
                {PortMapper.OVN_DEVICE_ID: device_id},
                device_id,
            )
            .add(
                ovnconst.ROW_LSP_EXTERNAL_IDS,
                {dns.LSP_NAME: dns_name},
                dns_name,
            )
            .add(
                ovnconst.ROW_LSP_EXTERNAL_IDS,
                {PortMapper.OVN_DESCRIPTION: description},
                description is not None,
            )
            .add(
                ovnconst.ROW_LSP_EXTERNAL_IDS,
                {PortMapper.OVN_NIC_NAME: name},
                name,
            )
            .add(
                ovnconst.ROW_LSP_EXTERNAL_IDS,
                {PortMapper.OVN_DEVICE_OWNER: device_owner},
                device_owner,
            )
            .add(ovnconst.ROW_LSP_ENABLED, is_enabled, is_enabled is not None)
            .add(
                ovnconst.ROW_LSP_OPTIONS,
                {PortMapper.OVN_REQUESTED_CHASSIS: binding_host},
                ovs_version_29() and binding_host,
            )
            .build_command()
        )

    def get_update_port_addr_command(
        self,
        port_id,
        network_id,
        mac=None,
        fixed_ips=None,
        port_type=None,
        port=None,
    ):
        if port_type == ovnconst.LSP_TYPE_ROUTER:
            self._update_lsp_bound_lrp(port_id, fixed_ips)
            return
        subnet = self.ovn_north.get_dhcp(ls_id=network_id)
        validate.fixed_ip_matches_port_subnet(fixed_ips, subnet)
        validate.fixed_ips_require_stateful_dhcp(subnet, fixed_ips)
        db_set_command = self.ovn_north.create_ovn_update_command(
            ovnconst.TABLE_LSP, port_id
        )
        ip_version = int(
            subnet.external_ids.get(
                SubnetMapper.OVN_IP_VERSION, SubnetMapper.IP_VERSION_4
            )
            if subnet
            else SubnetMapper.IP_VERSION_4
        )
        if mac:
            if subnet:
                self.update_port_subnet(db_set_command, subnet, ip_version)
                mac += ' ' + self._get_port_addesses_suffix(
                    network_id, fixed_ips, subnet=subnet, port=port
                )
            else:
                db_set_command.add(ovnconst.ROW_LSP_DHCPV4_OPTIONS, [])
            db_set_command.add(ovnconst.ROW_LSP_ADDRESSES, [mac])
        return db_set_command

    @staticmethod
    def update_port_subnet(ovsdb_update_command, subnet, ip_version):
        options_type = (
            ovnconst.ROW_LSP_DHCPV4_OPTIONS
            if ip_version == SubnetMapper.IP_VERSION_4
            else ovnconst.ROW_LSP_DHCPV6_OPTIONS
        )
        ovsdb_update_command.add(options_type, subnet.uuid)

    def update_port_security(
        self, transaction, port_id, mac, port_security, lsp=None
    ):
        update_db_command = self.ovn_north.create_ovn_update_command(
            ovnconst.TABLE_LSP, port_id
        )
        if port_security is True:
            self.ovn_north.activate_default_security_group(
                port_id, transaction, update_port_association=lsp is None
            )
            update_db_command.add(ovnconst.ROW_LSP_PORT_SECURITY, [mac])
        elif port_security is False:
            update_db_command = self.deactivate_port_security(
                port_id,
                transaction,
                old_port_security=PortMapper.is_port_security_enabled(lsp=lsp),
            )
        cmd = update_db_command.build_command()
        if cmd:
            transaction.add(cmd)

    def _get_port_addesses_suffix(
        self, network_id, fixed_ips, subnet=None, port=None
    ):
        """
        The addresses after the MAC: dynamic for no or one entry without an
        address, the address of one entry, or the addresses of several
        entries, the missing ones allocated by the provider, since
        ovn-northd allocates one dynamic address per family
        (docs/specs/multiple_fixed_ips.md). The addresses of port, the port
        being updated, are not in use.
        """
        if not fixed_ips:
            return ovnconst.LSP_ADDRESS_TYPE_DYNAMIC
        network = self.ovn_north.get_ls(ls_id=network_id)
        if len(fixed_ips) > 1:
            return ' '.join(
                self._allocate_port_ips(network, subnet, fixed_ips, port)
            )
        ip = fixed_ips[0].get(PortMapper.REST_PORT_IP_ADDRESS)
        if not ip:
            return ovnconst.LSP_ADDRESS_TYPE_DYNAMIC
        self._validate_port_ip_available(network, ip, port)
        return ip

    def _validate_port_ip_available(self, network, ip, port):
        used = ip_utils.get_network_used_ips(
            network, router_port_of=self._get_router_port_of, skip_port=port
        )
        if str(IPAddress(ip)) in used or ip_utils.is_ip_excluded(network, ip):
            raise RestDataError(
                f'The ip {ip} specified is already in use on '
                f'network {str(network.uuid)}'
            )

    def _allocate_port_ips(self, network, subnet, fixed_ips, port):
        """
        The addresses of several fixed_ips entries, in their order: the
        given ones checked, the missing ones picked from the free addresses
        of the subnet. The caller holds address_allocation_lock.
        """
        network = self._wait_for_pending_dynamic_addresses(network)
        cidr = IPNetwork(subnet.cidr)
        given = [
            fixed_ip.get(PortMapper.REST_PORT_IP_ADDRESS)
            for fixed_ip in fixed_ips
        ]
        for ip in given:
            if not ip:
                continue
            if not self._is_host_address(IPAddress(ip), cidr):
                raise RestDataError(
                    f'{ip} is not a valid IP address for subnet '
                    f'{subnet.uuid} ({subnet.cidr})'
                )
            self._validate_port_ip_available(network, ip, port)
        picked = [ip for ip in given if ip]
        addresses = []
        for ip in given:
            if not ip:
                ip = self._allocate_ip_address(
                    network,
                    subnet,
                    None,
                    reserved=picked,
                    skip_port=port,
                    wait_for_dynamic=False,
                )
                picked.append(ip)
            addresses.append(ip)
        return addresses

    @staticmethod
    def _allocation_lock(fixed_ips):
        """
        address_allocation_lock when the provider allocates addresses of
        the port, so that allocation and commit are not interleaved with
        another request's.
        """
        if fixed_ips and len(fixed_ips) > 1:
            return address_allocation_lock
        return contextlib.nullcontext()

    def _connect_port_to_router(
        self,
        port,
        router_port_name,
        router_id,
        transaction,
        name=None,
        is_enabled=True,
        is_external_gateway=False,
        existing_port=False,
    ):
        """
        Turn a switch port into the switch side of a router port. A port
        created in the same transaction has no DHCP options to clear, and
        python-ovs can not clear a column of a row it has not read yet.
        The switch port of an external gateway gets nat-addresses when
        configured (docs/specs/bgp_agent.md).
        """
        options = {ovnconst.LSP_OPTION_ROUTER_PORT: router_port_name}
        if is_external_gateway and gateway_nat_addresses():
            options[ovnconst.LSP_OPTION_NAT_ADDRESSES] = (
                ovnconst.NAT_ADDRESSES_ROUTER
            )
        self._update_port_values(
            port=port,
            name=name,
            is_enabled=is_enabled,
            device_id=router_id,
            device_owner=(
                PortMapper.DEVICE_OWNER_ROUTER_GATEWAY
                if is_external_gateway
                else PortMapper.DEVICE_OWNER_ROUTER
            ),
            transaction=transaction,
        )
        transaction.add(
            self.ovn_north.create_ovn_update_command(ovnconst.TABLE_LSP, port)
            .add(ovnconst.ROW_LSP_TYPE, ovnconst.LSP_TYPE_ROUTER)
            .add(ovnconst.ROW_LSP_OPTIONS, options)
            .add(
                ovnconst.ROW_LSP_ADDRESSES, [ovnconst.LSP_ADDRESS_TYPE_ROUTER]
            )
            .build_command()
        )

        if existing_port:
            self.ovn_north.clear_row_column(
                ovnconst.TABLE_LSP,
                port,
                ovnconst.ROW_LSP_DHCPV4_OPTIONS,
                transaction=transaction,
            )

    def _get_validated_port_network_id(self, port, network_id):
        """
        Validates that the network_id proposed for the port is valid,
        or if no network_id is given, retrieves the port to which
        the port currently belongs.
        If network_id is not None, it has to match the network to which
        the port already belongs. Moving a port from one network to another
        is not supported
        :param port: the port to be checked
        :param network_id: the network_id received for the port, None if not
        specified
        :return: the port's network_id
        :raises ValueError if new network_id does not match the existing one
        """
        old_network_id = self._get_port_network(port).uuid
        if network_id and not str(old_network_id) == network_id:
            raise ValueError('Unable to change network of existing port')
        return network_id or old_network_id

    def _create_port(self, name, network_id, transaction=None):
        generated_id = str(uuid.uuid4())
        self.ovn_north.add_lsp(
            generated_id, name, network_id, transaction=transaction
        )
        return generated_id

    def _update_port_security_groups(
        self, port, security_groups, transaction, port_security=None
    ):
        if security_groups is not None:
            new_groups = set(security_groups)
        elif port_security is True:
            new_groups = {SecurityGroupMapper.DEFAULT_PG_NAME}
        else:
            return
        old_security_groups = port.external_ids.get(
            PortMapper.OVN_SECURITY_GROUPS, ''
        ).split()
        old_groups = set(old_security_groups)
        sec_groups_to_install = new_groups - old_groups
        sec_groups_to_delete = old_groups - new_groups

        self.ovn_north.add_security_groups_to_port(
            port.uuid, sec_groups_to_install, transaction
        )
        self.ovn_north.remove_security_groups_from_port(
            port.uuid, sec_groups_to_delete, transaction
        )
        self._update_port_security_groups_command(
            port.uuid, security_groups or sec_groups_to_install, transaction
        )

    def _update_port_security_groups_command(
        self, port_id, security_groups, transaction
    ):
        transaction.add(
            self.ovn_north.create_ovn_update_command(
                ovnconst.TABLE_LSP, port_id
            )
            .add(
                ovnconst.ROW_LSP_EXTERNAL_IDS,
                {PortMapper.OVN_SECURITY_GROUPS: ' '.join(security_groups)},
            )
            .build_command()
        )

    def update_port_mac(self, port_id, macaddress):
        pass

    def delete_port(self, port_id):
        lsp = self.ovn_north.get_lsp(lsp_id=port_id)
        if service_proxy.is_provider_localport(lsp):
            raise ElementNotFoundError(f'Port {port_id} does not exist')
        validate.port_is_not_connected_to_router(lsp)
        self._validate_port_not_used_by_load_balancers(lsp)
        if self._is_floating_ip_port(lsp):
            raise ConflictError(
                f'Port {port_id} belongs to a floating IP, '
                'delete the floating IP instead'
            )
        network_id = (
            str(self._get_port_network(lsp).uuid)
            if dns.LSP_NAME in lsp.external_ids
            else None
        )
        with self.tx_manager.transaction() as tx:
            self._disassociate_port_floatingips(str(lsp.name), tx)
            self.ovn_north.remove_lsp(port_id, transaction=tx)
        if network_id:
            self.sync_dns(network_id)

    def deactivate_port_security(
        self, port_id, transaction, old_port_security
    ):
        if old_port_security:
            self.ovn_north.deactivate_dropall_security_group(
                port_id, transaction
            )
        return self.ovn_north.create_ovn_update_command(
            ovnconst.TABLE_LSP, port_id
        ).add(ovnconst.ROW_LSP_PORT_SECURITY, [])

    def _is_port_address_value_static(self, type):
        return type in (
            ovnconst.LSP_TYPE_ROUTER,
            ovnconst.LSP_TYPE_LOCALNET,
            ovnconst.LSP_TYPE_LOCALPORT,
        )

    def _get_port_security_from_network(self, network_id):
        network = self.ovn_north.get_ls(ls_id=network_id)
        return NetworkMapper._str2bool(
            str(
                network.external_ids.get(
                    NetworkMapper.OVN_NETWORK_PORT_SECURITY,
                    default_port_security_enabled(),
                )
            )
        )
