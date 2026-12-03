# Copyright 2018-2021 Red Hat, Inc.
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
#
"""
Filters of list requests (?key=value). A key compares to the first value,
except:
- fixed_ips, as in Neutron: ip_address=, subnet_id= and ip_address_substr=;
  values of one key are alternatives, different keys must all match a fixed
  IP. openstacksdk 4.x sends a list value as its Python repr, e.g.
  "['ip_address=10.0.0.5']", which is understood too.
- name of a security group: any spelling of the default group's name finds
  it (see neutron.default_security_group).
"""

import ast
from collections import defaultdict

from handlers import GET
from neutron.default_security_group import is_default_group_name
from ovirt_provider_config_common import url_filter_exception

FIXED_IPS = 'fixed_ips'
FIXED_IP_KEYS = ('ip_address', 'subnet_id', 'ip_address_substr')
NAME = 'name'
SECURITY_GROUP_RULES = 'security_group_rules'


def filter_query_results(items, query):
    filter_exceptions = url_filter_exception().split(',')
    valid_filters = [
        (key, val)
        for (key, val) in query.items()
        if key not in filter_exceptions
    ]
    return list(
        filter(
            lambda item: all(_filter_query_result(item, valid_filters)), items
        )
    )


def should_be_filtered(response, query, path_parts, method):
    return (
        query
        and response
        and len(list(response.values())) == 1
        and len(path_parts) == 1
        and isinstance(list(response.values())[0], list)
        and method == GET
    )


def _compare_query_values(entity_value, query_value):
    if isinstance(entity_value, bool):
        return str(entity_value).lower() == query_value.lower()
    return entity_value == query_value


def _filter_query_result(result, valid_filters):
    return [_matches(result, k, v) for (k, v) in valid_filters]


def _matches(item, key, values):
    if key == FIXED_IPS:
        return _matches_fixed_ips(item.get(key) or [], values)
    if (
        key == NAME
        and SECURITY_GROUP_RULES in item
        and is_default_group_name(values[0])
    ):
        return is_default_group_name(item.get(key))
    return _compare_query_values(item.get(key), values[0])


def _matches_fixed_ips(fixed_ips, values):
    conditions = defaultdict(set)
    for value in values:
        for text in _list_items(value):
            key, _, wanted = text.partition('=')
            conditions[key.strip()].add(wanted.strip())
    return all(
        any(_fixed_ip_matches(fixed_ip, key, wanted) for fixed_ip in fixed_ips)
        for key, wanted in conditions.items()
    )


def _fixed_ip_matches(fixed_ip, key, wanted):
    if key not in FIXED_IP_KEYS:
        return False
    if key == 'ip_address_substr':
        address = fixed_ip.get('ip_address') or ''
        return any(part in address for part in wanted)
    return fixed_ip.get(key) in wanted


def _list_items(value):
    if value.startswith('['):
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return [value]
        if isinstance(parsed, (list, tuple)):
            return [str(item) for item in parsed]
    return [value]
