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
The Octavia v2 resources (load balancers, listeners, pools, members and
health monitors), as served by the `ovn` provider of ovirt-provider-ovn.

A load balancer and everything below it is kept as one JSON document (the
"model") in the external_ids of its VIP port. This module validates REST
input against that model and maps the model back to REST. It does not
touch OVN; the OVN rows are derived from the model in ovndb.lb_render.
"""
from __future__ import absolute_import

import uuid
from datetime import datetime

from netaddr import AddrFormatError
from netaddr import IPAddress

from neutron.mappers.base import RestDataError
from ovirt_provider_config_common import tenant_id

PROVIDER_NAME = 'ovn'
PROVIDER_DESCRIPTION = 'OVN native load balancer (ovirt-provider-ovn)'

PROTOCOL_TCP = 'TCP'
PROTOCOL_UDP = 'UDP'
PROTOCOL_SCTP = 'SCTP'
PROTOCOLS = (PROTOCOL_TCP, PROTOCOL_UDP, PROTOCOL_SCTP)
# Protocols Octavia knows, but the ovn provider does not serve
UNSUPPORTED_PROTOCOLS = ('HTTP', 'HTTPS', 'TERMINATED_HTTPS', 'PROMETHEUS')

ALGORITHM_SOURCE_IP_PORT = 'SOURCE_IP_PORT'
ALGORITHMS = (ALGORITHM_SOURCE_IP_PORT,)
UNSUPPORTED_ALGORITHMS = ('ROUND_ROBIN', 'LEAST_CONNECTIONS', 'SOURCE_IP')

HM_TYPE_TCP = 'TCP'
HM_TYPE_UDP_CONNECT = 'UDP-CONNECT'
HM_TYPES = (HM_TYPE_TCP, HM_TYPE_UDP_CONNECT)
UNSUPPORTED_HM_TYPES = ('HTTP', 'HTTPS', 'PING', 'SCTP', 'TLS-HELLO')
HM_TYPE_FOR_PROTOCOL = {
    PROTOCOL_TCP: HM_TYPE_TCP,
    PROTOCOL_UDP: HM_TYPE_UDP_CONNECT,
}

PROVISIONING_ACTIVE = 'ACTIVE'

OPERATING_ONLINE = 'ONLINE'
OPERATING_OFFLINE = 'OFFLINE'
OPERATING_DEGRADED = 'DEGRADED'
OPERATING_ERROR = 'ERROR'
OPERATING_NO_MONITOR = 'NO_MONITOR'

VIP_PORT_DEVICE_OWNER = 'Octavia'
VIP_PORT_NAME_PREFIX = 'octavia-lb-'
VIP_PORT_DEVICE_ID_PREFIX = 'lb-'
HM_PORT_DEVICE_OWNER = 'ovn-lb-hm:distributed'
HM_PORT_NAME_PREFIX = 'ovn-lb-hm-'

UNLIMITED = -1

# Query parameters of Octavia list requests that are no attribute filters
NON_FILTER_QUERY_KEYS = frozenset(
    (
        'limit',
        'marker',
        'page_reverse',
        'sort',
        'sort_key',
        'sort_dir',
        'fields',
        'tags',
        'tags-any',
        'not-tags',
        'not-tags-any',
    )
)


class LoadBalancerConfigError(RestDataError):
    """A request the ovn provider can not serve, answered with 400."""

    def __init__(self, message):
        super(LoadBalancerConfigError, self).__init__(message)
        self.message = message

    def __str__(self):
        return self.message


def new_id():
    return str(uuid.uuid4())


def utc_timestamp():
    return datetime.utcnow().replace(microsecond=0).isoformat()


# Field validation
#
# Each resource is described by a dict of Field objects. A field is either
# supported (stored in the model) or accepted only with its "neutral" value,
# which Octavia clients send by default; any other value is answered with
# 400, so a client never believes a feature is active when it is not.


_MISSING = object()


class Field(object):
    def __init__(
        self,
        kind,
        default=None,
        required=False,
        updatable=True,
        nullable=True,
        choices=None,
        unsupported_choices=(),
        minimum=None,
        maximum=None,
        neutral=_MISSING,
        stored=True,
    ):
        """
        kind -- str, bool, int, id, ip, list, dict or any
        neutral -- if set, the only accepted value(s) besides None; the field
            is not stored. A tuple lists several accepted values.
        stored -- False for fields that are accepted but not kept (project_id)
        """
        self.kind = kind
        self.default = default
        self.required = required
        self.updatable = updatable
        self.nullable = nullable
        self.choices = choices
        self.unsupported_choices = unsupported_choices
        self.minimum = minimum
        self.maximum = maximum
        self.neutral = neutral
        self.stored = stored and neutral is _MISSING


def _check_kind(name, field, value):
    if value is None:
        if not field.nullable:
            raise RestDataError(f'{name} must not be null')
        return
    kind = field.kind
    if kind == 'bool':
        if not isinstance(value, bool):
            raise RestDataError(f'{name} must be a boolean')
    elif kind == 'int':
        if isinstance(value, bool) or not isinstance(value, int):
            raise RestDataError(f'{name} must be an integer')
        if field.minimum is not None and value < field.minimum:
            raise RestDataError(f'{name} must be at least {field.minimum}')
        if field.maximum is not None and value > field.maximum:
            raise RestDataError(f'{name} must be at most {field.maximum}')
    elif kind in ('str', 'id'):
        if not isinstance(value, str):
            raise RestDataError(f'{name} must be a string')
        if kind == 'id' and not value:
            raise RestDataError(f'{name} must not be empty')
    elif kind == 'ip':
        if not isinstance(value, str) or not is_ip_address(value):
            raise RestDataError(f'{name} is not a valid IP address: {value}')
    elif kind == 'list':
        if not isinstance(value, list):
            raise RestDataError(f'{name} must be a list')
    elif kind == 'dict':
        if not isinstance(value, dict):
            raise RestDataError(f'{name} must be an object')


def _check_value(resource, name, field, value):
    _check_kind(name, field, value)
    if value is None:
        return
    if field.neutral is not _MISSING:
        neutral = (
            field.neutral
            if isinstance(field.neutral, tuple)
            else (field.neutral,)
        )
        if value not in neutral:
            raise LoadBalancerConfigError(
                f'{resource} {name} is not supported by the '
                f'{PROVIDER_NAME} provider'
            )
        return
    if field.choices is not None and value not in field.choices:
        if value in field.unsupported_choices:
            raise LoadBalancerConfigError(
                f'{resource} {name} {value} is not supported by the '
                f'{PROVIDER_NAME} provider. Supported: '
                f'{", ".join(field.choices)}'
            )
        raise RestDataError(
            f'Invalid {resource} {name} {value}. Supported: '
            f'{", ".join(field.choices)}'
        )
    if name == 'tags':
        if not all(isinstance(tag, str) for tag in value):
            raise RestDataError('tags must be a list of strings')


def validate_body(resource, spec, body, create, nested=()):
    """
    Validate a create (create=True) or update body against the field spec
    and return the values to store. Keys listed in nested are left in the
    body for the caller (fully populated create).
    """
    if not isinstance(body, dict):
        raise RestDataError(f'{resource} must be an object')
    unknown = set(body) - set(spec) - set(nested)
    if unknown:
        raise RestDataError(
            f'Invalid attributes for {resource}: {", ".join(sorted(unknown))}'
        )
    values = {}
    for name, field in spec.items():
        if name not in body:
            if create and field.required:
                raise RestDataError(f'{resource} {name} is mandatory')
            if create and field.stored:
                values[name] = (
                    list(field.default)
                    if isinstance(field.default, list)
                    else field.default
                )
            continue
        value = body[name]
        if not create and not field.updatable:
            raise RestDataError(f'{resource} {name} can not be updated')
        if field.required and value is None:
            raise RestDataError(f'{resource} {name} must not be null')
        _check_value(resource, name, field, value)
        if field.stored:
            if value is None and field.default is not None:
                value = (
                    list(field.default)
                    if isinstance(field.default, list)
                    else field.default
                )
            values[name] = value
    return values


def is_ip_address(value):
    try:
        IPAddress(value)
    except (AddrFormatError, ValueError, TypeError):
        return False
    return ':' in value or value.count('.') == 3


_COMMON = {
    'name': Field('str', default=''),
    'description': Field('str', default=''),
    'admin_state_up': Field('bool', default=True, nullable=False),
    'tags': Field('list', default=[]),
    'project_id': Field('str', stored=False),
    'tenant_id': Field('str', stored=False),
}

LOAD_BALANCER_FIELDS = dict(
    _COMMON,
    vip_address=Field('ip', updatable=False),
    vip_network_id=Field('id', updatable=False),
    vip_subnet_id=Field('id', updatable=False),
    vip_port_id=Field('id', updatable=False),
    vip_qos_policy_id=Field('id', neutral=()),
    vip_sg_ids=Field('list', neutral=([],)),
    vip_vnic_type=Field('str', neutral='normal', updatable=False),
    additional_vips=Field('list', neutral=([],), updatable=False),
    provider=Field('str', neutral=PROVIDER_NAME, updatable=False),
    flavor_id=Field('id', neutral=(), updatable=False),
    availability_zone=Field('str', neutral=(), updatable=False),
)

LISTENER_FIELDS = dict(
    _COMMON,
    loadbalancer_id=Field('id', updatable=False, stored=False),
    protocol=Field(
        'str',
        required=True,
        updatable=False,
        choices=PROTOCOLS,
        unsupported_choices=UNSUPPORTED_PROTOCOLS,
    ),
    protocol_port=Field(
        'int', required=True, updatable=False, minimum=1, maximum=65535
    ),
    default_pool_id=Field('id'),
    connection_limit=Field('int', neutral=UNLIMITED),
    # Accepted and returned, but OVN has no per load balancer timeouts
    timeout_client_data=Field('int', default=50000, minimum=0),
    timeout_member_connect=Field('int', default=5000, minimum=0),
    timeout_member_data=Field('int', default=50000, minimum=0),
    timeout_tcp_inspect=Field('int', default=0, minimum=0),
    allowed_cidrs=Field('list', neutral=([],)),
    insert_headers=Field('dict', neutral=({},)),
    default_tls_container_ref=Field('str', neutral=()),
    sni_container_refs=Field('list', neutral=([],)),
    client_ca_tls_container_ref=Field('str', neutral=()),
    client_authentication=Field('str', neutral='NONE'),
    client_crl_container_ref=Field('str', neutral=()),
    tls_ciphers=Field('str', neutral=()),
    tls_versions=Field('list', neutral=([],)),
    alpn_protocols=Field('list', neutral=([],)),
    hsts_max_age=Field('int', neutral=()),
    hsts_include_subdomains=Field('bool', neutral=False),
    hsts_preload=Field('bool', neutral=False),
)

POOL_FIELDS = dict(
    _COMMON,
    loadbalancer_id=Field('id', updatable=False, stored=False),
    listener_id=Field('id', updatable=False, stored=False),
    protocol=Field(
        'str',
        required=True,
        updatable=False,
        choices=PROTOCOLS,
        unsupported_choices=UNSUPPORTED_PROTOCOLS + ('PROXY', 'PROXYV2'),
    ),
    lb_algorithm=Field(
        'str',
        required=True,
        choices=ALGORITHMS,
        unsupported_choices=UNSUPPORTED_ALGORITHMS,
    ),
    session_persistence=Field('dict', neutral=()),
    tls_enabled=Field('bool', neutral=False),
    tls_container_ref=Field('str', neutral=()),
    ca_tls_container_ref=Field('str', neutral=()),
    crl_container_ref=Field('str', neutral=()),
    tls_ciphers=Field('str', neutral=()),
    tls_versions=Field('list', neutral=([],)),
    alpn_protocols=Field('list', neutral=([],)),
)

MEMBER_FIELDS = dict(
    _COMMON,
    address=Field('ip', required=True, updatable=False),
    protocol_port=Field(
        'int', required=True, updatable=False, minimum=1, maximum=65535
    ),
    subnet_id=Field('id', updatable=False),
    # OVN has no weighted backends: 0 disables the member, 1 is the default
    weight=Field('int', default=1, nullable=False, minimum=0, maximum=1),
    backup=Field('bool', neutral=False),
    monitor_address=Field('ip', neutral=()),
    monitor_port=Field('int', neutral=()),
    request_sriov=Field('bool', neutral=False, updatable=False),
)
del MEMBER_FIELDS['description']

HEALTH_MONITOR_FIELDS = dict(
    _COMMON,
    pool_id=Field('id', updatable=False, stored=False),
    type=Field(
        'str',
        required=True,
        updatable=False,
        choices=HM_TYPES,
        unsupported_choices=UNSUPPORTED_HM_TYPES,
    ),
    delay=Field('int', required=True, minimum=1),
    timeout=Field('int', required=True, minimum=1),
    max_retries=Field('int', required=True, minimum=1, maximum=10),
    max_retries_down=Field(
        'int', default=3, nullable=False, minimum=1, maximum=10
    ),
    http_method=Field('str', neutral=()),
    http_version=Field('str', neutral=()),
    url_path=Field('str', neutral=()),
    expected_codes=Field('str', neutral=()),
    domain_name=Field('str', neutral=()),
)
del HEALTH_MONITOR_FIELDS['description']


def validate_health_monitor_timing(values):
    if values['timeout'] > values['delay']:
        raise RestDataError(
            'The health monitor timeout must not be greater than its delay'
        )


def validate_tags(values):
    tags = values.get('tags')
    if tags and len(tags) != len(set(tags)):
        raise RestDataError('tags must be unique')


# Model to REST


def _id_list(ids):
    return [{'id': item_id} for item_id in ids]


def _common_rest(obj, provisioning, operating):
    return {
        'id': obj['id'],
        'name': obj.get('name', ''),
        'admin_state_up': obj['admin_state_up'],
        'project_id': tenant_id(),
        'tenant_id': tenant_id(),
        'provisioning_status': provisioning,
        'operating_status': operating,
        'tags': list(obj.get('tags') or []),
        'created_at': obj.get('created_at'),
        'updated_at': obj.get('updated_at'),
    }


def pool_listener_ids(model, pool_id):
    return sorted(
        listener['id']
        for listener in model['listeners'].values()
        if listener.get('default_pool_id') == pool_id
    )


def load_balancer_to_rest(model, statuses):
    rest = _common_rest(model, PROVISIONING_ACTIVE, statuses.get(model['id']))
    rest.update(
        {
            'description': model.get('description', ''),
            'provider': PROVIDER_NAME,
            'flavor_id': None,
            'availability_zone': None,
            'vip_address': model['vip_address'],
            'vip_network_id': model['vip_network_id'],
            'vip_subnet_id': model['vip_subnet_id'],
            'vip_port_id': model['vip_port_id'],
            'vip_qos_policy_id': None,
            'vip_vnic_type': 'normal',
            'vip_sg_ids': [],
            'additional_vips': [],
            'listeners': _id_list(sorted(model['listeners'])),
            'pools': _id_list(sorted(model['pools'])),
        }
    )
    return rest


def listener_to_rest(model, listener, statuses):
    rest = _common_rest(
        listener, PROVISIONING_ACTIVE, statuses.get(listener['id'])
    )
    rest.update(
        {
            'description': listener.get('description', ''),
            'protocol': listener['protocol'],
            'protocol_port': listener['protocol_port'],
            'default_pool_id': listener.get('default_pool_id'),
            'loadbalancers': _id_list([model['id']]),
            'connection_limit': UNLIMITED,
            'timeout_client_data': listener.get('timeout_client_data'),
            'timeout_member_connect': listener.get('timeout_member_connect'),
            'timeout_member_data': listener.get('timeout_member_data'),
            'timeout_tcp_inspect': listener.get('timeout_tcp_inspect'),
            'l7policies': [],
            'insert_headers': {},
            'allowed_cidrs': None,
            'default_tls_container_ref': None,
            'sni_container_refs': [],
            'client_ca_tls_container_ref': None,
            'client_authentication': 'NONE',
            'client_crl_container_ref': None,
            'tls_ciphers': None,
            'tls_versions': None,
            'alpn_protocols': None,
            'hsts_max_age': None,
            'hsts_include_subdomains': False,
            'hsts_preload': False,
        }
    )
    return rest


def pool_to_rest(model, pool, statuses):
    rest = _common_rest(pool, PROVISIONING_ACTIVE, statuses.get(pool['id']))
    rest.update(
        {
            'description': pool.get('description', ''),
            'protocol': pool['protocol'],
            'lb_algorithm': pool['lb_algorithm'],
            'session_persistence': None,
            'healthmonitor_id': pool.get('healthmonitor_id'),
            'listeners': _id_list(pool_listener_ids(model, pool['id'])),
            'loadbalancers': _id_list([model['id']]),
            'members': _id_list(sorted(pool['members'])),
            'tls_enabled': False,
            'tls_container_ref': None,
            'ca_tls_container_ref': None,
            'crl_container_ref': None,
            'tls_ciphers': None,
            'tls_versions': None,
            'alpn_protocols': None,
        }
    )
    return rest


def member_to_rest(member, statuses):
    rest = _common_rest(
        member, PROVISIONING_ACTIVE, statuses.get(member['id'])
    )
    rest.update(
        {
            'address': member['address'],
            'protocol_port': member['protocol_port'],
            'subnet_id': member.get('subnet_id'),
            'weight': member['weight'],
            'backup': False,
            'monitor_address': None,
            'monitor_port': None,
            'vnic_type': 'normal',
        }
    )
    return rest


def health_monitor_to_rest(health_monitor, statuses):
    rest = _common_rest(
        health_monitor,
        PROVISIONING_ACTIVE,
        statuses.get(health_monitor['id']),
    )
    rest.update(
        {
            'type': health_monitor['type'],
            'delay': health_monitor['delay'],
            'timeout': health_monitor['timeout'],
            'max_retries': health_monitor['max_retries'],
            'max_retries_down': health_monitor['max_retries_down'],
            'http_method': None,
            'http_version': None,
            'url_path': None,
            'expected_codes': None,
            'domain_name': None,
            'pools': _id_list([health_monitor['pool_id']]),
        }
    )
    return rest


# Operating status


def compute_operating_statuses(model, member_monitor_status):
    """
    Return {resource id: operating status} for every resource of the load
    balancer.

    member_monitor_status -- function (pool, member) returning the OVN
        service monitor status of the member: 'online', 'offline', 'error'
        or None when OVN does not monitor it (yet). None instead of a
        function when the provider can not read the monitor results; then
        monitored members are reported ONLINE.
    """
    statuses = {}
    lb_up = model['admin_state_up']
    for health_monitor in model['healthmonitors'].values():
        statuses[health_monitor['id']] = (
            OPERATING_ONLINE
            if lb_up and health_monitor['admin_state_up']
            else OPERATING_OFFLINE
        )

    for pool in model['pools'].values():
        health_monitor = model['healthmonitors'].get(
            pool.get('healthmonitor_id')
        )
        monitored = (
            health_monitor is not None and health_monitor['admin_state_up']
        )
        member_statuses = []
        for member in pool['members'].values():
            if not member['admin_state_up']:
                status = OPERATING_OFFLINE
            elif not monitored:
                status = OPERATING_NO_MONITOR
            else:
                status = _monitored_member_status(
                    member_monitor_status, pool, member
                )
                member_statuses.append(status)
            statuses[member['id']] = status
        if not lb_up or not pool['admin_state_up']:
            statuses[pool['id']] = OPERATING_OFFLINE
        else:
            statuses[pool['id']] = _aggregate(member_statuses)

    listener_statuses = []
    for listener in model['listeners'].values():
        if not lb_up or not listener['admin_state_up']:
            status = OPERATING_OFFLINE
        else:
            pool_status = statuses.get(listener.get('default_pool_id'))
            status = (
                OPERATING_DEGRADED
                if pool_status in (OPERATING_DEGRADED, OPERATING_ERROR)
                else OPERATING_ONLINE
            )
            listener_statuses.append(status)
        statuses[listener['id']] = status

    if not lb_up:
        statuses[model['id']] = OPERATING_OFFLINE
    elif OPERATING_DEGRADED in listener_statuses:
        statuses[model['id']] = OPERATING_DEGRADED
    else:
        statuses[model['id']] = OPERATING_ONLINE
    return statuses


def _monitored_member_status(member_monitor_status, pool, member):
    if member_monitor_status is None:
        return OPERATING_ONLINE
    status = member_monitor_status(pool, member)
    if status == 'online':
        return OPERATING_ONLINE
    if status in ('offline', 'error'):
        return OPERATING_ERROR
    return OPERATING_NO_MONITOR


def _aggregate(member_statuses):
    if not member_statuses:
        return OPERATING_ONLINE
    errors = member_statuses.count(OPERATING_ERROR)
    if errors == len(member_statuses):
        return OPERATING_ERROR
    if errors:
        return OPERATING_DEGRADED
    return OPERATING_ONLINE


def status_tree(model, statuses):
    def entry(obj, extra=None):
        data = {
            'id': obj['id'],
            'name': obj.get('name', ''),
            'provisioning_status': PROVISIONING_ACTIVE,
            'operating_status': statuses.get(obj['id']),
        }
        data.update(extra or {})
        return data

    def pool_entry(pool):
        extra = {
            'members': [
                entry(
                    member,
                    {
                        'address': member['address'],
                        'protocol_port': member['protocol_port'],
                    },
                )
                for _, member in sorted(pool['members'].items())
            ]
        }
        health_monitor = model['healthmonitors'].get(
            pool.get('healthmonitor_id')
        )
        if health_monitor:
            extra['health_monitor'] = entry(
                health_monitor, {'type': health_monitor['type']}
            )
        return entry(pool, extra)

    listeners = []
    for _, listener in sorted(model['listeners'].items()):
        pool = model['pools'].get(listener.get('default_pool_id'))
        listeners.append(
            entry(listener, {'pools': [pool_entry(pool)] if pool else []})
        )
    return {
        'statuses': {
            'loadbalancer': entry(
                model,
                {
                    'listeners': listeners,
                    'pools': [
                        pool_entry(pool)
                        for _, pool in sorted(model['pools'].items())
                    ],
                },
            )
        }
    }


def empty_stats():
    return {
        'bytes_in': 0,
        'bytes_out': 0,
        'active_connections': 0,
        'total_connections': 0,
        'request_errors': 0,
    }


def quota():
    return {
        'load_balancer': UNLIMITED,
        'loadbalancer': UNLIMITED,
        'listener': UNLIMITED,
        'pool': UNLIMITED,
        'member': UNLIMITED,
        'health_monitor': UNLIMITED,
        'healthmonitor': UNLIMITED,
        'l7policy': UNLIMITED,
        'l7rule': UNLIMITED,
    }


# Filters on a parent id, matched against the list of references
REFERENCE_FILTERS = {
    'loadbalancer_id': 'loadbalancers',
    'listener_id': 'listeners',
    'pool_id': 'pools',
}


def filter_items(items, query, exceptions=()):
    """
    Keep the items whose attributes equal the query values. Values compare
    as strings, booleans case-insensitively, as the networking API does.
    """
    filters = [
        (key, values[0])
        for key, values in query.items()
        if key not in NON_FILTER_QUERY_KEYS and key not in exceptions
    ]

    def matches(item):
        for key, wanted in filters:
            references = REFERENCE_FILTERS.get(key)
            if key not in item and references in item:
                # ?loadbalancer_id= on listeners and pools, ?listener_id= on
                # pools, ?pool_id= on health monitors
                if wanted not in [ref['id'] for ref in item[references]]:
                    return False
                continue
            value = item.get(key)
            if isinstance(value, bool):
                if str(value).lower() != wanted.lower():
                    return False
            elif value is None:
                if wanted not in ('', 'None', 'null'):
                    return False
            elif str(value) != wanted:
                return False
        return True

    tags = query.get('tags')
    any_tags = query.get('tags-any')

    def tag_matches(item):
        item_tags = set(item.get('tags') or [])
        if tags and not set(','.join(tags).split(',')) <= item_tags:
            return False
        if any_tags and not set(','.join(any_tags).split(',')) & item_tags:
            return False
        return True

    return [item for item in items if matches(item) and tag_matches(item)]
