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

import random

import constants as ovnconst

from netaddr import valid_ipv4
from netaddr import valid_ipv6
from netaddr import IPAddress
from netaddr import IPNetwork
from netaddr.core import AddrFormatError


def get_port_ip(lsp, lrp=None):
    if not lsp.addresses:
        return None
    if 'router' in lsp.addresses[0]:
        return get_port_router_ip(lrp)
    elif 'dynamic' in lsp.addresses[0]:
        return get_port_dynamic_ip(lsp)
    return get_port_static_ip(lsp)


def get_port_ips(lsp, lrp=None):
    """
    Every IP address of a switch port, in the order of its addresses: the
    static ones, the dynamic one, or the address of the router port behind
    a router type port (docs/specs/multiple_fixed_ips.md).
    """
    if not lsp.addresses:
        return []
    if 'router' in lsp.addresses[0]:
        ip = get_port_router_ip(lrp)
        return [ip] if ip else []
    if 'dynamic' in lsp.addresses[0]:
        return _get_ips_from_addresses(lsp.dynamic_addresses)
    return _get_ips_from_addresses(lsp.addresses)


def get_port_static_ip(port):
    return _get_ip_from_addresses(port.addresses)


def get_port_static_ips(port):
    return _get_ips_from_addresses(port.addresses)


def get_port_dynamic_ip(port):
    return _get_ip_from_addresses(port.dynamic_addresses)


def get_port_router_ip(lrp):
    return lrp.networks[0].split('/')[0] if lrp and lrp.networks else None


def get_port_mac(port):
    return port.addresses[0].split()[0] if port.addresses else None


def _get_all_macs(ports, get_macs):
    return [str(get_macs(port)) for port in ports]


def _nat_external_macs(nats):
    macs = []
    for nat in nats:
        value = getattr(nat, 'external_mac', None)
        if isinstance(value, str):
            value = [value]
        macs.extend(str(mac) for mac in value or ())
    return macs


def random_unique_mac(ls_ports, router_ports, nats=(), reserved=()):
    """
    A random locally administered MAC used by none of the switch ports,
    router ports, external_macs of the NAT entries and the reserved MACs.
    """
    all_macs = set().union(
        _get_all_macs(ls_ports, lambda p: get_port_mac(p)),
        _get_all_macs(router_ports, lambda p: p['mac']),
        _nat_external_macs(nats),
        reserved,
    )

    for _ in range(99):
        mac = _random_mac()
        if mac not in all_macs:
            return mac

    raise Exception('Unable to allocate an unused mac after 100 retries')


def _random_mac():
    macparts = [2]
    macparts.extend([random.randint(0x00, 0xFF) for i in range(5)])
    return ':'.join(map(lambda x: "%02x" % x, macparts))


def get_ip_from_cidr(cidr):
    return cidr.split('/')[0]


def get_mask_from_subnet(subnet):
    return get_mask_from_cidr(subnet.cidr)


def get_mask_from_cidr(cidr):
    return cidr.split('/')[1]


def ip_in_cidr(ip, cidr):
    return IPAddress(ip) in IPNetwork(cidr)


def _get_ip_from_addresses(addresses):
    if not addresses:
        return None
    address_parts = addresses[0].split(' ')
    candidate = address_parts[1] if len(address_parts) > 1 else None
    return candidate if _is_valid_ip(candidate) else None


def _get_ips_from_addresses(addresses):
    if not addresses:
        return []
    return [
        candidate
        for candidate in addresses[0].split()[1:]
        if _is_valid_ip(candidate)
    ]


def _is_valid_ip(candidate):
    try:
        IPAddress(candidate)
    except (AddrFormatError, TypeError, ValueError):
        return False
    return True


def get_network_exclude_ranges(network):
    """
    Parse the logical switch 'exclude_ips' option into a list of
    (first, last) IPAddress pairs. Single addresses yield first == last.
    Malformed entries are skipped.
    """
    exclude_values = network.other_config.get(
        ovnconst.LS_OPTION_EXCLUDE_IPS, ''
    )
    ranges = []
    for exclude_value in exclude_values.split():
        bounds = exclude_value.split(ovnconst.LS_EXCLUDED_IP_DELIMITER)
        if len(bounds) > 2 or not all(_is_valid_ip(b) for b in bounds):
            continue
        first = IPAddress(bounds[0])
        last = IPAddress(bounds[-1])
        if first.version != last.version or first > last:
            continue
        ranges.append((first, last))
    return ranges


def is_ip_in_ranges(ip, ranges):
    if not _is_valid_ip(ip):
        return False
    address = IPAddress(ip)
    return any(
        first.version == address.version and first <= address <= last
        for first, last in ranges
    )


def is_ip_excluded(network, ip):
    return is_ip_in_ranges(ip, get_network_exclude_ranges(network))


def get_network_used_ips(network, router_port_of=None, skip_port=None):
    """
    The addresses of the switch ports of network, every address of each.
    router_port_of maps a router type switch port to its router port, whose
    address is used too; skip_port is left out (a port being updated).
    """
    used = set()
    for port in network.ports:
        if skip_port is not None and port.uuid == skip_port.uuid:
            continue
        lrp = router_port_of(port) if router_port_of else None
        used.update(str(IPAddress(ip)) for ip in get_port_ips(port, lrp))
    return used


def is_ip_available_in_network(network, ip):
    if not _is_valid_ip(ip):
        return False
    if str(IPAddress(ip)) in get_network_used_ips(network):
        return False
    return not is_ip_excluded(network, ip)


def diff_routes(new_rest_routes, db_routes):
    """
    The routes to add and to remove, each a sorted list of (destination,
    nexthop) pairs: a router may have several routes to one destination
    (ECMP), so a route is the pair, not its destination.
    """
    new_set = {(d['destination'], d['nexthop']) for d in new_rest_routes or []}
    old_set = {(d.ip_prefix, d.nexthop) for d in db_routes or []}
    return sorted(new_set - old_set), sorted(old_set - new_set)


def normalize_route(destination, nexthop):
    """The destination and nexthop as OVN stores them."""
    return str(IPNetwork(destination)), str(IPAddress(nexthop))


def cidr_version(candidate):
    """
    4 or 6 for a string with a CIDR, else None. An address without a prefix
    length is a host route, as the provider always took it.
    """
    if not isinstance(candidate, str):
        return None
    try:
        return IPNetwork(candidate).version
    except (AddrFormatError, TypeError, ValueError):
        return None


def address_version(candidate):
    """4 or 6 for a string with an IP address, else None."""
    if not isinstance(candidate, str):
        return None
    try:
        return IPAddress(candidate).version
    except (AddrFormatError, TypeError, ValueError):
        return None


def get_ip_with_mask(ip, cidr):
    mask = cidr.split('/')[1]
    return '{ip}/{netmask}'.format(ip=ip, netmask=mask)


def is_valid_cidr(cidr):
    try:
        IPNetwork(cidr)
        return True
    except AddrFormatError:
        return False


def get_ip_version(ip_address):
    if valid_ipv4(ip_address):
        return 'ip4'
    elif valid_ipv6(ip_address):
        return 'ip6'
    else:
        return None


def get_subnet_ip_version(subnet):
    return int(subnet.external_ids.get('ip_version', 4))


def is_subnet_ipv4(subnet):
    return get_subnet_ip_version(subnet) == 4


def is_subnet_ipv6(subnet):
    return get_subnet_ip_version(subnet) == 6


def get_subnet_gateway(subnet):
    return (
        subnet.options.get('router')
        if is_subnet_ipv4(subnet)
        else subnet.external_ids.get('router')
    )


def is_default_route(prefix):
    return prefix in (ovnconst.DEFAULT_ROUTE4, ovnconst.DEFAULT_ROUTE6)


def without_gateway_routes(db_routes):
    """
    The static routes of a router with an external gateway, without the
    default route the gateway added. A default route can not be set
    together with a gateway, so a default route is the gateway's.
    """
    return [
        route for route in db_routes if not is_default_route(route.ip_prefix)
    ]


def get_default_route(subnet):
    return (
        ovnconst.DEFAULT_ROUTE4
        if is_subnet_ipv4(subnet)
        else ovnconst.DEFAULT_ROUTE6
    )
