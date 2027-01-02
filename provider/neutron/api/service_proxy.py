# Copyright 2027 the ovirt-provider-ovn contributors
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
The service proxy port of a network and the ACL that keeps it reachable,
see neutron.service_proxy and docs/specs/service_proxy.md.

ServiceProxyApi is a mixin of NeutronApi and calls the other resource APIs
through it (_get_localnet_lsp, _allocate_ip_address), which pylint can not
see: no-member is disabled for this module.
"""

from __future__ import absolute_import

import logging

import constants as ovnconst
import neutron.ip as ip_utils
import neutron.metadata as metadata
import neutron.service_proxy as service_proxy
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.api.base import NeutronApiBase
from neutron.mappers.base import Mapper
from neutron.mappers.networks import NetworkMapper
from ovirt_provider_config_common import dhcp_mtu
from ovirt_provider_config_common import service_proxy_port

# pylint: disable=no-member


class ServiceProxyApi(NeutronApiBase):
    """
    sync_service_proxy() brings OVN NB to the state the network asks for;
    the operations that change that state call it after they are committed,
    after sync_metadata(), so each port sees the address of the other.
    """

    def sync_service_proxy(self, network_id):
        """Returns whether anything was changed."""
        ls = self.ovn_north.get_ls(ls_id=network_id)
        subnet = self.ovn_north.get_dhcp(ls_id=network_id)
        commands = self._service_proxy_commands(ls, subnet)
        if commands:
            with self.tx_manager.transaction() as tx:
                for command in commands:
                    tx.add(command)
        return bool(commands)

    def sync_service_proxies(self):
        """
        Sync every network that has the flag, the port or the ACL, e.g.
        after the TCP port was changed in the configuration. Returns the ids
        of the changed networks and (id, error) of the failed ones.
        """
        changed, failed = [], []
        for ls in self.ovn_north.list_ls():
            if not (
                is_service_proxy_enabled(ls)
                or service_proxy.find_service_proxy_port(ls)
                or service_proxy.find_service_proxy_acls(ls)
            ):
                continue
            network_id = str(ls.uuid)
            try:
                if self.sync_service_proxy(network_id):
                    changed.append(network_id)
            except (
                BadRequestError,
                ConflictError,
                ElementNotFoundError,
            ) as e:
                logging.warning(
                    'Service proxy of network %s: %s', network_id, e
                )
                failed.append((network_id, e))
        return changed, failed

    def _service_proxy_commands(self, ls, subnet):
        port = service_proxy.find_service_proxy_port(ls)
        acls = service_proxy.find_service_proxy_acls(ls)
        if not self._is_service_proxy_wanted(ls, subnet):
            return self._service_proxy_removal_commands(ls, port, acls)

        network_id = str(ls.uuid)
        ip = self._service_proxy_ip(ls, subnet, port)
        tcp_port = service_proxy_port()
        columns = service_proxy.port_columns(
            network_id,
            service_proxy.service_proxy_port_mac(network_id),
            ip,
            subnet.cidr,
            tcp_port,
            ls.external_ids.get(NetworkMapper.OVN_MTU, dhcp_mtu()),
        )
        commands = []
        if port is None:
            commands.append(
                self.idl.lsp_add(
                    network_id,
                    service_proxy.service_proxy_port_name(network_id),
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

        match = service_proxy.acl_match(ip, tcp_port)
        kept = next(
            (acl for acl in acls if service_proxy.is_wanted_acl(acl, match)),
            None,
        )
        commands += self._acl_removal_commands(
            ls, [acl for acl in acls if acl is not kept]
        )
        if kept is None:
            commands.append(
                self.idl.acl_add(
                    network_id,
                    service_proxy.ACL_DIRECTION,
                    service_proxy.ACL_PRIORITY,
                    match,
                    service_proxy.ACL_ACTION,
                    **service_proxy.acl_external_ids(network_id),
                )
            )
        return commands

    def _service_proxy_removal_commands(self, ls, port, acls):
        commands = self._acl_removal_commands(ls, acls)
        if port is not None:
            commands.append(self.idl.lsp_del(port.uuid))
        return commands

    def _acl_removal_commands(self, ls, acls):
        """An ACL referenced by no switch is deleted by OVSDB."""
        return [
            self.idl.db_remove(
                ovnconst.TABLE_LS, ls.uuid, ovnconst.ROW_LS_ACLS, acl.uuid
            )
            for acl in acls
        ]

    def _is_service_proxy_wanted(self, ls, subnet):
        return (
            is_service_proxy_enabled(ls)
            and subnet is not None
            and ip_utils.is_subnet_ipv4(subnet)
            and self._get_localnet_lsp(ls) is None
        )

    def _service_proxy_ip(self, ls, subnet, port):
        """
        The IP of the service proxy port: its current one while it stays a
        host address of the subnet other than the gateway and the metadata
        port, otherwise the first free one.
        """
        ip = service_proxy.service_proxy_ip(port)
        gateway = ip_utils.get_subnet_gateway(subnet)
        metadata_ip = metadata.metadata_port_ip(
            metadata.find_metadata_port(ls)
        )
        if (
            metadata.is_usable_ip(ip, subnet.cidr)
            and ip != gateway
            and ip != metadata_ip
        ):
            return ip
        reserved = metadata.ipam_reserved_ips(subnet.cidr)
        if metadata_ip:
            reserved.add(metadata_ip)
        return self._allocate_ip_address(ls, subnet, None, reserved=reserved)


def is_service_proxy_enabled(ls):
    return Mapper._str2bool(
        str(
            ls.external_ids.get(service_proxy.OVN_SERVICE_PROXY_ENABLED, False)
        )
    )


def validate_service_proxy_flag(enabled, external, network_id):
    if enabled and external:
        raise BadRequestError(
            'Network {} has a physical network (provider:physical_network): '
            'the OVN service proxy is not available on it'.format(network_id)
        )
