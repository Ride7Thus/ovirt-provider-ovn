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
The OVN NB side of the metadata service of ovirt-ovn-metadata-agent.

A network with metadata enabled and an IPv4 subnet has one metadata port:
a localport LSP, which the agent on every chassis hosting VMs of the network
binds to a namespace serving 169.254.169.254. The subnet's DHCP options carry
a classless static route to it. See docs/specs/metadata.md.

Keys:
- OVN_METADATA_ENABLED: the network flag in Logical_Switch.external_ids.
- KEY_*: the Logical_Switch_Port.external_ids of the metadata port. ovn-northd
  copies them to Port_Binding.external_ids, where ovirt-ovn-metadata-agent
  reads them. They and METADATA_PORT_PREFIX are a contract with the agent: do
  not rename them.
- DHCP_CLASSLESS_STATIC_ROUTE: the DHCP_Options.options key of DHCP option 121.
"""

from __future__ import absolute_import

import hashlib

from netaddr import IPAddress
from netaddr import IPNetwork

import constants as ovnconst

METADATA_PORT_PREFIX = 'ovnmeta-'
METADATA_IP_V4 = '169.254.169.254'
METADATA_ROUTE_V4 = METADATA_IP_V4 + '/32'

OVN_METADATA_ENABLED = 'ovn_metadata_enabled'

KEY_DEVICE_OWNER = 'ovirt_device_owner'
KEY_NETWORK_ID = 'ovirt_network_id'
KEY_CIDRS = 'ovirt_metadata_cidrs'
KEY_MTU = 'ovirt_mtu'
DEVICE_OWNER_METADATA = 'ovirt:metadata'

DHCP_CLASSLESS_STATIC_ROUTE = 'classless_static_route'


def metadata_port_name(network_id):
    return METADATA_PORT_PREFIX + str(network_id)


def metadata_port_mac(network_id):
    """
    A locally administered unicast MAC derived from the network id, so the
    port keeps its MAC when it is recreated.
    """
    digest = hashlib.sha1(str(network_id).encode('ascii')).hexdigest()
    return '02:' + ':'.join(digest[i : i + 2] for i in range(0, 10, 2))


def is_metadata_port(lsp):
    return lsp.type == ovnconst.LSP_TYPE_LOCALPORT and lsp.name.startswith(
        METADATA_PORT_PREFIX
    )


def find_metadata_port(ls):
    return next((lsp for lsp in ls.ports if is_metadata_port(lsp)), None)


def classless_routes(metadata_ip, gateway):
    """
    The value of DHCP option 121. A client that gets option 121 ignores
    option 3 (RFC 3442), so the default route has to be in it too.
    """
    routes = [METADATA_ROUTE_V4, metadata_ip]
    if gateway:
        routes += ['0.0.0.0/0', gateway]
    return '{' + ','.join(routes) + '}'


def metadata_port_ip(lsp):
    """The IP of the metadata port, from its 'MAC IP' address."""
    if not lsp or not lsp.addresses:
        return None
    parts = lsp.addresses[0].split()
    return parts[1] if len(parts) > 1 else None


def is_usable_ip(ip, cidr):
    """Whether ip is a host address of cidr."""
    if not ip:
        return False
    network = IPNetwork(cidr)
    address = IPAddress(ip)
    if address not in network:
        return False
    if network.size <= 2:
        return True
    return address not in (network.network, network.broadcast)


def ipam_reserved_ips(cidr):
    """
    The addresses OVN's dynamic addressing keeps for itself: the first host
    address (the usual gateway) is always taken, and a static address on it
    makes ovn-northd log 'Duplicate IP set'. Kept for subnets that have more
    host addresses.
    """
    network = IPNetwork(cidr)
    if network.size <= 4:
        return set()
    return {str(network[1])}


def port_columns(network_id, mac, ip, cidr, mtu):
    """The columns of the metadata port."""
    prefix = IPNetwork(cidr).prefixlen
    return {
        ovnconst.ROW_LSP_TYPE: ovnconst.LSP_TYPE_LOCALPORT,
        ovnconst.ROW_LSP_ADDRESSES: ['{} {}'.format(mac, ip)],
        ovnconst.ROW_LSP_EXTERNAL_IDS: {
            KEY_DEVICE_OWNER: DEVICE_OWNER_METADATA,
            KEY_NETWORK_ID: str(network_id),
            KEY_CIDRS: '{}/{}'.format(ip, prefix),
            KEY_MTU: str(mtu),
        },
    }


def changed_columns(lsp, columns):
    """
    The columns of lsp that differ from columns. external_ids is compared by
    the keys in columns only: db_set merges a map key by key.
    """
    changed = {}
    for column, value in columns.items():
        current = getattr(lsp, column)
        if column == ovnconst.ROW_LSP_EXTERNAL_IDS:
            differs = any(current.get(k) != v for k, v in value.items())
        elif column == ovnconst.ROW_LSP_ADDRESSES:
            differs = list(current) != value
        else:
            differs = current != value
        if differs:
            changed[column] = value
    return changed
