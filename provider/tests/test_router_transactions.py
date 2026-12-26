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
Router interfaces and gateways are written in the transaction of their
request: every write goes into it, a failure commits nothing, and SNAT and
the load balancers are synced only after the commit. Also the pieces that
make this possible: exclude_ips computed inside the transaction, the gateway
chassis of a new gateway port bound without looking it up, a gateway
address checked against its subnet, and the gateway removed by an update
with an empty external_gateway_info, as in neutron.
"""

from __future__ import absolute_import

from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
from neutron.mappers.base import RestDataError
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.neutron_api import NeutronApi
import neutron.validation as validate
from ovndb.db_set_command import DbSetCommand
from ovndb.exclude_ips_command import ExcludeIpsCommand
from test_ovn_connection import make_tx_manager

ROUTER_ID = '44444444-4444-4444-4444-444444444444'
NETWORK_ID = '55555555-5555-5555-5555-555555555555'
SUBNET_ID = '66666666-6666-6666-6666-666666666666'
GW_NETWORK_ID = '99999999-9999-9999-9999-999999999999'
GW_SUBNET_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
GW_LSP_ID = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'

WRITES = (
    'add_lsp',
    'add_lrp',
    'add_route',
    'db_set',
    'clear_row_column',
    'remove_lrp',
    'remove_lsp',
    'remove_key_from_column',
    'remove_static_route',
    'remove_router',
    'set_lrp_gateway_chassis',
    'set_scheduled_gateway_chassis',
    'set_ha_chassis_group',
    'delete_ha_chassis_group',
    'update_exclude_ips',
)

SUBNET = SimpleNamespace(
    uuid=SUBNET_ID,
    cidr='10.0.0.0/24',
    options={SubnetMapper.OVN_GATEWAY: '10.0.0.1'},
    external_ids={
        SubnetMapper.OVN_NETWORK_ID: NETWORK_ID,
        SubnetMapper.OVN_IP_VERSION: '4',
    },
)
GW_SUBNET = SimpleNamespace(
    uuid=GW_SUBNET_ID,
    cidr='172.16.0.0/24',
    options={SubnetMapper.OVN_GATEWAY: '172.16.0.1'},
    external_ids={
        SubnetMapper.OVN_NETWORK_ID: GW_NETWORK_ID,
        SubnetMapper.OVN_IP_VERSION: '4',
    },
)


@pytest.fixture
def execute():
    with mock.patch('ovndb.ovn_north.ovn_connection.execute') as execute:
        yield execute


def make_api():
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.ovn_north.create_ovn_update_command.side_effect = (
        lambda table, row: DbSetCommand(api.idl, table, row)
    )
    api.ovn_north.list_lsp.return_value = []
    api.ovn_north.list_lrp.return_value = []
    api.tx_manager = make_tx_manager()
    api.security_group_support = False
    api._validate_router_exists = mock.Mock()
    api._sync_router_snat = mock.Mock()
    api._resync_load_balancers = mock.Mock()
    return api


def assert_written_in_one_transaction(api, execute):
    """Every write went into the only transaction, and it was committed."""
    assert len(api.tx_manager.transactions) == 1
    tx = api.tx_manager.transactions[0]
    tx.commit.assert_called_once_with()
    writes = 0
    for name in WRITES:
        for call in getattr(api.ovn_north, name).call_args_list:
            assert call.kwargs.get('transaction') is tx, (name, call)
            writes += 1
    execute.assert_not_called()
    api.idl.db_set.return_value.execute.assert_not_called()
    return tx, writes


class TestAddRouterInterface(object):
    def _api(self):
        api = make_api()
        api.ovn_north.get_dhcp.return_value = SUBNET
        api._validate_create_routing_lsp_by_subnet = mock.Mock()
        api._get_ra_configs = mock.Mock(return_value={})
        return api

    def test_by_subnet_is_one_transaction(self, execute):
        api = self._api()
        api.add_router_interface({'subnet_id': SUBNET_ID}, ROUTER_ID)
        tx, writes = assert_written_in_one_transaction(api, execute)
        assert writes >= 3
        api.ovn_north.add_lsp.assert_called_once()
        api.ovn_north.add_lrp.assert_called_once()
        api.ovn_north.clear_row_column.assert_not_called()
        api._sync_router_snat.assert_called_once_with(ROUTER_ID)

    def test_by_port_clears_the_dhcp_options_in_the_transaction(self, execute):
        api = self._api()
        port = SimpleNamespace(
            uuid='port-row',
            name='port-1',
            type='',
            addresses=['02:00:00:00:00:05 10.0.0.5'],
            dynamic_addresses=[],
            external_ids={},
        )
        api.ovn_north.get_lsp.return_value = port
        api._get_ip_netmask_for_lrp = mock.Mock(return_value='10.0.0.5/24')
        api._validate_subnet_is_not_on_router = mock.Mock()
        api._get_port_network = mock.Mock(
            return_value=SimpleNamespace(uuid=NETWORK_ID)
        )
        api.add_router_interface({'port_id': 'port-1'}, ROUTER_ID)
        tx, _ = assert_written_in_one_transaction(api, execute)
        api.ovn_north.clear_row_column.assert_called_once_with(
            ovnconst.TABLE_LSP,
            'port-row',
            ovnconst.ROW_LSP_DHCPV4_OPTIONS,
            transaction=tx,
        )

    def test_a_failure_commits_nothing(self, execute):
        api = self._api()
        api.ovn_north.add_lrp.side_effect = RuntimeError('lrp')
        with pytest.raises(RuntimeError):
            api.add_router_interface({'subnet_id': SUBNET_ID}, ROUTER_ID)
        tx = api.tx_manager.transactions[0]
        tx.commit.assert_not_called()
        execute.assert_not_called()
        api.idl.db_set.return_value.execute.assert_not_called()
        api._sync_router_snat.assert_not_called()


def router_with_gateway():
    gw_lrp = SimpleNamespace(
        uuid='gw-lrp-row',
        name='lrp-' + GW_LSP_ID,
        networks=['172.16.0.2/24'],
    )
    lr = SimpleNamespace(
        uuid=ROUTER_ID,
        name='r1',
        ports=[gw_lrp],
        static_routes=[],
        external_ids={RouterMapper.OVN_ROUTER_GATEWAY_PORT: GW_LSP_ID},
    )
    return lr, gw_lrp


def setup_gateway(api):
    lr, gw_lrp = router_with_gateway()
    api.ovn_north.get_lr.return_value = lr
    api.ovn_north.get_lrp.return_value = gw_lrp
    api.ovn_north.get_lsp.return_value = SimpleNamespace(
        uuid='gw-lsp-row',
        name=GW_LSP_ID,
        type=ovnconst.LSP_TYPE_ROUTER,
        options={ovnconst.LSP_OPTION_ROUTER_PORT: gw_lrp.name},
        external_ids={},
    )
    api.ovn_north.get_dhcp.return_value = GW_SUBNET
    api.ovn_north.get_ls.return_value = SimpleNamespace(
        uuid=GW_NETWORK_ID, ports=[], other_config={}
    )
    api._validate_interface_not_used_by_floatingips = mock.Mock()
    api._validate_interface_not_used_by_load_balancers = mock.Mock()
    api.get_router = mock.Mock()
    return lr


class TestRemoveRouterInterface(object):
    def test_by_port_is_one_transaction(self, execute):
        api = make_api()
        setup_gateway(api)
        api.delete_router_interface({'port_id': GW_LSP_ID}, ROUTER_ID)
        assert_written_in_one_transaction(api, execute)
        api.ovn_north.remove_lrp.assert_called_once()
        api.ovn_north.update_exclude_ips.assert_called_once()
        api._sync_router_snat.assert_called_once_with(ROUTER_ID)


class TestRemoveGateway(object):
    @pytest.mark.parametrize('gateway_info', [{}, None])
    def test_empty_gateway_info_removes_the_gateway(
        self, execute, gateway_info
    ):
        api = make_api()
        setup_gateway(api)
        api.update_router({'external_gateway_info': gateway_info}, ROUTER_ID)
        tx, _ = assert_written_in_one_transaction(api, execute)
        api.ovn_north.remove_lrp.assert_called_once_with(
            'gw-lrp-row', transaction=tx
        )
        api.ovn_north.update_exclude_ips.assert_called_once_with(
            GW_NETWORK_ID, release=['172.16.0.2'], transaction=tx
        )

    def test_update_without_gateway_info_keeps_the_gateway(self, execute):
        api = make_api()
        setup_gateway(api)
        api.update_router({'name': 'r2'}, ROUTER_ID)
        assert_written_in_one_transaction(api, execute)
        api.ovn_north.remove_lrp.assert_not_called()
        api.ovn_north.update_exclude_ips.assert_not_called()


class TestAddRouter(object):
    def _api(self):
        api = make_api()
        api.ovn_north.add_lr.return_value = SimpleNamespace(uuid=ROUTER_ID)
        api.ovn_north.get_dhcp.return_value = GW_SUBNET
        api.ovn_north.get_ls.return_value = SimpleNamespace(
            uuid=GW_NETWORK_ID, ports=[], other_config={}
        )
        api._validate_external_gateway = mock.Mock()
        return api

    def _add(self, api):
        return api._add_router(
            'r1',
            True,
            network_id=GW_NETWORK_ID,
            gateway_subnet_id=GW_SUBNET_ID,
            gateway_ip='172.16.0.2',
            enable_snat=False,
            description='d',
        )

    def test_router_columns_are_written_on_creation(self, execute):
        api = self._api()
        self._add(api)
        api.ovn_north.add_lr.assert_called_once_with(
            'r1',
            True,
            external_ids={
                RouterMapper.OVN_ROUTER_ENABLE_SNAT: 'false',
                RouterMapper.OVN_DESCRIPTION: 'd',
            },
        )
        tx, _ = assert_written_in_one_transaction(api, execute)
        api.ovn_north.update_exclude_ips.assert_called_once_with(
            GW_NETWORK_ID, reserve=['172.16.0.2'], transaction=tx
        )
        api.ovn_north.remove_router.assert_not_called()

    def test_a_failed_gateway_removes_the_router(self, execute):
        api = self._api()
        api.ovn_north.add_lrp.side_effect = RuntimeError('lrp')
        with pytest.raises(RuntimeError):
            self._add(api)
        api.tx_manager.transactions[0].commit.assert_not_called()
        api.ovn_north.remove_router.assert_called_once_with(ROUTER_ID)
        api._sync_router_snat.assert_not_called()


class TestDeleteRouter(object):
    def test_gateway_and_router_in_one_transaction(self, execute):
        api = make_api()
        setup_gateway(api)
        api._validate_router_has_no_floatingips = mock.Mock()
        api.delete_router(ROUTER_ID)
        tx, _ = assert_written_in_one_transaction(api, execute)
        api.ovn_north.remove_router.assert_called_once_with(
            ROUTER_ID, transaction=tx
        )


class TestHaChassisGroupOfTheRouter(object):
    GROUP = SimpleNamespace(
        name='ovirt-gw-' + ROUTER_ID,
        external_ids={'ovirt_router_id': ROUTER_ID},
    )

    def _api(self):
        api = make_api()
        setup_gateway(api)
        api.ovn_north.get_ha_chassis_group.return_value = self.GROUP
        return api

    def test_deleted_with_the_router(self, execute):
        api = self._api()
        api._validate_router_has_no_floatingips = mock.Mock()
        api.delete_router(ROUTER_ID)
        tx, _ = assert_written_in_one_transaction(api, execute)
        api.ovn_north.delete_ha_chassis_group.assert_called_once_with(
            self.GROUP.name, transaction=tx
        )

    def test_deleted_with_the_gateway(self, execute):
        api = self._api()
        api.update_router({'external_gateway_info': {}}, ROUTER_ID)
        tx, _ = assert_written_in_one_transaction(api, execute)
        api.ovn_north.delete_ha_chassis_group.assert_called_once_with(
            self.GROUP.name, transaction=tx
        )

    def test_moved_gateway_is_replaced(self, execute):
        api = self._api()
        api.ovn_north.get_lsp.return_value.addresses = ['router']
        api._validate_external_gateway = mock.Mock()
        api._validate_gateway_change_keeps_floatingips = mock.Mock()
        api._delete_router_interface_by_port = mock.Mock()
        api._add_external_gateway_to_router = mock.Mock()
        api.update_router(
            {
                'external_gateway_info': {
                    'network_id': GW_NETWORK_ID,
                    'external_fixed_ips': [
                        {'subnet_id': GW_SUBNET_ID, 'ip_address': '172.16.0.3'}
                    ],
                }
            },
            ROUTER_ID,
        )
        tx = api.tx_manager.transactions[0]
        api._delete_router_interface_by_port.assert_called_once_with(
            ROUTER_ID, GW_LSP_ID, tx, replaced=True
        )
        api._add_external_gateway_to_router.assert_called_once()


class TestNewGatewayChassis(object):
    @mock.patch(
        'neutron.api.router_gateways.gateway_chassis',
        return_value=['ch1', 'ch2'],
    )
    def test_bound_without_a_lookup(self, mock_chassis):
        api = make_api()
        tx = mock.Mock()
        api._bind_new_gateway_port('lrp-new', ROUTER_ID, tx)
        api.ovn_north.set_lrp_gateway_chassis.assert_called_once_with(
            'lrp-new', ['ch1', 'ch2'], transaction=tx
        )
        api.ovn_north.get_lrp.assert_not_called()

    @mock.patch('neutron.api.router_gateways.gateway_chassis', return_value=[])
    def test_no_chassis_configured(self, mock_chassis):
        api = make_api()
        api._bind_new_gateway_port('lrp-new', ROUTER_ID, mock.Mock())
        api.ovn_north.set_lrp_gateway_chassis.assert_not_called()


class FakeSwitch(object):
    def __init__(self, other_config):
        self.other_config = other_config
        self.verify = mock.Mock()


def run_exclude_ips(ls, reserve=(), release=()):
    api = mock.Mock()
    api.lookup.return_value = ls
    ExcludeIpsCommand(api, NETWORK_ID, reserve, release).run_idl(None)
    ls.verify.assert_called_with(ovnconst.ROW_LS_OTHER_CONFIG)


class TestExcludeIpsCommand(object):
    def test_release_and_reserve_in_one_transaction(self):
        ls = FakeSwitch(
            {
                'subnet': '172.16.0.0/24',
                ovnconst.LS_OPTION_EXCLUDE_IPS: '172.16.0.9 172.16.0.2',
            }
        )
        run_exclude_ips(ls, release=['172.16.0.2'])
        run_exclude_ips(ls, reserve=['172.16.0.3'])
        assert ls.other_config == {
            'subnet': '172.16.0.0/24',
            ovnconst.LS_OPTION_EXCLUDE_IPS: '172.16.0.9 172.16.0.3',
        }

    def test_releasing_the_last_address_removes_the_key(self):
        ls = FakeSwitch({ovnconst.LS_OPTION_EXCLUDE_IPS: '172.16.0.2'})
        run_exclude_ips(ls, release=['172.16.0.2'])
        assert ls.other_config == {}

    def test_releasing_an_unknown_address_is_harmless(self):
        ls = FakeSwitch({})
        run_exclude_ips(ls, release=['172.16.0.2'])
        assert ls.other_config == {}


class TestGatewayAddressInSubnet(object):
    def test_address_of_the_subnet(self):
        validate.ip_in_subnet('172.16.0.7', GW_SUBNET)

    @pytest.mark.parametrize('ip', ['10.99.0.5', 'not-an-ip', None])
    def test_other_addresses_are_refused(self, ip):
        with pytest.raises(RestDataError):
            validate.ip_in_subnet(ip, GW_SUBNET)
