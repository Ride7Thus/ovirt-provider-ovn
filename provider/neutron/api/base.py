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

import threading

from netaddr import IPAddress
from netaddr import IPNetwork

import ovn_connection
import neutron.ip as ip_utils
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from neutron.mappers.ports import PortMapper
from ovndb.ovn_north import OvnNorth


# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member

address_allocation_lock = threading.Lock()


class NeutronApiBase(object):
    """State and helpers shared by the resource APIs."""

    def __init__(self, sec_group_support=None):
        self.idl = ovn_connection.connect()
        self.ovn_north = OvnNorth(self.idl)
        self.security_group_support = (
            sec_group_support or self.are_security_groups_supported()
        )
        self.tx_manager = ovn_connection.OvnTransactionManager(
            self.idl.ovsdb_connection
        )

    # TODO: could this be moved to ovsdbapp?
    def _get_port_network(self, port):
        networks = self.ovn_north.list_ls()
        return next(network for network in networks if port in network.ports)

    def _is_port_ovirt_controlled(self, port_row):
        return PortMapper.OVN_NIC_NAME in port_row.external_ids

    @staticmethod
    def _is_host_address(address, cidr):
        if address not in cidr:
            return False
        if cidr.size <= 2:
            # /31 and /32 have no network and broadcast addresses
            return True
        return address not in (cidr.network, cidr.broadcast)

    def _allocate_ip_address(
        self,
        network,
        subnet,
        requested_ip,
        reserved=(),
        skip_port=None,
        wait_for_dynamic=True,
    ):
        """
        Pick a free address of the subnet, or check that requested_ip is
        free. Every address of every port of the network is in use, also
        the router port behind a router type port. reserved lists addresses
        already picked for the same transaction, skip_port is a port whose
        addresses are not in use (the port being updated). The caller holds
        address_allocation_lock until the transaction is committed. Ports
        still waiting for their dynamic address from ovn-northd are waited
        for first, unless the caller did already (wait_for_dynamic).
        """
        if wait_for_dynamic:
            network = self._wait_for_pending_dynamic_addresses(network)
        cidr = IPNetwork(subnet.cidr)
        unavailable = ip_utils.get_network_used_ips(
            network,
            router_port_of=self._get_router_port_of,
            skip_port=skip_port,
        )
        unavailable.update(str(IPAddress(ip)) for ip in reserved)
        gateway = ip_utils.get_subnet_gateway(subnet)
        if gateway:
            unavailable.add(str(IPAddress(gateway)))
        exclude_ranges = ip_utils.get_network_exclude_ranges(network)

        def is_free(address):
            return str(address) not in unavailable and not (
                ip_utils.is_ip_in_ranges(address, exclude_ranges)
            )

        if requested_ip is not None:
            address = IPAddress(requested_ip)
            if not self._is_host_address(address, cidr):
                raise BadRequestError(
                    f'{requested_ip} is not a valid host address of {cidr}'
                )
            if not is_free(address):
                raise ConflictError(
                    f'IP address {requested_ip} is already allocated '
                    f'in network {network.uuid}'
                )
            return str(address)

        for address in cidr.iter_hosts():
            if is_free(address):
                return str(address)
        raise ConflictError(f'No free IP addresses in network {network.uuid}')
