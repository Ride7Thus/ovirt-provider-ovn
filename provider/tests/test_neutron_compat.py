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
Neutron behaviour the OpenStack CLI relies on: the default security group
under any spelling of its name, the fixed_ips filter of ports, and the
description of networks, subnets, ports and routers.
"""

from __future__ import absolute_import

from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from handlers.query_filter import filter_query_results
from neutron.default_security_group import default_group_alias
from neutron.default_security_group import is_default_group_name
from neutron.mappers.base import Mapper
from neutron.mappers.base import RestDataError
from neutron.mappers.networks import Network
from neutron.mappers.networks import NetworkMapper
from neutron.mappers.ports import PortMapper
from neutron.mappers.routers import Router
from neutron.mappers.routers import RouterMapper
from neutron.mappers.security_groups import SecurityGroupMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.neutron_api import NeutronApi
from ovndb.db_set_command import DbSetCommand
from ovndb.ovn_north import OvnNorth


class TestDefaultGroupName(object):
    @pytest.mark.parametrize(
        'name',
        [
            'default',
            'Default',
            'DEFAULT',
            'dEfAuLt',
            'de_fault',
            'De-Fault',
            'de.fault',
            ' default ',
            'DE_FAULT',
        ],
    )
    def test_spellings(self, name):
        assert is_default_group_name(name)
        assert default_group_alias(name) == 'Default'

    @pytest.mark.parametrize(
        'name', ['defaults', 'my-default', 'web', '', None, 42]
    )
    def test_other_names(self, name):
        assert not is_default_group_name(name)
        assert default_group_alias(name) == name

    @pytest.mark.parametrize(
        'validate',
        [
            SecurityGroupMapper.validate_add_rest_input,
            SecurityGroupMapper.validate_update_rest_input,
        ],
    )
    def test_name_is_reserved(self, validate):
        with pytest.raises(ConflictError, match='reserved'):
            validate({'name': 'DEFAULT'})

    def test_lookup_by_any_spelling(self):
        north = object.__new__(OvnNorth)
        north.idl = mock.MagicMock()
        north.get_security_group('de-fault')
        north.idl.lookup.assert_called_once_with(
            ovnconst.TABLE_PORT_GROUP, 'Default'
        )

    def test_port_security_groups(self):
        assert PortMapper._map_sec_group_names(['default']) == ['Default']


class TestAssureDefaultGroup(object):
    def _api(self, *lookups):
        api = object.__new__(NeutronApi)
        api.idl = mock.MagicMock()
        api.ovn_north = mock.MagicMock()
        api.tx_manager = mock.MagicMock()
        api.security_group_support = True
        api.ovn_north.get_security_group.side_effect = list(lookups)
        return api

    def test_existing_group(self):
        group = SimpleNamespace(uuid='u1')
        api = self._api(group)
        assert api.assure_default_security_group() is group
        api.ovn_north.assure_default_security_group.assert_not_called()

    def test_missing_group_is_created(self):
        group = SimpleNamespace(uuid='u1')
        api = self._api(ElementNotFoundError('x'), group)
        assert api.assure_default_security_group() is group
        api.ovn_north.assure_default_security_group.assert_called_once()

    def test_created_by_a_parallel_request(self):
        group = SimpleNamespace(uuid='u1')
        api = self._api(ElementNotFoundError('x'), group, group)
        api.tx_manager.transaction.return_value.__exit__.side_effect = (
            RuntimeError('constraint violation')
        )
        assert api.assure_default_security_group() is group

    def test_no_security_group_support(self):
        api = self._api()
        api.security_group_support = False
        assert api.assure_default_security_group() is None


def port(name, *fixed_ips):
    return {
        'id': name,
        'fixed_ips': [
            {'ip_address': ip, 'subnet_id': subnet} for ip, subnet in fixed_ips
        ],
    }


PORTS = [
    port('a', ('10.0.0.5', 's1')),
    port('b', ('10.0.0.6', 's1')),
    port('c', ('10.1.0.5', 's2')),
    port('d'),
]


class TestFilters(object):
    @pytest.mark.parametrize(
        'values,expected',
        [
            (['ip_address=10.0.0.5'], ['a']),
            (["['ip_address=10.0.0.5']"], ['a']),
            (['ip_address=10.0.0.5', 'ip_address=10.1.0.5'], ['a', 'c']),
            (['subnet_id=s1'], ['a', 'b']),
            (['subnet_id=s1', 'ip_address=10.0.0.6'], ['b']),
            (['ip_address_substr=0.5'], ['a', 'c']),
            (['ip_address=10.9.9.9'], []),
            (['unknown=1'], []),
        ],
    )
    def test_fixed_ips(self, values, expected):
        filtered = filter_query_results(PORTS, {'fixed_ips': values})
        assert [p['id'] for p in filtered] == expected

    def test_other_filters_are_unchanged(self):
        filtered = filter_query_results(PORTS, {'id': ['b']})
        assert [p['id'] for p in filtered] == ['b']

    @mock.patch('ovirt_provider_config._config', None)
    def test_fields_and_paging_are_no_filters_by_default(self):
        query = {
            'fields': ['id', 'name'],
            'limit': ['1'],
            'page_reverse': ['true'],
            'next': ['x'],
            'previous': ['y'],
        }
        filtered = filter_query_results(PORTS, query)
        assert [p['id'] for p in filtered] == ['a', 'b', 'c', 'd']
        filtered = filter_query_results(PORTS, dict(query, id=['b']))
        assert [p['id'] for p in filtered] == ['b']

    def test_port_of_a_vnic_by_device_id(self):
        ports = [dict(p, device_id=f'nic-{p["id"]}') for p in PORTS]
        filtered = filter_query_results(ports, {'device_id': ['nic-c']})
        assert filtered == [ports[2]]
        assert filtered[0]['fixed_ips'] == [
            {'ip_address': '10.1.0.5', 'subnet_id': 's2'}
        ]

    def test_default_security_group_by_any_spelling(self):
        groups = [
            {'name': 'Default', 'security_group_rules': []},
            {'name': 'web', 'security_group_rules': []},
        ]
        for name in ('default', 'DEFAULT', 'Default'):
            filtered = filter_query_results(groups, {'name': [name]})
            assert [g['name'] for g in filtered] == ['Default'], name

    def test_spelling_matters_for_other_resources(self):
        networks = [{'name': 'Default'}]
        assert filter_query_results(networks, {'name': ['default']}) == []


class TestDescriptionInput(object):
    def test_missing(self):
        assert Mapper.description_from_rest({}) is None

    @pytest.mark.parametrize('description', ['', 'hello', 'x' * 255])
    def test_valid(self, description):
        assert (
            Mapper.description_from_rest({'description': description})
            == description
        )

    @pytest.mark.parametrize('description', ['x' * 256, 5, ['a']])
    def test_invalid(self, description):
        with pytest.raises(RestDataError):
            Mapper.description_from_rest({'description': description})


def lsp(external_ids):
    return SimpleNamespace(
        name='p1',
        uuid='u1',
        type='',
        addresses=[],
        dynamic_addresses=[],
        external_ids=dict(external_ids, ovirt_nic_name='p1'),
        options={},
        up=[],
        enabled=[],
        port_security=[],
        tag=[],
    )


class TestDescriptionOutput(object):
    IDS = {Mapper.OVN_DESCRIPTION: 'hello'}

    def test_network(self):
        ls = SimpleNamespace(
            uuid='n1', name='n', external_ids=dict(self.IDS), ports=[]
        )
        rest = NetworkMapper.row2rest(Network(ls=ls, localnet_lsp=None))
        assert rest['description'] == 'hello'

    def test_network_without_description(self):
        ls = SimpleNamespace(uuid='n1', name='n', external_ids={}, ports=[])
        rest = NetworkMapper.row2rest(Network(ls=ls, localnet_lsp=None))
        assert rest['description'] == ''

    def test_port(self):
        rest = PortMapper.row2rest(
            (lsp(self.IDS), SimpleNamespace(uuid='n1'), None, None)
        )
        assert rest['description'] == 'hello'

    def test_subnet(self):
        subnet = SimpleNamespace(
            uuid='s1',
            cidr='10.0.0.0/24',
            options={},
            external_ids=dict(self.IDS, ovirt_network_id='n1', ip_version='4'),
        )
        assert SubnetMapper.row2rest(subnet)['description'] == 'hello'

    def test_router(self):
        lr = SimpleNamespace(
            uuid='r1',
            name='r',
            enabled=[],
            static_routes=[],
            external_ids=dict(self.IDS),
        )
        rest = RouterMapper.row2rest(Router(lr, None, None, None))
        assert rest['description'] == 'hello'


class TestNetworkSegments(object):
    def _call(self, rest):
        NetworkMapper.validate_add_rest_input(rest)
        func = mock.Mock()
        NetworkMapper.rest2row(None, func, rest, None)
        return func.call_args.kwargs

    def test_flat_segment_as_terraform_sends_it(self):
        kwargs = self._call(
            {
                'name': 'ext',
                'router:external': True,
                'segments': [
                    {
                        'provider:network_type': 'flat',
                        'provider:physical_network': 'physnet',
                        'provider:segmentation_id': 0,
                    }
                ],
            }
        )
        assert (kwargs['localnet'], kwargs['vlan']) == ('physnet', None)
        assert kwargs['external'] is True

    def test_vlan_segment(self):
        kwargs = self._call(
            {
                'name': 'v',
                'segments': [
                    {
                        'provider:network_type': 'vlan',
                        'provider:physical_network': 'physnet',
                        'provider:segmentation_id': 7,
                    }
                ],
            }
        )
        assert (kwargs['localnet'], kwargs['vlan']) == ('physnet', 7)

    @pytest.mark.parametrize(
        'rest',
        [
            {'name': 'n', 'segments': []},
            {'name': 'n', 'segments': [{}, {}]},
            {'name': 'n', 'segments': ['flat']},
            {
                'name': 'n',
                'provider:network_type': 'flat',
                'segments': [{'provider:network_type': 'flat'}],
            },
        ],
        ids=['none', 'two', 'not-an-object', 'with-provider-attributes'],
    )
    def test_invalid_segments(self, rest):
        with pytest.raises(RestDataError):
            NetworkMapper.validate_add_rest_input(rest)

    def test_network_admin_state_up_false_is_refused(self):
        with pytest.raises(RestDataError, match='admin_state_up false'):
            NetworkMapper.validate_add_rest_input(
                {'name': 'n', 'admin_state_up': False}
            )
        NetworkMapper.validate_add_rest_input(
            {'name': 'n', 'admin_state_up': True}
        )

    def test_router_external_must_be_boolean(self):
        with pytest.raises(RestDataError):
            NetworkMapper.validate_add_rest_input(
                {'name': 'n', 'router:external': 'yes'}
            )

    @pytest.mark.parametrize(
        'external_ids,external',
        [({}, False), ({'ovirt_router_external': 'True'}, True)],
    )
    def test_network_response(self, external_ids, external):
        ls = SimpleNamespace(
            uuid='n1', name='n', external_ids=external_ids, ports=[]
        )
        rest = NetworkMapper.row2rest(Network(ls=ls, localnet_lsp=None))
        assert rest['router:external'] is external
        assert rest['admin_state_up'] is True

    def test_new_external_network(self):
        api = object.__new__(NeutronApi)
        api.ovn_north = mock.MagicMock()
        api._create_network('n', mock.Mock(), external=True)
        external_ids = api.ovn_north.add_ls.call_args.kwargs['external_ids']
        assert external_ids[NetworkMapper.OVN_ROUTER_EXTERNAL] == 'True'


class TestDescriptionWrite(object):
    def test_port_values(self):
        api = object.__new__(NeutronApi)
        api.idl = mock.MagicMock()
        api.ovn_north = mock.MagicMock()
        api.ovn_north.create_ovn_update_command.side_effect = (
            lambda table, row: DbSetCommand(api.idl, table, row)
        )
        api._update_port_values('p1', description='', transaction=mock.Mock())
        columns = api.idl.db_set.call_args.args[2:]
        assert (
            ovnconst.ROW_LSP_EXTERNAL_IDS,
            {Mapper.OVN_DESCRIPTION: ''},
        ) in columns

    def test_new_network(self):
        api = object.__new__(NeutronApi)
        api.ovn_north = mock.MagicMock()
        api._create_network('n', mock.Mock(), description='hello')
        external_ids = api.ovn_north.add_ls.call_args.kwargs['external_ids']
        assert external_ids[Mapper.OVN_DESCRIPTION] == 'hello'
