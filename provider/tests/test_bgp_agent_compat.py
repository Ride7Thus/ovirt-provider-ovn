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
What ovn-bgp-agent needs from the provider (docs/specs/bgp_agent.md):
nat-addresses on the switch ports of router gateways, for new gateways and
by the startup sync for existing ones, and the detection of router ports
with the legacy name prefix.
"""
from __future__ import absolute_import

import configparser
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import ovirt_provider_config
from neutron import startup_sync
from neutron.mappers.routers import RouterMapper
from neutron.neutron_api import NeutronApi
from ovirt_provider_config_common import gateway_nat_addresses
from ovndb.db_set_command import DbSetCommand

NAT_ADDRESSES = {
    ovnconst.LSP_OPTION_NAT_ADDRESSES: ovnconst.NAT_ADDRESSES_ROUTER
}


@pytest.fixture
def config():
    parser = configparser.ConfigParser()
    parser.add_section('NETWORK')
    with mock.patch.object(ovirt_provider_config, '_config', parser):
        yield parser['NETWORK']


def make_api():
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.ovn_north.create_ovn_update_command.side_effect = (
        lambda table, row: DbSetCommand(api.idl, table, row)
    )
    api.tx_manager = mock.MagicMock()
    api.security_group_support = False
    api._update_port_values = mock.Mock()
    return api


def connected_options(api, is_external_gateway):
    api._connect_port_to_router(
        'lsp-1',
        'lrp-lsp-1',
        'router-1',
        mock.Mock(),
        is_external_gateway=is_external_gateway,
    )
    _, _, *values = api.idl.db_set.call_args.args
    return dict(values)[ovnconst.ROW_LSP_OPTIONS]


class TestNewGateway(object):
    def test_off_by_default(self, config):
        assert gateway_nat_addresses() is False
        assert connected_options(make_api(), True) == {
            ovnconst.LSP_OPTION_ROUTER_PORT: 'lrp-lsp-1'
        }

    def test_gateway_port_gets_nat_addresses(self, config):
        config['ovn-gateway-nat-addresses'] = 'true'
        assert connected_options(make_api(), True) == {
            ovnconst.LSP_OPTION_ROUTER_PORT: 'lrp-lsp-1',
            **NAT_ADDRESSES,
        }

    def test_interface_port_does_not(self, config):
        config['ovn-gateway-nat-addresses'] = 'true'
        assert connected_options(make_api(), False) == {
            ovnconst.LSP_OPTION_ROUTER_PORT: 'lrp-lsp-1'
        }


def lsp(name, options=None, type_=ovnconst.LSP_TYPE_ROUTER):
    return SimpleNamespace(name=name, type=type_, options=options or {})


def lr(uuid, gateway=None, ports=()):
    external_ids = (
        {RouterMapper.OVN_ROUTER_GATEWAY_PORT: gateway} if gateway else {}
    )
    return SimpleNamespace(
        uuid=uuid, external_ids=external_ids, ports=list(ports)
    )


def setup_gateways(api):
    api.ovn_north.list_lsp.return_value = [
        lsp('gw-1', {ovnconst.LSP_OPTION_ROUTER_PORT: 'lrp-gw-1'}),
        lsp('gw-2', dict(NAT_ADDRESSES)),
        lsp('vm-1', type_=''),
    ]
    api.ovn_north.list_lr.return_value = [
        lr('r1', 'gw-1'),
        lr('r2', 'gw-2'),
        lr('r3', 'vm-1'),
        lr('r4'),
        lr('r5', 'missing'),
    ]


class TestStartupSync(object):
    def test_nothing_without_the_option(self, config):
        api = make_api()
        setup_gateways(api)
        assert api.sync_gateway_nat_addresses() == []
        api.ovn_north.list_lr.assert_not_called()
        api.tx_manager.transaction.assert_not_called()

    def test_sets_the_option_where_it_is_missing(self, config):
        config['ovn-gateway-nat-addresses'] = 'true'
        api = make_api()
        setup_gateways(api)

        assert api.sync_gateway_nat_addresses() == ['gw-1']

        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        api.ovn_north.db_set.assert_called_once_with(
            ovnconst.TABLE_LSP,
            'gw-1',
            (ovnconst.ROW_LSP_OPTIONS, NAT_ADDRESSES),
            transaction=tx,
        )

    def test_nothing_to_do(self, config):
        config['ovn-gateway-nat-addresses'] = 'true'
        api = make_api()
        api.ovn_north.list_lsp.return_value = [lsp('gw-2', NAT_ADDRESSES)]
        api.ovn_north.list_lr.return_value = [lr('r2', 'gw-2')]
        assert api.sync_gateway_nat_addresses() == []
        api.tx_manager.transaction.assert_not_called()


class TestLegacyRouterPorts(object):
    def test_lists_ports_without_the_dash(self):
        api = make_api()
        api.ovn_north.list_lr.return_value = [
            lr(
                'r1',
                ports=[
                    SimpleNamespace(name='lrp-aaa'),
                    SimpleNamespace(name='lrpbbb'),
                ],
            ),
            lr('r2', ports=[SimpleNamespace(name='lrpccc')]),
        ]
        assert api.list_legacy_router_ports() == [
            ('r1', 'lrpbbb'),
            ('r2', 'lrpccc'),
        ]


class TestStartupThread(object):
    def test_logs_changes_and_legacy_ports(self):
        api = mock.Mock()
        api.sync_gateway_nat_addresses.return_value = ['gw-1']
        api.list_legacy_router_ports.return_value = [('r1', 'lrpbbb')]
        api.sync_load_balancer_vip_ports.return_value = []
        api.sync_service_proxies.return_value = ([], [])
        api.sync_dns_all.return_value = []
        api.remove_dangling_security_group_rules.return_value = []
        with mock.patch('neutron.startup_sync.logging') as log:
            startup_sync.run(lambda: api, threading.Lock())
        log.info.assert_called_once()
        log.warning.assert_called_once()

    def test_failure_is_logged(self):
        def factory():
            raise RuntimeError('nb down')

        with mock.patch('neutron.startup_sync.logging') as log:
            startup_sync.run(factory, threading.Lock())
        assert log.exception.call_count == 5

    def test_load_balancer_step_runs_after_a_gateway_failure(self):
        api = mock.Mock()
        api.sync_gateway_nat_addresses.side_effect = RuntimeError('x')
        api.sync_load_balancer_vip_ports.return_value = ['vip-1']
        api.sync_service_proxies.return_value = ([], [])
        api.sync_dns_all.return_value = []
        api.remove_dangling_security_group_rules.return_value = []
        with mock.patch('neutron.startup_sync.logging') as log:
            startup_sync.run(lambda: api, threading.Lock())
        log.exception.assert_called_once()
        log.info.assert_called_once()
        assert 'vip-1' in log.info.call_args[0]

    def test_holds_the_lock(self):
        lock = mock.MagicMock()
        api = mock.Mock()
        api.sync_gateway_nat_addresses.return_value = []
        api.list_legacy_router_ports.return_value = []
        api.sync_load_balancer_vip_ports.return_value = []
        api.sync_service_proxies.return_value = ([], [])
        api.sync_dns_all.return_value = []
        api.remove_dangling_security_group_rules.return_value = []
        startup_sync.start(lambda: api, lock).join(5)
        assert lock.__enter__.call_count == 5
        assert lock.__exit__.call_count == 5

    def test_dns_step_logs_the_changed_networks(self):
        api = mock.Mock()
        api.sync_gateway_nat_addresses.return_value = []
        api.list_legacy_router_ports.return_value = []
        api.sync_load_balancer_vip_ports.return_value = []
        api.sync_service_proxies.return_value = ([], [])
        api.sync_dns_all.return_value = ['net-1']
        api.remove_dangling_security_group_rules.return_value = []
        with mock.patch('neutron.startup_sync.logging') as log:
            startup_sync.run(lambda: api, threading.Lock())
        log.info.assert_called_once()
        assert 'net-1' in log.info.call_args[0]

    def test_dangling_rules_step_logs_the_deleted_rules(self):
        api = mock.Mock()
        api.sync_gateway_nat_addresses.return_value = []
        api.list_legacy_router_ports.return_value = []
        api.sync_load_balancer_vip_ports.return_value = []
        api.sync_service_proxies.return_value = ([], [])
        api.sync_dns_all.return_value = []
        api.remove_dangling_security_group_rules.return_value = ['rule-1']
        with mock.patch('neutron.startup_sync.logging') as log:
            startup_sync.run(lambda: api, threading.Lock())
        log.info.assert_called_once()
        assert 'rule-1' in log.info.call_args[0][1]
