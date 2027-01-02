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
The OVN NB side of the service proxy of a network: an address in the
network's IPv4 subnet, where ovirt-ovn-metadata-agent forwards one TCP port
to a service outside of the network (oVirt Kubernetes Service, oVKS). See
docs/specs/service_proxy.md.

A network with the flag and an IPv4 subnet has one service proxy port, a
localport LSP, and one ACL on its Logical_Switch that allows TCP to that
address and port above the ACLs of the security groups, so that no rule of
a user closes the way.

Keys:
- OVN_SERVICE_PROXY_ENABLED: the network flag in Logical_Switch.external_ids.
- KEY_*: the Logical_Switch_Port.external_ids of the service proxy port.
  ovn-northd copies them to Port_Binding.external_ids, where
  ovirt-ovn-metadata-agent reads them. They, SERVICE_PROXY_PORT_PREFIX and
  DEVICE_OWNER_SERVICE_PROXY are a contract with the agent and with oVKS: do
  not rename them. KEY_DEVICE_OWNER, KEY_NETWORK_ID and KEY_MTU are the keys
  of the metadata port.
- The ACL carries KEY_DEVICE_OWNER and KEY_NETWORK_ID too; the provider finds
  it by them.
"""

from __future__ import absolute_import

import hashlib

from netaddr import IPNetwork

import constants as ovnconst
import neutron.metadata as metadata

SERVICE_PROXY_PORT_PREFIX = 'ovnsvc-'

OVN_SERVICE_PROXY_ENABLED = 'ovn_service_proxy_enabled'

KEY_DEVICE_OWNER = metadata.KEY_DEVICE_OWNER
KEY_NETWORK_ID = metadata.KEY_NETWORK_ID
KEY_CIDRS = 'ovirt_service_proxy_cidrs'
KEY_PORT = 'ovirt_service_proxy_port'
KEY_MTU = metadata.KEY_MTU
DEVICE_OWNER_SERVICE_PROXY = 'ovirt:service-proxy'

ACL_PRIORITY = 1100
ACL_DIRECTION = 'from-lport'
ACL_ACTION = 'allow-related'


def service_proxy_port_name(network_id):
    return SERVICE_PROXY_PORT_PREFIX + str(network_id)


def service_proxy_port_mac(network_id):
    """
    A locally administered unicast MAC derived from the network id, so the
    port keeps its MAC when it is recreated, and other than the MAC of the
    metadata port of the same network.
    """
    seed = 'service-proxy:' + str(network_id)
    digest = hashlib.sha1(seed.encode('ascii')).hexdigest()
    return '02:' + ':'.join(digest[i : i + 2] for i in range(0, 10, 2))


def is_service_proxy_port(lsp):
    return lsp.type == ovnconst.LSP_TYPE_LOCALPORT and lsp.name.startswith(
        SERVICE_PROXY_PORT_PREFIX
    )


def is_provider_localport(lsp):
    """
    Whether lsp is a localport the provider keeps for a network (metadata or
    service proxy): it is not a port of the ports API.
    """
    return metadata.is_metadata_port(lsp) or is_service_proxy_port(lsp)


def find_service_proxy_port(ls):
    return next((lsp for lsp in ls.ports if is_service_proxy_port(lsp)), None)


def service_proxy_ip(lsp):
    """The IP of the service proxy port, from its 'MAC IP' address."""
    return metadata.metadata_port_ip(lsp)


def service_proxy_tcp_port(lsp):
    """The TCP port the service proxy port announces, or None."""
    if not lsp or not service_proxy_ip(lsp):
        return None
    value = lsp.external_ids.get(KEY_PORT)
    return int(value) if value else None


def port_columns(network_id, mac, ip, cidr, tcp_port, mtu):
    """The columns of the service proxy port."""
    prefix = IPNetwork(cidr).prefixlen
    return {
        ovnconst.ROW_LSP_TYPE: ovnconst.LSP_TYPE_LOCALPORT,
        ovnconst.ROW_LSP_ADDRESSES: ['{} {}'.format(mac, ip)],
        ovnconst.ROW_LSP_EXTERNAL_IDS: {
            KEY_DEVICE_OWNER: DEVICE_OWNER_SERVICE_PROXY,
            KEY_NETWORK_ID: str(network_id),
            KEY_CIDRS: '{}/{}'.format(ip, prefix),
            KEY_PORT: str(tcp_port),
            KEY_MTU: str(mtu),
        },
    }


def acl_match(ip, tcp_port):
    return 'ip4.dst == {} && tcp.dst == {}'.format(ip, tcp_port)


def acl_external_ids(network_id):
    return {
        KEY_DEVICE_OWNER: DEVICE_OWNER_SERVICE_PROXY,
        KEY_NETWORK_ID: str(network_id),
    }


def is_service_proxy_acl(acl):
    return acl.external_ids.get(KEY_DEVICE_OWNER) == DEVICE_OWNER_SERVICE_PROXY


def find_service_proxy_acls(ls):
    return [acl for acl in ls.acls if is_service_proxy_acl(acl)]


def is_wanted_acl(acl, match):
    return (
        acl.direction == ACL_DIRECTION
        and acl.priority == ACL_PRIORITY
        and acl.action == ACL_ACTION
        and acl.match == match
    )
