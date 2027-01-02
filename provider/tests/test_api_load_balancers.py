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

import json
from collections import namedtuple
from unittest import mock

import pytest

import neutron.dns as dns
import neutron.mappers.load_balancers as lbm
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from neutron.api.floating_ips import FloatingIpTarget
from neutron.mappers.base import RestDataError
from neutron.mappers.floating_ips import FloatingipMapper
from neutron.mappers.ports import PortMapper
from neutron.neutron_api import NeutronApi
from ovndb import lb_commands
from ovndb.lb_commands import LbSyncCommand
from tests.test_lb_render import add_health_monitor
from tests.test_lb_render import make_model

Lsp = namedtuple('Lsp', ['uuid', 'name', 'type', 'addresses', 'external_ids'])
Dhcp = namedtuple('Dhcp', ['uuid', 'cidr', 'external_ids', 'options'])

SUB_A_ID = 'sub-a'
SUB_B_ID = 'sub-b'
NOW = '2026-01-01T00:00:00'


def vip_lsp(model):
    return Lsp(
        uuid='vip-uuid',
        name=model['vip_port_id'],
        type='',
        addresses=['02:00:00:00:00:01 ' + model['vip_address']],
        external_ids={
            PortMapper.OVN_NIC_NAME: 'octavia-lb-' + model['id'],
            lb_commands.lb_render.OVN_LB_ID: model['id'],
            lb_commands.OVN_LB_MODEL: lb_commands.dump_model(model),
        },
    )


def make_api(models=()):
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.tx_manager = mock.MagicMock()
    api.security_group_support = False
    lsps = [vip_lsp(model) for model in models]
    api.ovn_north.list_lsp.return_value = lsps
    subnets = {
        SUB_A_ID: Dhcp(SUB_A_ID, '10.0.1.0/24', {'ovirt_network_id': 'a'}, {}),
        SUB_B_ID: Dhcp(SUB_B_ID, '10.0.2.0/24', {'ovirt_network_id': 'b'}, {}),
    }
    api.ovn_north.get_dhcp.side_effect = lambda dhcp_id=None, **kw: (
        subnets[dhcp_id]
    )
    api.ovn_north.list_dhcp.return_value = list(subnets.values())
    return api


def saved_model(api):
    """The model passed to the last _save() call."""
    return api._save.call_args[0][1]


def model_ab():
    model = make_model()
    model['pools']['p1']['members']['m1']['subnet_id'] = SUB_A_ID
    model['pools']['p1']['members']['m2']['subnet_id'] = SUB_B_ID
    model['vip_subnet_id'] = SUB_A_ID
    return model


@pytest.fixture
def api():
    api = make_api([model_ab()])
    api._save = mock.Mock()
    api._statuses = mock.Mock(return_value={})
    # _save is mocked, so the stored models do not change: reading back
    # what was created is not tested here
    for getter in ('listener', 'pool', 'member', 'health_monitor'):
        setattr(api, 'get_' + getter, mock.Mock())
    return api


class TestListeners(object):
    def test_duplicate_port(self, api):
        with pytest.raises(ConflictError):
            api.add_listener(
                {
                    'loadbalancer_id': 'lb1',
                    'protocol': 'TCP',
                    'protocol_port': 80,
                }
            )

    def test_same_port_other_protocol(self, api):
        api.add_listener(
            {'loadbalancer_id': 'lb1', 'protocol': 'UDP', 'protocol_port': 80}
        )
        assert len(saved_model(api)['listeners']) == 2

    def test_unknown_load_balancer(self, api):
        with pytest.raises(BadRequestError):
            api.add_listener(
                {
                    'loadbalancer_id': 'nope',
                    'protocol': 'TCP',
                    'protocol_port': 1,
                }
            )

    def test_single_call_create(self, api):
        api.add_listener(
            {
                'loadbalancer_id': 'lb1',
                'protocol': 'TCP',
                'protocol_port': 443,
                'default_pool': {
                    'protocol': 'TCP',
                    'lb_algorithm': 'SOURCE_IP_PORT',
                    'members': [
                        {'address': '10.0.1.20', 'protocol_port': 443},
                        {'address': '10.0.2.20', 'protocol_port': 443},
                    ],
                    'healthmonitor': {
                        'type': 'TCP',
                        'delay': 3,
                        'timeout': 2,
                        'max_retries': 1,
                    },
                },
            }
        )
        model = saved_model(api)
        listener = next(
            item
            for item in model['listeners'].values()
            if item['protocol_port'] == 443
        )
        pool = model['pools'][listener['default_pool_id']]
        assert sorted(
            member['subnet_id'] for member in pool['members'].values()
        ) == [SUB_A_ID, SUB_B_ID]
        health_monitor = model['healthmonitors'][pool['healthmonitor_id']]
        assert health_monitor['pool_id'] == pool['id']
        assert health_monitor['max_retries_down'] == 3

    def test_default_pool_of_other_protocol(self, api):
        with pytest.raises(RestDataError):
            api.add_listener(
                {
                    'loadbalancer_id': 'lb1',
                    'protocol': 'UDP',
                    'protocol_port': 53,
                    'default_pool_id': 'p1',
                }
            )

    def test_delete_keeps_pool(self, api):
        api.delete_listener('l80')
        model = saved_model(api)
        assert model['listeners'] == {}
        assert 'p1' in model['pools']


class TestPools(object):
    def test_needs_parent(self, api):
        with pytest.raises(RestDataError):
            api.add_pool({'protocol': 'TCP', 'lb_algorithm': 'SOURCE_IP_PORT'})

    def test_listener_already_has_pool(self, api):
        with pytest.raises(ConflictError):
            api.add_pool(
                {
                    'listener_id': 'l80',
                    'protocol': 'TCP',
                    'lb_algorithm': 'SOURCE_IP_PORT',
                }
            )

    def test_unattached_pool(self, api):
        api.add_pool(
            {
                'loadbalancer_id': 'lb1',
                'protocol': 'UDP',
                'lb_algorithm': 'SOURCE_IP_PORT',
            }
        )
        assert len(saved_model(api)['pools']) == 2

    def test_delete_detaches_listener_and_monitor(self):
        api = make_api([add_health_monitor(model_ab())])
        api._save = mock.Mock()
        api.delete_pool('p1')
        model = saved_model(api)
        assert model['pools'] == {}
        assert model['healthmonitors'] == {}
        assert model['listeners']['l80']['default_pool_id'] is None


class TestMembers(object):
    def test_duplicate(self, api):
        with pytest.raises(ConflictError):
            api.add_member(
                'p1', {'address': '10.0.1.10', 'protocol_port': 8080}
            )

    def test_subnet_inferred(self, api):
        api.add_member('p1', {'address': '10.0.2.30', 'protocol_port': 80})
        members = saved_model(api)['pools']['p1']['members'].values()
        added = next(m for m in members if m['address'] == '10.0.2.30')
        assert added['subnet_id'] == SUB_B_ID

    def test_no_subnet(self, api):
        with pytest.raises(RestDataError):
            api.add_member(
                'p1', {'address': '192.168.0.1', 'protocol_port': 80}
            )

    def test_batch_replace(self, api):
        api.replace_members(
            'p1',
            [
                {'address': '10.0.1.10', 'protocol_port': 8080, 'name': 'x'},
                {'address': '10.0.1.30', 'protocol_port': 8080},
            ],
        )
        members = saved_model(api)['pools']['p1']['members']
        assert 'm1' in members and 'm2' not in members
        assert members['m1']['name'] == 'x'
        assert sorted(m['address'] for m in members.values()) == [
            '10.0.1.10',
            '10.0.1.30',
        ]

    def test_batch_duplicates(self, api):
        member = {'address': '10.0.1.30', 'protocol_port': 8080}
        with pytest.raises(ConflictError):
            api.replace_members('p1', [member, dict(member)])


class TestHealthMonitors(object):
    BODY = {
        'pool_id': 'p1',
        'type': 'TCP',
        'delay': 5,
        'timeout': 3,
        'max_retries': 2,
    }

    def test_add(self, api):
        api.add_health_monitor(dict(self.BODY))
        model = saved_model(api)
        assert model['pools']['p1']['healthmonitor_id'] in (
            model['healthmonitors']
        )

    def test_second_monitor(self):
        api = make_api([add_health_monitor(model_ab())])
        api._save = mock.Mock()
        with pytest.raises(ConflictError):
            api.add_health_monitor(dict(self.BODY))

    def test_type_must_match_pool(self, api):
        with pytest.raises(RestDataError):
            api.add_health_monitor(dict(self.BODY, type='UDP-CONNECT'))

    def test_unsupported_type(self, api):
        with pytest.raises(lbm.LoadBalancerConfigError):
            api.add_health_monitor(dict(self.BODY, type='HTTP'))

    def test_update_timing(self):
        api = make_api([add_health_monitor(model_ab())])
        api._save = mock.Mock()
        with pytest.raises(RestDataError):
            api.update_health_monitor('hm1', {'delay': 1})

    def test_delete(self):
        api = make_api([add_health_monitor(model_ab())])
        api._save = mock.Mock()
        api.delete_health_monitor('hm1')
        model = saved_model(api)
        assert model['healthmonitors'] == {}
        assert model['pools']['p1']['healthmonitor_id'] is None


class TestLoadBalancers(object):
    def test_delete_with_children_needs_cascade(self, api):
        with pytest.raises(BadRequestError):
            api.delete_load_balancer('lb1')

    @mock.patch('neutron.api.load_balancers.ovn_connection')
    def test_cascade_delete(self, ovn_connection, api):
        api._disassociate_port_floatingips = mock.Mock()
        api.delete_load_balancer('lb1', cascade=True)
        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        api.ovn_north.remove_lsp.assert_called_once_with(
            'vip-port', transaction=tx
        )
        sync = tx.add.call_args[0][0]
        assert isinstance(sync, LbSyncCommand)
        assert sync.lb_id == 'lb1'

    @pytest.mark.parametrize(
        'dns_name,owned,synced',
        [('web', True, True), (None, True, False), ('web', False, False)],
    )
    @mock.patch('neutron.api.load_balancers.ovn_connection')
    def test_delete_removes_the_dns_records_of_its_vip_port(
        self, ovn_connection, dns_name, owned, synced
    ):
        model = model_ab()
        model['vip_port_owned'] = owned
        lsp = vip_lsp(model)
        if dns_name:
            lsp.external_ids[dns.LSP_NAME] = dns_name
        api = make_api()
        api.ovn_north.list_lsp.return_value = [lsp]
        api._disassociate_port_floatingips = mock.Mock()
        api._release_vip_port = mock.Mock()
        api.sync_dns = mock.Mock()
        api.delete_load_balancer('lb1', cascade=True)
        if synced:
            api.sync_dns.assert_called_once_with(model['vip_network_id'])
        else:
            api.sync_dns.assert_not_called()

    def test_create_requires_vip(self, api):
        with pytest.raises(RestDataError):
            api.add_load_balancer({'name': 'x'})

    def test_create_rejects_other_provider(self, api):
        with pytest.raises(lbm.LoadBalancerConfigError):
            api.add_load_balancer(
                {'vip_subnet_id': SUB_A_ID, 'provider': 'amphora'}
            )

    def test_create(self):
        api = make_api()
        api._validate_model = mock.Mock()
        api._allocate_ip_address = mock.Mock(return_value='10.0.1.5')
        api.get_load_balancer = mock.Mock(return_value='rest')
        api.ovn_north.get_ls.return_value = mock.Mock(uuid='a')
        api.ovn_north.list_lrp.return_value = []

        assert (
            api.add_load_balancer({'vip_subnet_id': SUB_A_ID, 'name': 'lb'})
            == 'rest'
        )
        kwargs = api.ovn_north.add_floatingip.call_args[1]
        external_ids = kwargs['external_ids']
        model = json.loads(external_ids[lb_commands.OVN_LB_MODEL])
        assert model['vip_address'] == '10.0.1.5'
        assert model['vip_port_owned'] is True
        assert model['vip_network_id'] == 'a'
        assert external_ids[PortMapper.OVN_DEVICE_OWNER] == 'Octavia'
        assert kwargs['addresses'][0].endswith(' 10.0.1.5')
        assert kwargs['addresses'][1] == 'unknown'

    def test_vip_address_outside_subnet(self):
        api = make_api()
        api.ovn_north.get_ls.return_value = mock.Mock(uuid='a')
        with pytest.raises(RestDataError):
            api.add_load_balancer(
                {'vip_subnet_id': SUB_A_ID, 'vip_address': '10.9.9.9'}
            )


class TestOtherResources(object):
    def test_vip_port_can_not_be_deleted(self, api):
        lsp = vip_lsp(model_ab())
        with pytest.raises(ConflictError):
            api._validate_port_not_used_by_load_balancers(lsp)

    def test_subnet_in_use(self, api):
        with pytest.raises(ConflictError):
            api._validate_subnet_not_used_by_load_balancers(SUB_B_ID)

    def test_interface_needed_by_members(self, api):
        lsp = mock.Mock(uuid='rp')
        api.ovn_north.get_dhcp.side_effect = None
        api.ovn_north.get_dhcp.return_value = Dhcp(
            SUB_B_ID, '10.0.2.0/24', {'gateway_router': 'r1'}, {}
        )
        with pytest.raises(ConflictError):
            api._validate_interface_not_used_by_load_balancers('r1', lsp)

    def test_interface_of_single_subnet_lb(self):
        model = model_ab()
        del model['pools']['p1']['members']['m2']
        api = make_api([model])
        api.ovn_north.get_dhcp.side_effect = None
        api.ovn_north.get_dhcp.return_value = Dhcp(
            SUB_A_ID, '10.0.1.0/24', {'gateway_router': 'r1'}, {}
        )
        api._validate_interface_not_used_by_load_balancers('r1', mock.Mock())

    def test_floating_ip_of_vip_is_no_nat(self, api):
        api.ovn_north.get_lsp.return_value = vip_lsp(model_ab())
        target = FloatingIpTarget('vip-port', 'r1', '10.0.1.2')
        api._add_floatingip_nat('172.16.0.5', target, mock.Mock())
        api.ovn_north.add_nat.assert_not_called()

    def test_floating_ip_of_port_is_nat(self, api):
        api.ovn_north.get_lsp.return_value = Lsp(
            'u', 'vm', '', [], {PortMapper.OVN_NIC_NAME: 'vm'}
        )
        target = FloatingIpTarget('vm', 'r1', '10.0.1.9')
        api._add_floatingip_nat('172.16.0.5', target, mock.Mock())
        api.ovn_north.add_nat.assert_called_once()

    def test_sync_load_balancers_of_ports(self, api):
        tx = mock.Mock()
        api._sync_load_balancers_of_ports(['vip-port', None, 'other'], tx)
        assert [call[0][0].lb_id for call in tx.add.call_args_list] == ['lb1']


class TestVipPortUnknownAddress(object):
    """
    The VIP port has the 'unknown' address, so ovn-northd adds no ARP
    responder for it and a client on the VIP's subnet gets the MAC of the
    router instead of the one of the unbound VIP port.
    """

    def user_port(self, addresses=('02:00:00:00:00:09 10.0.1.9',)):
        return Lsp('u', 'user-port', '', list(addresses), {})

    def test_taken_over_port_gets_it(self, api):
        api._vip_port_floatingips = mock.Mock(return_value=[])
        tx = mock.Mock()
        api._take_over_vip_port(self.user_port(), model_ab(), tx)
        api.idl.db_add.assert_called_once_with(
            'Logical_Switch_Port', 'u', 'addresses', 'unknown'
        )
        tx.add.assert_any_call(api.idl.db_add.return_value)

    def test_released_port_loses_it(self, api):
        api._vip_port_floatingips = mock.Mock(return_value=[])
        tx = mock.Mock()
        port = self.user_port(['02:00:00:00:00:09 10.0.1.9', 'unknown'])
        api._release_vip_port(port, tx)
        api.idl.db_remove.assert_any_call(
            'Logical_Switch_Port', 'u', 'addresses', 'unknown'
        )
        api.idl.db_add.assert_not_called()

    def test_startup_sync_adds_it_where_missing(self):
        old = model_ab()
        new = model_ab()
        new['id'] = 'lb2'
        new['vip_port_id'] = 'vip-port-2'
        api = make_api([old])
        with_unknown = vip_lsp(new)._replace(
            uuid='vip-uuid-2',
            addresses=['02:00:00:00:00:02 10.0.1.2', 'unknown'],
        )
        api.ovn_north.list_lsp.return_value.append(with_unknown)

        assert api.sync_load_balancer_vip_ports() == ['vip-port']
        api.idl.db_add.assert_called_once_with(
            'Logical_Switch_Port', 'vip-uuid', 'addresses', 'unknown'
        )
        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        tx.add.assert_called_once_with(api.idl.db_add.return_value)

    def test_startup_sync_without_changes(self):
        model = model_ab()
        api = make_api([model])
        api.ovn_north.list_lsp.return_value = [
            vip_lsp(model)._replace(
                addresses=['02:00:00:00:00:01 10.0.1.2', 'unknown']
            )
        ]
        assert api.sync_load_balancer_vip_ports() == []
        api.tx_manager.transaction.assert_not_called()


class TestHealthCheckPorts(object):
    def test_plan(self):
        model = add_health_monitor(model_ab())
        api = make_api([model])
        stale = Lsp('s', 'stale-port', '', [], {'ovirt_lb_hm_port': 'gone'})
        api.ovn_north.list_lsp.return_value = [vip_lsp(model), stale]
        api.ovn_north.get_ls.return_value = mock.Mock()
        addresses = iter(['10.0.1.3', '10.0.2.3'])
        api._allocate_ip_address = mock.Mock(
            side_effect=lambda *args, **kwargs: next(addresses)
        )
        reserved = {'10.0.1.2'}
        to_create, to_delete = api._health_check_port_plan({}, reserved)
        assert to_create == [
            (SUB_A_ID, 'a', '10.0.1.3'),
            (SUB_B_ID, 'b', '10.0.2.3'),
        ]
        assert to_delete == ['stale-port']
        assert reserved == {'10.0.1.2', '10.0.1.3', '10.0.2.3'}

    def test_plan_for_deleted_load_balancer(self):
        model = add_health_monitor(model_ab())
        api = make_api([model])
        hm_port = Lsp('h', 'hm-a', '', [], {'ovirt_lb_hm_port': SUB_A_ID})
        api.ovn_north.list_lsp.return_value = [vip_lsp(model), hm_port]
        assert api._health_check_port_plan({'lb1': None}, set()) == (
            [],
            ['hm-a'],
        )


class FakeRow(object):
    def __init__(self, external_ids, mutations=None):
        self.__dict__['_mutations'] = mutations or {}
        self.external_ids = external_ids


class TestPendingExternalIds(object):
    def test_removed_keys_are_dropped(self):
        row = FakeRow(
            {'a': '1', FloatingipMapper.OVN_FLOATINGIP_PORT_ID: 'p'},
            {'_removes': {'external_ids': {'ovirt_fip_port_id'}}},
        )
        assert lb_commands._external_ids(row) == {'a': '1'}

    def test_reinserted_keys_stay(self):
        row = FakeRow(
            {'a': '2'},
            {
                '_removes': {'external_ids': {'a'}},
                '_inserts': {'external_ids': {'a': '2'}},
            },
        )
        assert lb_commands._external_ids(row) == {'a': '2'}
