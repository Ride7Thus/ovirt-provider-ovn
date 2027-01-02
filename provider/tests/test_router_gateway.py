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
import uuid
from collections import namedtuple
from unittest import mock

import pytest

import constants as ovnconst
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from neutron.mappers.base import RestDataError
from neutron.neutron_api import NeutronApi
from neutron.mappers.routers import RemoveRouterInterfaceMapper
from neutron.mappers.routers import Router
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper
from ovntestlib import OvnRouterRow
from ovntestlib import StaticRouteRow

Lr = namedtuple('Lr', ['uuid', 'name', 'ports', 'external_ids'])
Lrp = namedtuple('Lrp', ['uuid', 'name', 'networks'])
Lsp = namedtuple('Lsp', ['uuid', 'name', 'external_ids'])
Ls = namedtuple('Ls', ['uuid', 'ports', 'other_config'])
Subnet = namedtuple('Subnet', ['uuid', 'cidr', 'options', 'external_ids'])

ROUTER_ID = '44444444-4444-4444-4444-444444444444'
NETWORK_ID = '55555555-5555-5555-5555-555555555555'
SUBNET_ID = '66666666-6666-6666-6666-666666666666'


def make_api():
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.tx_manager = mock.MagicMock()
    api.security_group_support = False
    api._validate_interface_not_used_by_floatingips = mock.Mock()
    api._validate_interface_not_used_by_load_balancers = mock.Mock()
    return api


def make_port(lsp_name, ip):
    # The OVSDB row uuid differs from the port id, the LSP name.
    lsp = Lsp(uuid.uuid4(), lsp_name, {})
    lrp = Lrp(uuid.uuid4(), 'lrp-' + lsp_name, [ip + '/24'])
    return lsp, lrp


def setup_interface(api, lsp, lrp, gateway_port=None):
    external_ids = {}
    if gateway_port:
        external_ids[RouterMapper.OVN_ROUTER_GATEWAY_PORT] = gateway_port
    lr = Lr(ROUTER_ID, 'r1', [lrp], external_ids)
    subnet = Subnet(
        SUBNET_ID,
        '10.0.0.0/24',
        {SubnetMapper.OVN_GATEWAY: '10.0.0.1'},
        {SubnetMapper.OVN_NETWORK_ID: NETWORK_ID},
    )
    api.ovn_north.get_lr.return_value = lr
    api.ovn_north.get_dhcp.return_value = subnet
    ip = lrp.networks[0].split('/')[0]
    api.ovn_north.get_ls.return_value = Ls(
        NETWORK_ID, [lsp], {ovnconst.LS_OPTION_EXCLUDE_IPS: ip}
    )
    api.ovn_north.get_lsp.return_value = lsp
    return lr


class TestRemoveRouterInterfaceBySubnet(object):
    def test_answers_the_port_id_as_a_string(self):
        api = make_api()
        lsp, lrp = make_port(
            '77777777-7777-7777-7777-777777777777', '10.0.0.1'
        )
        setup_interface(api, lsp, lrp)
        tx = mock.Mock()

        result = api._delete_router_interface_by_subnet(
            ROUTER_ID, SUBNET_ID, tx
        )
        rest = RemoveRouterInterfaceMapper.row2rest(result)

        assert rest['port_id'] == lsp.name
        assert json.loads(json.dumps(rest))['port_id'] == lsp.name
        api.ovn_north.remove_lsp.assert_called_once_with(
            lsp.name, transaction=tx
        )

    def test_removing_the_gateway_subnet_clears_the_gateway(self):
        api = make_api()
        lsp, lrp = make_port(
            '88888888-8888-8888-8888-888888888888', '10.0.0.5'
        )
        lr = setup_interface(api, lsp, lrp, gateway_port=lsp.name)
        tx = mock.Mock()

        api._delete_router_interface_by_subnet(ROUTER_ID, SUBNET_ID, tx)

        api.ovn_north.remove_key_from_column.assert_any_call(
            ovnconst.TABLE_LR,
            ROUTER_ID,
            ovnconst.ROW_LR_EXTERNAL_IDS,
            RouterMapper.OVN_ROUTER_GATEWAY_PORT,
            transaction=tx,
        )
        api.ovn_north.remove_static_route.assert_any_call(
            lr, ovnconst.DEFAULT_ROUTE4, transaction=tx
        )
        api.ovn_north.update_exclude_ips.assert_called_once_with(
            NETWORK_ID, release=['10.0.0.5'], transaction=tx
        )


GW_NETWORK_ID = '99999999-9999-9999-9999-999999999999'
GW_SUBNET_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
GW_LSP_NAME = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
GW_SUBNET = Subnet(
    GW_SUBNET_ID,
    '172.16.0.0/24',
    {SubnetMapper.OVN_GATEWAY: '172.16.0.1'},
    {SubnetMapper.OVN_NETWORK_ID: GW_NETWORK_ID},
)


def setup_gateway_network(api, subnet=GW_SUBNET, exclude_ips=None):
    other_config = (
        {ovnconst.LS_OPTION_EXCLUDE_IPS: exclude_ips} if exclude_ips else {}
    )
    api.ovn_north.get_ls.return_value = Ls(GW_NETWORK_ID, [], other_config)

    def get_dhcp(ls_id=None, dhcp_id=None, lsp_id=None):
        if ls_id:
            return subnet
        return GW_SUBNET

    api.ovn_north.get_dhcp.side_effect = get_dhcp


def gateway_rest(fixed_ip=None):
    gateway_info = {'network_id': GW_NETWORK_ID}
    if fixed_ip is not None:
        gateway_info['external_fixed_ips'] = [fixed_ip]
    return {'external_gateway_info': gateway_info}


class TestExternalGatewayWithoutAddress(object):
    @pytest.mark.parametrize(
        'fixed_ip',
        [
            None,
            {},
            {'subnet_id': None, 'ip_address': None},
            {'subnet_id': GW_SUBNET_ID, 'ip_address': None},
            {'subnet_id': None, 'ip_address': '172.16.0.7'},
        ],
    )
    def test_mapper_accepts_a_gateway_without_address(self, fixed_ip):
        rest = gateway_rest(fixed_ip)
        RouterMapper.validate_add_rest_input(rest)
        RouterMapper.validate_update_rest_input(rest)
        network, subnet, ip = RouterMapper._get_external_gateway_from_rest(
            rest
        )
        assert network == GW_NETWORK_ID
        assert subnet == (fixed_ip or {}).get('subnet_id')
        assert ip == (fixed_ip or {}).get('ip_address')

    @pytest.mark.parametrize(
        'fixed_ips',
        [[], [{}, {}], 'x', [{'ip_address': 7}]],
    )
    def test_mapper_refuses_malformed_fixed_ips(self, fixed_ips):
        rest = {
            'external_gateway_info': {
                'network_id': GW_NETWORK_ID,
                'external_fixed_ips': fixed_ips,
            }
        }
        with pytest.raises(RestDataError):
            RouterMapper.validate_add_rest_input(rest)

    def test_picks_the_subnet_and_the_first_free_address(self):
        api = make_api()
        setup_gateway_network(api, exclude_ips='172.16.0.2')
        assert api._resolve_external_gateway(GW_NETWORK_ID, None, None) == (
            GW_SUBNET_ID,
            '172.16.0.3',
        )

    def test_keeps_a_given_address(self):
        api = make_api()
        setup_gateway_network(api)
        assert api._resolve_external_gateway(
            GW_NETWORK_ID, None, '172.16.0.9'
        ) == (GW_SUBNET_ID, '172.16.0.9')

    def test_network_without_subnet(self):
        api = make_api()
        setup_gateway_network(api, subnet=None)
        with pytest.raises(BadRequestError):
            api._resolve_external_gateway(GW_NETWORK_ID, None, None)

    def test_no_free_address(self):
        api = make_api()
        setup_gateway_network(api, exclude_ips='172.16.0.2..172.16.0.254')
        with pytest.raises(ConflictError):
            api._resolve_external_gateway(GW_NETWORK_ID, None, None)

    def test_update_keeps_the_current_address(self):
        api = make_api()
        setup_gateway_network(api, exclude_ips='172.16.0.2')
        gw_lsp = mock.Mock(uuid=uuid.uuid4(), addresses=['router'])
        api.ovn_north.get_lsp.return_value = gw_lsp
        api.ovn_north.get_lrp.return_value = Lrp(
            uuid.uuid4(), 'lrp-' + GW_LSP_NAME, ['172.16.0.2/24']
        )
        lr = Lr(
            ROUTER_ID,
            'r1',
            [],
            {RouterMapper.OVN_ROUTER_GATEWAY_PORT: GW_LSP_NAME},
        )
        assert api._resolve_external_gateway(
            GW_NETWORK_ID, None, None, lr=lr
        ) == (GW_SUBNET_ID, '172.16.0.2')

    def test_no_gateway_in_the_request(self):
        api = make_api()
        assert api._resolve_external_gateway(None, None, None) == (
            None,
            None,
        )
        api.ovn_north.get_dhcp.assert_not_called()


USER_ROUTE = StaticRouteRow('192.168.50.0/24', '10.0.0.254')
GW_ROUTE = StaticRouteRow(ovnconst.DEFAULT_ROUTE4, '172.16.0.1')


def make_router_lr(static_routes, gateway=True):
    external_ids = (
        {RouterMapper.OVN_ROUTER_GATEWAY_PORT: GW_LSP_NAME} if gateway else {}
    )
    return OvnRouterRow(
        ROUTER_ID,
        'r1',
        external_ids=external_ids,
        static_routes=list(static_routes),
    )


class TestGatewayDefaultRoute(object):
    def test_routes_do_not_list_the_gateway_route(self):
        lr = make_router_lr([USER_ROUTE, GW_ROUTE])
        rest = RouterMapper.row2rest(
            Router(lr, GW_NETWORK_ID, GW_SUBNET_ID, '172.16.0.2')
        )
        assert rest['routes'] == [
            {'destination': '192.168.50.0/24', 'nexthop': '10.0.0.254'}
        ]

    def test_routes_list_a_default_route_without_gateway(self):
        lr = make_router_lr([GW_ROUTE], gateway=False)
        rest = RouterMapper.row2rest(Router(lr, None, None, None))
        assert rest['routes'] == [
            {'destination': ovnconst.DEFAULT_ROUTE4, 'nexthop': '172.16.0.1'}
        ]

    def _update_routes(self, lr, routes):
        api = make_api()
        api.ovn_north.get_lr.return_value = lr
        api._sync_router_snat = mock.Mock()
        api.get_router = mock.Mock()
        api.update_router({'name': 'r1', 'routes': routes}, ROUTER_ID)
        return api

    def test_put_routes_keeps_the_gateway_route(self):
        lr = make_router_lr([USER_ROUTE, GW_ROUTE])
        api = self._update_routes(
            lr, [{'destination': '192.168.60.0/24', 'nexthop': '10.0.0.253'}]
        )
        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        api.ovn_north.remove_extra_routes.assert_called_once_with(
            ROUTER_ID, [('192.168.50.0/24', '10.0.0.254')], transaction=tx
        )
        api.ovn_north.add_extra_routes.assert_called_once_with(
            ROUTER_ID, [('192.168.60.0/24', '10.0.0.253')], transaction=tx
        )

    def test_put_empty_routes_keeps_the_gateway_route(self):
        lr = make_router_lr([GW_ROUTE])
        api = self._update_routes(lr, [])
        api.ovn_north.remove_static_route.assert_not_called()
        api.ovn_north.remove_extra_routes.assert_called_once_with(
            ROUTER_ID,
            [],
            transaction=(
                api.tx_manager.transaction.return_value.__enter__.return_value
            ),
        )

    def test_put_default_route_on_a_router_with_gateway(self):
        lr = make_router_lr([GW_ROUTE])
        with pytest.raises(BadRequestError):
            self._update_routes(
                lr,
                [
                    {
                        'destination': ovnconst.DEFAULT_ROUTE4,
                        'nexthop': '172.16.0.254',
                    }
                ],
            )

    def test_put_routes_without_gateway_replaces_a_default_route(self):
        lr = make_router_lr([GW_ROUTE], gateway=False)
        api = self._update_routes(lr, [])
        api.ovn_north.remove_extra_routes.assert_called_once_with(
            ROUTER_ID,
            [(ovnconst.DEFAULT_ROUTE4, '172.16.0.1')],
            transaction=(
                api.tx_manager.transaction.return_value.__enter__.return_value
            ),
        )


class TestResendingTheGateway(object):
    def _setup(self):
        api = make_api()
        setup_gateway_network(api, exclude_ips='172.16.0.2')
        api.ovn_north.get_lsp.return_value = mock.Mock(
            uuid=uuid.uuid4(), addresses=['router']
        )
        api.ovn_north.get_lrp.return_value = Lrp(
            uuid.uuid4(), 'lrp-' + GW_LSP_NAME, ['172.16.0.2/24']
        )
        api.ovn_north.get_lr.return_value = make_router_lr([GW_ROUTE])
        api._sync_router_snat = mock.Mock()
        api.get_router = mock.Mock()
        return api

    @pytest.mark.parametrize('ip_address', [None, '172.16.0.2'])
    def test_does_not_reserve_the_address_again(self, ip_address):
        api = self._setup()
        api.update_router(
            {
                'name': 'r1',
                'external_gateway_info': {
                    'network_id': GW_NETWORK_ID,
                    'enable_snat': False,
                    'external_fixed_ips': [
                        {'subnet_id': GW_SUBNET_ID, 'ip_address': ip_address}
                    ],
                },
            },
            ROUTER_ID,
        )
        api.ovn_north.update_exclude_ips.assert_not_called()
        api.ovn_north.add_lrp.assert_not_called()


class TestRouterStatus(object):
    @pytest.mark.parametrize(
        'enabled,admin_state_up,status',
        [
            ([True], True, 'ACTIVE'),
            ([False], False, 'INACTIVE'),
            ([], True, 'ACTIVE'),
        ],
    )
    def test_status_follows_enabled(self, enabled, admin_state_up, status):
        lr = make_router_lr([], gateway=False)
        lr.enabled = enabled
        rest = RouterMapper.row2rest(Router(lr, None, None, None))
        assert rest['admin_state_up'] is admin_state_up
        assert rest['status'] == status
