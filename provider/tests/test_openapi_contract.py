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
The bodies of the API against the OpenAPI contracts in docs/openapi:

- responses: what the mappers make of OVN rows (row2rest and the load
  balancer *_to_rest), and the bodies of the routes that need no OVN data,
  validated against the schemas of the contract;
- requests: the attributes the mappers accept match the properties of the
  closed request schemas, and full requests that the contract allows pass
  the mappers' validation;
- errors: both error formats.

It needs jsonschema and PyYAML, which the openapi tox environment has
(through openapi-spec-validator); without them the module is skipped.
"""

from __future__ import absolute_import

import io
import json
import os
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

jsonschema = pytest.importorskip('jsonschema')
yaml = pytest.importorskip('yaml')

import neutron.mappers.load_balancers as lbm  # noqa: E402
from handlers import keystone_responses  # noqa: E402
from handlers import lbaas_responses  # noqa: E402
from handlers import neutron_responses  # noqa: E402
from handlers.base_handler import ERROR_MESSAGE  # noqa: E402
from handlers.base_handler import GET  # noqa: E402
from handlers.base_handler import POST  # noqa: E402
from handlers.load_balancer import LoadBalancerHandler  # noqa: E402
from handlers.selecting_handler import SelectingHandler  # noqa: E402
from neutron.mappers.floating_ips import FloatingIP  # noqa: E402
from neutron.mappers.floating_ips import FloatingipMapper  # noqa: E402
from neutron.mappers.networks import Network  # noqa: E402
from neutron.mappers.networks import NetworkMapper  # noqa: E402
from neutron.mappers.ports import NetworkPort  # noqa: E402
from neutron.mappers.ports import PortMapper  # noqa: E402
from neutron.mappers.routers import AddRouterInterfaceMapper  # noqa: E402
from neutron.mappers.routers import ExtraRoutesMapper  # noqa: E402
from neutron.mappers.routers import Router  # noqa: E402
from neutron.mappers.routers import RouterInterface  # noqa: E402
from neutron.mappers.routers import RouterMapper  # noqa: E402
from neutron.mappers.security_groups import SecurityGroup  # noqa: E402
from neutron.mappers.security_groups import SecurityGroupMapper  # noqa: E402
from neutron.mappers.security_groups import SecurityGroupRule  # noqa: E402
from neutron.mappers.security_groups import (  # noqa: E402
    SecurityGroupRuleMapper,
)
from neutron.mappers.subnets import SubnetMapper  # noqa: E402
from neutron.neutron_api import NeutronApi  # noqa: E402
from ovn_north_data import OvnNorthData  # noqa: E402

SPEC_DIR = os.path.join(
    os.path.dirname(__file__), os.pardir, os.pardir, 'docs', 'openapi'
)


def load_spec(name):
    with open(os.path.join(SPEC_DIR, name)) as spec_file:
        return yaml.safe_load(spec_file)


NETWORK_SPEC = load_spec('network-v2.yaml')
IDENTITY_SPEC = load_spec('identity-v2.yaml')
LB_SPEC = load_spec('load-balancer-v2.yaml')


def as_json(instance):
    return json.loads(json.dumps(instance))


def validate(spec, schema, instance):
    """
    Validate instance against schema, a component name or a schema of the
    spec, with the $refs of the spec resolved.
    """
    if isinstance(schema, str):
        schema = {'$ref': '#/components/schemas/' + schema}
    root = dict(spec, **schema)
    validator = jsonschema.Draft202012Validator(
        root, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )
    errors = sorted(
        validator.iter_errors(as_json(instance)), key=lambda e: e.path
    )
    assert not errors, '\n'.join(
        '{}: {}'.format('/'.join(map(str, e.path)), e.message) for e in errors
    )


def response_schema(spec, path, method, code='200'):
    operation = spec['paths'][path][method]
    content = operation['responses'][code]['content']
    return content['application/json']['schema']


def uid():
    return str(uuid.uuid4())


NET_ID, SUBNET_ID, PORT_ID, ROUTER_ID = uid(), uid(), uid(), uid()


def ls(ports=(), **external_ids):
    ids = {'ovirt_network_name': 'net', 'mtu': '1442'}
    ids.update(external_ids)
    return SimpleNamespace(
        uuid=NET_ID,
        name='ovirt-net',
        external_ids=ids,
        ports=list(ports),
        acls=[],
    )


def service_proxy_port():
    return SimpleNamespace(
        name='ovnsvc-' + NET_ID,
        type='localport',
        addresses=['02:00:00:00:00:02 10.0.0.3'],
        external_ids={'ovirt_service_proxy_port': '9443'},
    )


def localnet(tag=None):
    return SimpleNamespace(
        options={'network_name': 'physnet'}, tag=[tag] if tag else []
    )


def dhcp(cidr='10.0.0.0/24', version=4, **extra):
    options = {'router': '10.0.0.1', 'dns_server': '{8.8.8.8,1.1.1.1}'}
    external_ids = {'ovirt_network_id': NET_ID, 'ip_version': str(version)}
    if version == 6:
        options = {}
        external_ids['ovirt_ipv6_address_mode'] = 'dhcpv6_stateless'
    external_ids.update(extra)
    return SimpleNamespace(
        uuid=SUBNET_ID, cidr=cidr, options=options, external_ids=external_ids
    )


def lsp(
    addresses=('fa:16:3e:00:00:01 dynamic',),
    dynamic=('fa:16:3e:00:00:01 10.0.0.5',),
    **external_ids
):
    ids = {
        'ovirt_nic_name': 'nic1',
        'ovirt_device_id': uid(),
        'ovirt_device_owner': 'oVirt',
    }
    ids.update(external_ids)
    return SimpleNamespace(
        uuid=uid(),
        name=PORT_ID,
        type='',
        addresses=list(addresses),
        dynamic_addresses=list(dynamic),
        external_ids=ids,
        options={'requested-chassis': 'host1'},
        up=[True],
        enabled=[],
        port_security=['fa:16:3e:00:00:01'],
        tag=[],
    )


def lr(**external_ids):
    route = SimpleNamespace(ip_prefix='192.168.0.0/24', nexthop='10.0.0.9')
    return SimpleNamespace(
        uuid=ROUTER_ID,
        name='r1',
        enabled=[],
        static_routes=[route],
        external_ids=dict(external_ids),
    )


class TestNetworkResponses(object):
    @pytest.mark.parametrize(
        'network',
        [
            Network(ls(), None),
            Network(ls(ovirt_description='d'), localnet()),
            Network(ls(ovn_metadata_enabled='True'), localnet(tag=42)),
            Network(
                ls(
                    ports=[service_proxy_port()],
                    ovn_service_proxy_enabled='True',
                ),
                None,
            ),
            Network(ls(ovn_service_proxy_enabled='True'), None),
        ],
        ids=['internal', 'flat', 'vlan', 'service-proxy', 'proxy-no-subnet'],
    )
    def test_network(self, network):
        validate(NETWORK_SPEC, 'Network', NetworkMapper.row2rest(network))

    @pytest.mark.parametrize(
        'subnet',
        [
            dhcp(ovirt_name='s1'),
            dhcp(),
            dhcp(cidr='fd00::/64', version=6),
        ],
        ids=['ipv4', 'unnamed', 'ipv6'],
    )
    def test_subnet(self, subnet):
        validate(NETWORK_SPEC, 'Subnet', SubnetMapper.row2rest(subnet))

    @pytest.mark.parametrize(
        'port',
        [
            NetworkPort(lsp(), ls(), dhcp(), None),
            NetworkPort(
                lsp(ovirt_security_groups='ovirt_' + uid().replace('-', '_')),
                ls(),
                dhcp(),
                None,
            ),
            NetworkPort(
                lsp(addresses=('fa:16:3e:00:00:01 10.0.0.7',), dynamic=()),
                ls(),
                dhcp(),
                None,
            ),
            NetworkPort(lsp(addresses=(), dynamic=()), ls(), None, None),
            NetworkPort(
                lsp(
                    addresses=('router',),
                    dynamic=(),
                    ovirt_device_owner='network:router_interface',
                ),
                ls(),
                dhcp(),
                SimpleNamespace(networks=['10.0.0.1/24']),
            ),
            NetworkPort(
                lsp(
                    addresses=('fa:16:3e:00:00:01 10.0.0.7 10.0.0.8',),
                    dynamic=(),
                ),
                ls(),
                dhcp(),
                None,
            ),
        ],
        ids=[
            'dynamic',
            'security-groups',
            'static',
            'no-address',
            'router',
            'several-addresses',
        ],
    )
    def test_port(self, port):
        validate(NETWORK_SPEC, 'Port', PortMapper.row2rest(port))

    def test_dns_integration(self):
        with mock.patch(
            'neutron.mappers.networks.dns_enabled', return_value=True
        ), mock.patch('neutron.mappers.ports.dns_enabled', return_value=True):
            network = NetworkMapper.row2rest(
                Network(ls(ovirt_dns_domain='example.org.'), None)
            )
            named = PortMapper.row2rest(
                NetworkPort(
                    lsp(ovirt_dns_name='vm1'),
                    ls(ovirt_dns_domain='example.org.'),
                    dhcp(),
                    None,
                )
            )
            unnamed = PortMapper.row2rest(
                NetworkPort(lsp(), ls(), dhcp(), None)
            )
        assert network['dns_domain'] == 'example.org.'
        assert named['dns_assignment'][0]['fqdn'] == 'vm1.example.org.'
        assert unnamed['dns_name'] == ''
        validate(NETWORK_SPEC, 'Network', network)
        validate(NETWORK_SPEC, 'Port', named)
        validate(NETWORK_SPEC, 'Port', unnamed)

    @pytest.mark.parametrize(
        'schema,body',
        [
            ('NetworkCreate', {'name': 'n', 'dns_domain': 'example.org.'}),
            ('NetworkUpdate', {'dns_domain': ''}),
            ('NetworkUpdate', {'dns_domain': None}),
            ('PortCreate', {'network_id': NET_ID, 'dns_name': 'vm1'}),
            ('PortUpdate', {'dns_name': 'vm1.example.org.'}),
            ('PortUpdate', {'dns_name': None}),
        ],
    )
    def test_dns_integration_requests(self, schema, body):
        validate(NETWORK_SPEC, schema, body)
        with mock.patch(
            'neutron.mappers.networks.dns_enabled', return_value=True
        ), mock.patch('neutron.mappers.ports.dns_enabled', return_value=True):
            if schema.startswith('Network'):
                assert NetworkMapper.dns_domain_from_rest(body) is not None
            else:
                assert PortMapper.dns_name_from_rest(body) is not None

    @pytest.mark.parametrize(
        'router',
        [
            Router(lr(), None, None, None),
            Router(
                lr(ovirt_enable_snat='true', ovirt_description='gw'),
                NET_ID,
                SUBNET_ID,
                '172.24.0.10',
            ),
        ],
        ids=['internal', 'gateway'],
    )
    def test_router(self, router):
        validate(NETWORK_SPEC, 'Router', RouterMapper.row2rest(router))

    def test_router_interface(self):
        interface = RouterInterface(ROUTER_ID, NET_ID, PORT_ID, SUBNET_ID)
        validate(
            NETWORK_SPEC,
            'RouterInterface',
            AddRouterInterfaceMapper.row2rest(interface),
        )

    @pytest.mark.parametrize(
        'associated', [False, True, 'second-address'], ids=str
    )
    def test_floating_ip(self, associated):
        fixed_ip = (
            {'ovirt_fip_fixed_ip': '10.0.0.8'}
            if associated == 'second-address'
            else {}
        )
        fip = lsp(
            addresses=('fa:16:3e:00:00:09 172.24.0.20',),
            dynamic=(),
            ovirt_floatingip='true',
            ovirt_floatingip_router_id=ROUTER_ID,
            ovirt_description='fip',
            ovirt_created_at='2026-12-03T10:00:00',
            **fixed_ip,
        )
        fip.name = uid()
        port = (
            NetworkPort(
                lsp(
                    addresses=('fa:16:3e:00:00:01 10.0.0.7 10.0.0.8',),
                    dynamic=(),
                ),
                ls(),
                dhcp(),
                None,
            )
            if associated
            else None
        )
        rest = FloatingipMapper.row2rest(FloatingIP(fip, ls(), dhcp(), port))
        validate(NETWORK_SPEC, 'FloatingIp', rest)
        if associated == 'second-address':
            assert rest['fixed_ip_address'] == '10.0.0.8'

    def test_security_group(self):
        group = SimpleNamespace(
            uuid=OvnNorthData.SECURITY_GROUP_ID,
            name=OvnNorthData.SECURITY_GROUP.name,
            external_ids=dict(
                OvnNorthData.SECURITY_GROUP.external_ids,
                ovirt_created_at='2026-12-03T10:00:00',
                ovirt_updated_at='2026-12-03T10:00:00',
            ),
            ports=[],
        )
        rules = [
            SecurityGroupRule(rule, group)
            for rule in (
                OvnNorthData.SECURITY_GROUP_RULE_01,
                OvnNorthData.SECURITY_GROUP_RULE_02,
                OvnNorthData.SECURITY_GROUP_RULE_03,
            )
        ]
        rest = SecurityGroupMapper.row2rest(SecurityGroup(group, rules))
        validate(NETWORK_SPEC, 'SecurityGroup', rest)
        for rule in rules:
            validate(
                NETWORK_SPEC,
                'SecurityGroupRule',
                SecurityGroupRuleMapper.row2rest(rule),
            )


def lb_model():
    """A load balancer with every kind of child, built as the API does."""
    api = object.__new__(NeutronApi)
    api.ovn_north = mock.MagicMock()
    api.ovn_north.get_dhcp.return_value = SimpleNamespace(
        uuid=SUBNET_ID, cidr='10.0.0.0/24'
    )
    model = {
        'id': uid(),
        'name': 'lb1',
        'description': '',
        'admin_state_up': True,
        'tags': ['t'],
        'created_at': lbm.utc_timestamp(),
        'updated_at': None,
        'vip_network_id': NET_ID,
        'vip_subnet_id': SUBNET_ID,
        'vip_address': '10.0.0.30',
        'vip_port_id': PORT_ID,
        'vip_port_owned': True,
        'listeners': {},
        'pools': {},
        'healthmonitors': {},
    }
    api._model_add_listener(
        model,
        {
            'name': 'l1',
            'protocol': 'TCP',
            'protocol_port': 80,
            'default_pool': {
                'protocol': 'TCP',
                'lb_algorithm': 'SOURCE_IP_PORT',
                'members': [
                    {'address': '10.0.0.40', 'protocol_port': 8080},
                ],
                'healthmonitor': {
                    'type': 'TCP',
                    'delay': 5,
                    'timeout': 3,
                    'max_retries': 2,
                },
            },
        },
        lbm.utc_timestamp(),
    )
    return model


class TestLoadBalancerResponses(object):
    @pytest.fixture
    def model(self):
        return lb_model()

    @pytest.fixture
    def statuses(self, model):
        return lbm.compute_operating_statuses(model, None)

    def test_load_balancer(self, model, statuses):
        rest = lbm.load_balancer_to_rest(model, statuses)
        validate(LB_SPEC, 'LoadBalancer', rest)

    def test_children(self, model, statuses):
        [listener] = model['listeners'].values()
        [pool] = model['pools'].values()
        [member] = pool['members'].values()
        [monitor] = model['healthmonitors'].values()
        validate(
            LB_SPEC,
            'Listener',
            lbm.listener_to_rest(model, listener, statuses),
        )
        validate(LB_SPEC, 'Pool', lbm.pool_to_rest(model, pool, statuses))
        validate(LB_SPEC, 'Member', lbm.member_to_rest(member, statuses))
        validate(
            LB_SPEC,
            'HealthMonitor',
            lbm.health_monitor_to_rest(monitor, statuses),
        )

    def test_status_tree_stats_quota(self, model, statuses):
        validate(LB_SPEC, 'StatusTree', lbm.status_tree(model, statuses))
        validate(LB_SPEC, 'Stats', lbm.empty_stats())
        validate(LB_SPEC, 'Quota', lbm.quota())


STATIC_ROUTES = [
    ('network', NETWORK_SPEC, neutron_responses, ''),
    ('network', NETWORK_SPEC, neutron_responses, 'extensions'),
    ('identity', IDENTITY_SPEC, keystone_responses, ''),
    ('identity', IDENTITY_SPEC, keystone_responses, 'tenants'),
    ('lb', LB_SPEC, lbaas_responses, ''),
    ('lb', LB_SPEC, lbaas_responses, 'lbaas/providers'),
    ('lb', LB_SPEC, lbaas_responses, 'lbaas/quotas'),
    ('lb', LB_SPEC, lbaas_responses, 'lbaas/quotas/defaults'),
]


class TestStaticRoutes(object):
    """GET routes whose bodies need no OVN data."""

    @pytest.mark.parametrize(
        'api,spec,module,path',
        STATIC_ROUTES,
        ids=['{}:/{}'.format(route[0], route[3]) for route in STATIC_ROUTES],
    )
    def test_body(self, api, spec, module, path):
        handler, parameters = SelectingHandler.get_response_handler(
            module.responses(), GET, path.split('/')
        )
        if api == 'identity':
            body = handler(content=None, parameters=parameters).body
        else:
            nb_db = object.__new__(NeutronApi)
            body = handler(nb_db, None, parameters).body
        validate(spec, response_schema(spec, '/' + path, 'get'), body)

    @mock.patch(
        'handlers.keystone_responses.auth.validate_token', return_value=True
    )
    @mock.patch(
        'handlers.keystone_responses.auth.create_token', return_value='t'
    )
    def test_token(self, create_token, validate_token):
        handler, parameters = SelectingHandler.get_response_handler(
            keystone_responses.responses(), POST, ['tokens']
        )
        request = {
            'auth': {'passwordCredentials': {'username': 'u', 'password': 'p'}}
        }
        operation = IDENTITY_SPEC['paths']['/tokens']['post']
        request_schema = operation['requestBody']['content'][
            'application/json'
        ]['schema']
        validate(IDENTITY_SPEC, request_schema, request)
        body = handler(content=json.dumps(request), parameters=parameters).body
        validate(
            IDENTITY_SPEC,
            response_schema(IDENTITY_SPEC, '/tokens', 'post'),
            body,
        )


def schema_properties(spec, name):
    schema = spec['components']['schemas'][name]
    properties = set(schema.get('properties', {}))
    for part in schema.get('allOf', []):
        properties |= set(part.get('properties', {}))
    return properties


NESTED_PARENTS = {'loadbalancer_id', 'listener_id', 'pool_id'}


class TestRequestAttributes(object):
    """The closed request schemas list what the mappers accept."""

    @pytest.mark.parametrize(
        'schema,accepted',
        [
            ('SubnetUpdate', SubnetMapper._optional_update_data),
            (
                'SecurityGroupCreate',
                SecurityGroupMapper._mandatory_add_data
                | SecurityGroupMapper._optional_add_data,
            ),
            (
                'SecurityGroupUpdate',
                SecurityGroupMapper._mandatory_update_data
                | SecurityGroupMapper._optional_update_data,
            ),
            (
                'SecurityGroupRuleCreate',
                SecurityGroupRuleMapper._mandatory_add_data
                | SecurityGroupRuleMapper._optional_add_data,
            ),
        ],
    )
    def test_network_api(self, schema, accepted):
        assert schema_properties(NETWORK_SPEC, schema) == set(accepted)

    @pytest.mark.parametrize(
        'name,fields,nested',
        [
            ('LoadBalancer', lbm.LOAD_BALANCER_FIELDS, {'listeners', 'pools'}),
            ('Listener', lbm.LISTENER_FIELDS, {'default_pool'}),
            ('Pool', lbm.POOL_FIELDS, {'members', 'healthmonitor'}),
            ('Member', lbm.MEMBER_FIELDS, set()),
            ('HealthMonitor', lbm.HEALTH_MONITOR_FIELDS, set()),
        ],
    )
    def test_load_balancer_api(self, name, fields, nested):
        create = set(fields) | nested
        update = {key for key, field in fields.items() if field.updatable}
        assert schema_properties(LB_SPEC, name + 'Create') == create
        assert schema_properties(LB_SPEC, name + 'Update') == update
        if name + 'CreateNested' in LB_SPEC['components']['schemas']:
            assert (
                schema_properties(LB_SPEC, name + 'CreateNested')
                == create - NESTED_PARENTS
            )


FULL_REQUESTS = [
    (
        'NetworkCreate',
        NetworkMapper.validate_add_rest_input,
        {
            'name': 'n',
            'description': 'd',
            'mtu': 1400,
            'port_security_enabled': True,
            'ovn_metadata_enabled': False,
            'provider:network_type': 'vlan',
            'provider:physical_network': 'physnet',
            'provider:segmentation_id': 42,
        },
    ),
    (
        'NetworkCreate',
        NetworkMapper.validate_add_rest_input,
        {
            'name': 'ext',
            'admin_state_up': True,
            'router:external': True,
            'segments': [
                {
                    'provider:network_type': 'flat',
                    'provider:physical_network': 'physnet',
                    'provider:segmentation_id': 0,
                }
            ],
        },
    ),
    (
        'NetworkUpdate',
        NetworkMapper.validate_update_rest_input,
        {'name': 'n', 'description': '', 'mtu': 1300},
    ),
    (
        'NetworkUpdate',
        NetworkMapper.validate_update_rest_input,
        {'ovn_service_proxy_enabled': True},
    ),
    (
        'SubnetCreate',
        SubnetMapper.validate_add_rest_input,
        {
            'name': 's',
            'description': 'd',
            'network_id': NET_ID,
            'cidr': '10.0.0.0/24',
            'ip_version': 4,
            'gateway_ip': '10.0.0.1',
            'dns_nameservers': ['8.8.8.8'],
            'enable_dhcp': True,
        },
    ),
    (
        'SubnetUpdate',
        SubnetMapper.validate_update_rest_input,
        {'name': 's', 'description': 'd', 'gateway_ip': '10.0.0.254'},
    ),
    (
        'PortCreate',
        PortMapper.validate_add_rest_input,
        {
            'name': 'p',
            'description': 'd',
            'network_id': NET_ID,
            'mac_address': 'fa:16:3e:00:00:01',
            'admin_state_up': False,
            'device_id': 'vm',
            'device_owner': 'oVirt',
            'fixed_ips': [{'ip_address': '10.0.0.5'}],
            'binding:host_id': 'host1',
            'port_security_enabled': True,
            'security_groups': ['default'],
        },
    ),
    (
        'RouterCreate',
        RouterMapper.validate_add_rest_input,
        {
            'name': 'r',
            'description': 'd',
            'admin_state_up': True,
            'external_gateway_info': {
                'network_id': NET_ID,
                'enable_snat': True,
                'external_fixed_ips': [
                    {'subnet_id': SUBNET_ID, 'ip_address': '172.24.0.10'}
                ],
            },
            'routes': [{'destination': '10.1.0.0/24', 'nexthop': '10.0.0.9'}],
        },
    ),
    (
        'RouterUpdate',
        RouterMapper.validate_update_rest_input,
        {'external_gateway_info': {}},
    ),
    (
        'RouterUpdate',
        RouterMapper.validate_update_rest_input,
        {'external_gateway_info': None},
    ),
    (
        'ExtraRoutes',
        ExtraRoutesMapper.validate_update_rest_input,
        {
            'routes': [
                {'destination': '10.2.0.0/24', 'nexthop': '10.99.0.2'},
                {'destination': '10.2.0.0/24', 'nexthop': '10.99.0.3'},
                {'destination': 'fd00:2::/64', 'nexthop': 'fd00:99::2'},
            ]
        },
    ),
    (
        'ExtraRoutes',
        ExtraRoutesMapper.validate_update_rest_input,
        {'routes': []},
    ),
    (
        'SecurityGroupCreate',
        SecurityGroupMapper.validate_add_rest_input,
        {'name': 'web', 'description': 'd'},
    ),
    (
        'SecurityGroupRuleCreate',
        SecurityGroupRuleMapper.validate_add_rest_input,
        {
            'security_group_id': uid(),
            'direction': 'ingress',
            'ethertype': 'IPv4',
            'protocol': 'tcp',
            'port_range_min': 22,
            'port_range_max': 22,
            'remote_ip_prefix': '10.0.0.0/8',
            'description': 'ssh',
        },
    ),
    (
        'FloatingIpCreate',
        FloatingipMapper.validate_add_rest_input,
        {
            'floating_network_id': NET_ID,
            'floating_ip_address': '172.24.0.20',
            'port_id': PORT_ID,
            'description': 'd',
        },
    ),
    (
        'PortUpdate',
        PortMapper.validate_update_rest_input,
        {
            'fixed_ips': [
                {'ip_address': '10.0.0.5'},
                {'subnet_id': SUBNET_ID},
                {'subnet_id': SUBNET_ID, 'ip_address': '10.0.0.6'},
            ],
        },
    ),
    (
        'FloatingIpCreate',
        FloatingipMapper.validate_add_rest_input,
        {
            'floating_network_id': NET_ID,
            'port_id': PORT_ID,
            'fixed_ip_address': '10.0.0.6',
        },
    ),
    (
        'FloatingIpUpdate',
        FloatingipMapper.validate_update_rest_input,
        {'port_id': PORT_ID, 'fixed_ip_address': '10.0.0.6'},
    ),
    (
        'FloatingIpUpdate',
        FloatingipMapper.validate_update_rest_input,
        {'port_id': None, 'fixed_ip_address': None},
    ),
]


class TestFullRequests(object):
    """Requests the contract allows pass the mappers' validation."""

    @pytest.mark.parametrize(
        'schema,validate_input,body',
        FULL_REQUESTS,
        ids=[
            '{}-{}'.format(request[0], index)
            for index, request in enumerate(FULL_REQUESTS)
        ],
    )
    def test_accepted(self, schema, validate_input, body):
        validate(NETWORK_SPEC, schema, body)
        validate_input(body)


class TestErrors(object):
    def test_network_api(self):
        body = json.loads(
            ERROR_MESSAGE
            % {
                'code': 400,
                'message': 'Bad Request',
                'explain': json.dumps('broken'),
            }
        )
        validate(NETWORK_SPEC, 'Error', body)

    def test_load_balancer_api(self):
        handler = object.__new__(LoadBalancerHandler)
        handler.wfile = io.BytesIO()
        handler.request_version = 'HTTP/1.1'
        handler.requestline = 'GET / HTTP/1.1'
        handler.command = 'GET'
        handler.client_address = ('127.0.0.1', 0)
        handler.log_request = mock.Mock()
        handler.log_error = mock.Mock()
        handler.send_error(404, explain=json.dumps('missing'))
        response = handler.wfile.getvalue().decode()
        body = json.loads(response.split('\r\n\r\n', 1)[1])
        validate(LB_SPEC, 'Error', body)
