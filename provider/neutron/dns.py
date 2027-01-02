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
Names of VMs in the native DNS of OVN, the Neutron extension
dns-integration: the pure part (names, validation, records). See
docs/specs/dns.md.

A network has a dns_domain ('example.org.'), a port a dns_name ('vm1', or
the full 'vm1.example.org.'). A port of a network with a domain that has a
name and addresses gets the records of the short and the full name and PTR
records; several ports with one name answer with all their addresses. One
DNS row per network holds them.

Keys, written only while `[NETWORK] ovn-dns-enabled` is on:
- LS_DOMAIN: Logical_Switch.external_ids, the domain of the network.
- LSP_NAME: Logical_Switch_Port.external_ids, the dns_name of the port.
- KEY_OWNER / OWNER_DNS and KEY_NETWORK_ID: external_ids of the provider's
  DNS row, Copp row and of the DHCP_Options it wrote a domain to; the
  provider changes or removes only what carries them.

The validation is the one of neutron-lib (neutron_lib.api.validators.dns),
with the dns_domain of the network in place of the dns_domain option of
neutron.conf.
"""

from __future__ import absolute_import

import re

from netaddr import IPAddress

LS_DOMAIN = 'ovirt_dns_domain'
LSP_NAME = 'ovirt_dns_name'
KEY_OWNER = 'ovirt_device_owner'
OWNER_DNS = 'ovirt:dns'
KEY_NETWORK_ID = 'ovirt_network_id'
DHCP_DOMAIN_MARK = 'ovirt_dns_domain'

REST_DNS_DOMAIN = 'dns_domain'
REST_DNS_NAME = 'dns_name'
REST_DNS_ASSIGNMENT = 'dns_assignment'

EXTENSION = ('DNS Integration', 'dns-integration')

DEFAULT_DOMAIN = 'openstacklocal.'
FQDN_MAX_LEN = 255
LABEL_REGEX = re.compile(r'^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$')

DHCPV4_DOMAIN_NAME = 'domain_name'
DHCPV6_DOMAIN_SEARCH = 'domain_search'

DNS_OPTION_OVN_OWNED = 'ovn-owned'

COPP_PROTOCOL = 'dns'
METER_NAME = 'ovirt-dns'
METER_UNIT = 'pktps'


class DnsValueError(ValueError):
    pass


def _validate_format(data, max_len):
    """neutron-lib _validate_dns_format; raises DnsValueError."""
    trimmed = data[:-1] if data.endswith('.') else data
    if len(trimmed) > max_len:
        reason = "'{}' exceeds the {} character FQDN limit".format(
            trimmed, max_len
        )
    else:
        reason = _label_error(trimmed.split('.'))
    if reason:
        raise DnsValueError(
            "'{}' not a valid PQDN or FQDN. Reason: {}".format(data, reason)
        )


def _label_error(labels):
    for label in labels:
        if not label:
            return 'Encountered an empty component'
        if label.startswith('-') or label.endswith('-'):
            return "Name '{}' must not start or end with a hyphen".format(
                label
            )
        if not LABEL_REGEX.match(label):
            return (
                "Name '{}' must be 1-63 characters long, each of which can "
                'only be alphanumeric or a hyphen'.format(label)
            )
    if len(labels) > 1 and labels[-1].isdigit():
        return "TLD '{}' must not be all numeric".format(labels[-1])
    return None


def validate_dns_domain(data):
    """
    The dns_domain of a network: '' (none) or a FQDN, ending with a period.
    Returns it in lower case; raises DnsValueError.
    """
    if not isinstance(data, str):
        raise DnsValueError("'{}' is not a valid string".format(data))
    if not data:
        return ''
    if not data.endswith('.'):
        raise DnsValueError("'{}' is not a FQDN".format(data))
    _validate_format(data, FQDN_MAX_LEN)
    if len(data) > FQDN_MAX_LEN - 2:
        raise DnsValueError(
            "'{}' contains {} characters. Adding a sub-domain will cause it "
            'to exceed the maximum length of a FQDN of {}'.format(
                data, len(data), FQDN_MAX_LEN
            )
        )
    return data.lower()


def validate_dns_name_format(data):
    """
    The dns_name of a port, without looking at the network: '' (none), a
    PQDN or a FQDN. Returns it in lower case; raises DnsValueError.
    """
    if not isinstance(data, str):
        raise DnsValueError("'{}' is not a valid string".format(data))
    if data:
        _validate_format(data, FQDN_MAX_LEN)
    return data.lower()


def validate_dns_name_for_domain(name, domain):
    """
    neutron-lib _validate_dns_name_with_dns_domain, with the domain of the
    network; nothing to check while the network has none.
    """
    if not name or not domain:
        return
    higher_labels = '.' + domain
    if not name.endswith('.'):
        if len(name) + len(higher_labels) > FQDN_MAX_LEN:
            raise DnsValueError(
                "The dns_name passed is a PQDN and its size is '{}'. The "
                "dns_domain of the network is '{}', with a length of '{}'. "
                'When the two are concatenated to form a FQDN (with a '
                "'.' at the end), the resulting length exceeds the maximum "
                "size of '{}'".format(
                    len(name), domain, len(higher_labels), FQDN_MAX_LEN
                )
            )
        return
    if len(name) <= len(higher_labels) or not name.endswith(higher_labels):
        raise DnsValueError(
            'The dns_name passed is a FQDN. Its higher level labels must be '
            "equal to the dns_domain of the network, '{domain}'. It must "
            'also include one or more valid DNS labels to the left of '
            "'{domain}'".format(domain=domain)
        )


def names(dns_name, domain):
    """
    (hostname, fqdn) of a dns_name in a domain, the fqdn with the final
    period, as dns_assignment shows them.
    """
    if dns_name.endswith('.'):
        suffix = '.' + domain
        if domain and dns_name.endswith(suffix):
            return dns_name[: -len(suffix)], dns_name
        return dns_name[:-1], dns_name
    return dns_name, '{}.{}'.format(dns_name, domain)


def default_hostname(ip):
    """The hostname Neutron gives a port without a dns_name."""
    return 'host-' + str(ip).replace('.', '-').replace(':', '-')


def assignment(dns_name, domain, ips):
    """The dns_assignment of a port: one entry per address."""
    domain = domain or DEFAULT_DOMAIN
    result = []
    for ip in ips:
        hostname, fqdn = names(dns_name or default_hostname(ip), domain)
        result.append({'hostname': hostname, 'ip_address': ip, 'fqdn': fqdn})
    return result


def reverse_name(ip):
    """The PTR query name of an address, without the final period."""
    return IPAddress(ip).reverse_dns.rstrip('.')


def records(domain, ports):
    """
    The records of the DNS row of a network. ports: (dns_name, addresses)
    of its ports. Keys and names in lower case, without the final period,
    as OVN matches them; a name with several ports answers with all their
    addresses.
    """
    if not domain:
        return {}
    addresses = {}
    ptr = {}
    for dns_name, ips in ports:
        if not dns_name or not ips:
            continue
        hostname, fqdn = names(dns_name, domain)
        fqdn = fqdn.rstrip('.')
        for key in (hostname, fqdn):
            addresses.setdefault(key, set()).update(ips)
        for ip in ips:
            ptr[reverse_name(ip)] = fqdn
    result = {
        key: ' '.join(sorted(ips, key=IPAddress))
        for key, ips in addresses.items()
    }
    result.update(ptr)
    return result


def dhcp_domain_value(domain):
    """The value of the DHCP domain options: the domain without the final
    period, in double quotes, as OVN takes string options."""
    return '"{}"'.format(domain.rstrip('.'))


def owner_ids(network_id):
    return {KEY_OWNER: OWNER_DNS, KEY_NETWORK_ID: str(network_id)}


def is_owned(row, network_id=None):
    ids = row.external_ids
    return ids.get(KEY_OWNER) == OWNER_DNS and (
        network_id is None or ids.get(KEY_NETWORK_ID) == str(network_id)
    )
