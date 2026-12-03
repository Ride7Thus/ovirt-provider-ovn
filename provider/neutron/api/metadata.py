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
"""
The metadata port of a network and the DHCP route to it, see
neutron.metadata and docs/specs/metadata.md.

MetadataApi is a mixin of NeutronApi and calls the other resource APIs
through it (_get_localnet_lsp, _allocate_ip_address), which pylint can not
see: no-member is disabled for this module.
"""

from __future__ import absolute_import

from ovsdbapp.backend.ovs_idl.idlutils import RowNotFound

import constants as ovnconst
import neutron.ip as ip_utils
import neutron.metadata as metadata
from handlers.base_handler import BadRequestError
from neutron.api.base import NeutronApiBase
from neutron.mappers.base import Mapper
from neutron.mappers.networks import NetworkMapper
from ovirt_provider_config_common import dhcp_mtu

# pylint: disable=no-member


class MetadataApi(NeutronApiBase):
    """
    sync_metadata() brings OVN NB to the state the network asks for; the
    operations that change that state call it after they are committed.
    """

    def sync_metadata(self, network_id):
        ls = self.ovn_north.get_ls(ls_id=network_id)
        subnet = self.ovn_north.get_dhcp(ls_id=network_id)
        commands = self._metadata_commands(ls, subnet)
        if commands:
            with self.tx_manager.transaction() as tx:
                for command in commands:
                    tx.add(command)

    def set_metadata_enabled(self, network_id, enabled):
        ls = self.ovn_north.get_ls(ls_id=network_id)
        validate_metadata_flag(
            enabled, bool(self._get_localnet_lsp(ls)), network_id
        )
        if is_metadata_enabled(ls) != enabled:
            self.ovn_north.db_set(
                ovnconst.TABLE_LS,
                network_id,
                (
                    ovnconst.ROW_LS_EXTERNAL_IDS,
                    {metadata.OVN_METADATA_ENABLED: str(enabled)},
                ),
            )
        self.sync_metadata(network_id)

    def _metadata_commands(self, ls, subnet):
        port = metadata.find_metadata_port(ls)
        if not self._is_metadata_wanted(ls, subnet):
            return self._metadata_removal_commands(port, subnet)

        network_id = str(ls.uuid)
        ip = self._metadata_ip(ls, subnet, port)
        columns = metadata.port_columns(
            network_id,
            metadata.metadata_port_mac(network_id),
            ip,
            subnet.cidr,
            ls.external_ids.get(NetworkMapper.OVN_MTU, dhcp_mtu()),
        )
        commands = []
        if port is None:
            commands.append(
                self.idl.lsp_add(
                    network_id,
                    metadata.metadata_port_name(network_id),
                    may_exist=False,
                    **columns,
                )
            )
        else:
            changed = metadata.changed_columns(port, columns)
            if changed:
                commands.append(
                    self.idl.db_set(
                        ovnconst.TABLE_LSP, port.uuid, *changed.items()
                    )
                )

        route = metadata.classless_routes(
            ip, ip_utils.get_subnet_gateway(subnet)
        )
        if subnet.options.get(metadata.DHCP_CLASSLESS_STATIC_ROUTE) != route:
            commands.append(
                self.idl.db_set(
                    ovnconst.TABLE_DHCP_Options,
                    subnet.uuid,
                    (
                        ovnconst.ROW_DHCP_OPTIONS,
                        {metadata.DHCP_CLASSLESS_STATIC_ROUTE: route},
                    ),
                )
            )
        return commands

    def _metadata_removal_commands(self, port, subnet):
        commands = []
        if port is not None:
            commands.append(self.idl.lsp_del(port.uuid))
        if subnet and metadata.DHCP_CLASSLESS_STATIC_ROUTE in subnet.options:
            commands.append(
                self.idl.db_remove(
                    ovnconst.TABLE_DHCP_Options,
                    subnet.uuid,
                    ovnconst.ROW_DHCP_OPTIONS,
                    metadata.DHCP_CLASSLESS_STATIC_ROUTE,
                )
            )
        return commands

    def _is_metadata_wanted(self, ls, subnet):
        return (
            is_metadata_enabled(ls)
            and subnet is not None
            and ip_utils.is_subnet_ipv4(subnet)
            and self._get_localnet_lsp(ls) is None
        )

    def _metadata_ip(self, ls, subnet, port):
        """
        The IP of the metadata port: its current one while it stays a host
        address of the subnet other than the gateway, otherwise the first
        free one. OVN's dynamic addressing skips the static addresses of all
        ports, a localport too, so no exclude_ips is needed.
        """
        ip = metadata.metadata_port_ip(port)
        gateway = ip_utils.get_subnet_gateway(subnet)
        if metadata.is_usable_ip(ip, subnet.cidr) and ip != gateway:
            return ip
        reserved = self._router_port_ips(ls)
        reserved.update(metadata.ipam_reserved_ips(subnet.cidr))
        return self._allocate_ip_address(ls, subnet, None, reserved=reserved)

    def _router_port_ips(self, ls):
        """
        The IPs of the router ports of the network; the addresses of their
        LSPs ('router') do not tell them.
        """
        ips = set()
        for lsp in ls.ports:
            if lsp.type != ovnconst.LSP_TYPE_ROUTER:
                continue
            lrp_name = lsp.options.get(ovnconst.LSP_OPTION_ROUTER_PORT)
            if not lrp_name:
                continue
            try:
                lrp = self.ovn_north.get_lrp(lrp_name=lrp_name)
            except RowNotFound:
                continue
            ip = ip_utils.get_port_router_ip(lrp)
            if ip:
                ips.add(ip)
        return ips


def is_metadata_enabled(ls):
    return Mapper._str2bool(
        str(ls.external_ids.get(metadata.OVN_METADATA_ENABLED, False))
    )


def validate_metadata_flag(enabled, external, network_id):
    if enabled and external:
        raise BadRequestError(
            'Network {} has a physical network (provider:physical_network): '
            'the OVN metadata service is not available on it'.format(
                network_id
            )
        )
