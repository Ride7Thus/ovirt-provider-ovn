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
The extraroute-atomic extension: add_extraroutes and remove_extraroutes
edit the router's routes in one transaction, a route being a destination
and a nexthop (several nexthops of one destination are ECMP routes); an
update of routes replaces them pair by pair, so it keeps the other
nexthops of a destination. Also the validation of routes, shared by both.
"""

from __future__ import absolute_import

import json
from unittest import mock

import pytest

import constants as ovnconst
from handlers.base_handler import BadRequestError
from handlers.base_handler import PUT
from handlers.neutron_responses import responses
from handlers.selecting_handler import SelectingHandler
from neutron.api.extensions import ExtensionsApi
from neutron.mappers.base import RestDataError
from neutron.mappers.routers import RouterMapper
from neutron.neutron_api import NeutronApi
from ovndb.ovn_north import OvnNorth
from ovndb.static_routes_command import AddStaticRoutesCommand
from ovndb.static_routes_command import RemoveStaticRoutesCommand
from ovntestlib import OvnRouterRow
from ovntestlib import StaticRouteRow
from test_ovn_connection import make_tx_manager

ROUTER_ID = '44444444-4444-4444-4444-444444444444'
GW_LSP_ID = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
ROUTE_A1 = StaticRouteRow('10.2.0.0/24', '10.99.0.2')
ROUTE_A2 = StaticRouteRow('10.2.0.0/24', '10.99.0.3')
GW_ROUTE = StaticRouteRow(ovnconst.DEFAULT_ROUTE4, '172.16.0.1')


def route(destination, nexthop):
    return {'destination': destination, 'nexthop': nexthop}


def make_lr(static_routes, gateway=False):
    external_ids = {}
    if gateway:
        external_ids[RouterMapper.OVN_ROUTER_GATEWAY_PORT] = GW_LSP_ID
    return OvnRouterRow(
        ROUTER_ID,
        'r1',
        external_ids=external_ids,
        static_routes=list(static_routes),
    )


def make_api(lr):
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.ovn_north.get_lr.return_value = lr
    api.tx_manager = make_tx_manager()
    api.get_router = mock.Mock(return_value={'id': ROUTER_ID})
    api._sync_router_snat = mock.Mock()
    return api


def only_transaction(api):
    assert len(api.tx_manager.transactions) == 1
    tx = api.tx_manager.transactions[0]
    tx.commit.assert_called_once_with()
    return tx


class TestAddExtraRoutes(object):
    def test_routes_are_added_in_one_transaction(self):
        api = make_api(make_lr([ROUTE_A1]))
        answer = api.add_extraroutes(
            {
                'routes': [
                    route('10.2.0.0/24', '10.99.0.2'),
                    route('10.2.0.0/24', '10.99.0.3'),
                    route('FD00:2::/64', 'FD00:99::0002'),
                ]
            },
            ROUTER_ID,
        )
        api.ovn_north.add_extra_routes.assert_called_once_with(
            ROUTER_ID,
            [
                ('10.2.0.0/24', '10.99.0.2'),
                ('10.2.0.0/24', '10.99.0.3'),
                ('fd00:2::/64', 'fd00:99::2'),
            ],
            transaction=only_transaction(api),
        )
        api.ovn_north.remove_extra_routes.assert_not_called()
        api.ovn_north.remove_static_route.assert_not_called()
        assert answer == {'id': ROUTER_ID}

    def test_no_routes_is_no_transaction(self):
        api = make_api(make_lr([ROUTE_A1]))
        assert api.add_extraroutes({'routes': []}, ROUTER_ID) == {
            'id': ROUTER_ID
        }
        assert api.tx_manager.transactions == []

    def test_default_route_is_refused_on_a_router_with_a_gateway(self):
        api = make_api(make_lr([GW_ROUTE], gateway=True))
        with pytest.raises(BadRequestError):
            api.add_extraroutes(
                {'routes': [route('0.0.0.0/0', '172.16.0.254')]}, ROUTER_ID
            )
        assert api.tx_manager.transactions == []

    def test_default_route_is_added_to_a_router_without_gateway(self):
        api = make_api(make_lr([]))
        api.add_extraroutes(
            {'routes': [route('0.0.0.0/0', '10.99.0.1')]}, ROUTER_ID
        )
        api.ovn_north.add_extra_routes.assert_called_once_with(
            ROUTER_ID,
            [('0.0.0.0/0', '10.99.0.1')],
            transaction=only_transaction(api),
        )

    @pytest.mark.parametrize(
        'body',
        [
            {},
            {'routes': None},
            {'routes': 'x'},
            {'routes': [{'destination': '10.2.0.0/24'}]},
            {'routes': [route('10.2.0.0/33', '10.99.0.2')]},
            {'routes': [route('10.2.0.0/24', '10.99.0.300')]},
            {'routes': [route('10.2.0.0/24', 'fd00::2')]},
            {'routes': [route(42, '10.99.0.2')]},
            {'routes': [route('10.2.0.0/24', 'discard')]},
        ],
    )
    def test_invalid_routes_are_refused(self, body):
        api = make_api(make_lr([]))
        with pytest.raises(RestDataError):
            api.add_extraroutes(body, ROUTER_ID)
        assert api.tx_manager.transactions == []


class TestRemoveExtraRoutes(object):
    def test_only_an_exact_match_is_removed(self):
        api = make_api(make_lr([ROUTE_A1, ROUTE_A2]))
        api.remove_extraroutes(
            {
                'routes': [
                    route('10.2.0.0/24', '10.99.0.3'),
                    route('10.2.0.0/24', '10.99.0.9'),
                    route('10.3.0.0/24', '10.99.0.2'),
                ]
            },
            ROUTER_ID,
        )
        api.ovn_north.remove_extra_routes.assert_called_once_with(
            ROUTER_ID,
            [('10.2.0.0/24', '10.99.0.3')],
            transaction=only_transaction(api),
        )
        api.ovn_north.remove_static_route.assert_not_called()

    def test_a_missing_route_is_accepted(self):
        api = make_api(make_lr([ROUTE_A1]))
        answer = api.remove_extraroutes(
            {'routes': [route('10.9.0.0/24', '10.99.0.2')]}, ROUTER_ID
        )
        assert api.tx_manager.transactions == []
        assert answer == {'id': ROUTER_ID}

    def test_the_gateway_route_stays(self):
        api = make_api(make_lr([GW_ROUTE], gateway=True))
        api.remove_extraroutes(
            {'routes': [route(GW_ROUTE.ip_prefix, GW_ROUTE.nexthop)]},
            ROUTER_ID,
        )
        assert api.tx_manager.transactions == []
        api.ovn_north.remove_extra_routes.assert_not_called()

    def test_routes_are_normalized_before_matching(self):
        lr = make_lr([StaticRouteRow('fd00:2::/64', 'fd00:99::2')])
        api = make_api(lr)
        api.remove_extraroutes(
            {'routes': [route('FD00:2::/64', 'fd00:99:0::0002')]}, ROUTER_ID
        )
        api.ovn_north.remove_extra_routes.assert_called_once_with(
            ROUTER_ID,
            [('fd00:2::/64', 'fd00:99::2')],
            transaction=only_transaction(api),
        )


class TestUpdateRoutes(object):
    def test_replacing_one_nexthop_keeps_the_others(self):
        api = make_api(make_lr([ROUTE_A1, ROUTE_A2]))
        api.update_router(
            {
                'routes': [
                    route('10.2.0.0/24', '10.99.0.2'),
                    route('10.2.0.0/24', '10.99.0.4'),
                ]
            },
            ROUTER_ID,
        )
        tx = only_transaction(api)
        api.ovn_north.remove_extra_routes.assert_called_once_with(
            ROUTER_ID, [('10.2.0.0/24', '10.99.0.3')], transaction=tx
        )
        api.ovn_north.add_extra_routes.assert_called_once_with(
            ROUTER_ID, [('10.2.0.0/24', '10.99.0.4')], transaction=tx
        )
        api.ovn_north.remove_static_route.assert_not_called()

    def test_invalid_route_is_refused(self):
        api = make_api(make_lr([]))
        with pytest.raises(RestDataError):
            api.update_router(
                {'routes': [route('10.2.0.0/24', 'nexthop')]}, ROUTER_ID
            )


class NewRouteRow(object):
    """
    A route inserted earlier in the transaction: only the columns set so
    far exist, reading another one raises AttributeError as in python-ovs.
    """

    def __init__(self, ip_prefix, nexthop):
        self.ip_prefix = ip_prefix
        self.nexthop = nexthop


class RouteRow(NewRouteRow):
    def __init__(self, ip_prefix, nexthop, route_table=''):
        super(RouteRow, self).__init__(ip_prefix, nexthop)
        self.route_table = route_table
        self.external_ids = {}


def run_command(command_class, static_routes, routes):
    lr = mock.Mock(static_routes=list(static_routes))
    api = mock.MagicMock()
    api.lookup.return_value = lr
    txn = mock.Mock()
    txn.insert.side_effect = lambda table: mock.Mock(name='route')
    command_class(api, ROUTER_ID, routes).run_idl(txn)
    api.lookup.assert_called_once_with(ovnconst.TABLE_LR, ROUTER_ID)
    lr.verify.assert_called_once_with(ovnconst.ROW_LR_STATIC_ROUTES)
    for call in api.tables.__getitem__.call_args_list:
        assert call.args == (ovnconst.TABLE_ROUTES,)
    return lr, txn


class TestStaticRoutesCommands(object):
    def test_add_inserts_the_missing_routes_once(self):
        lr, txn = run_command(
            AddStaticRoutesCommand,
            [
                RouteRow('10.2.0.0/24', '10.99.0.2'),
                RouteRow('10.3.0.0/24', '10.99.0.3', route_table='other'),
                NewRouteRow(ovnconst.DEFAULT_ROUTE4, '172.16.0.1'),
            ],
            [
                ('10.2.0.0/24', '10.99.0.2'),
                ('10.2.0.0/24', '10.99.0.3'),
                ('10.2.0.0/24', '10.99.0.3'),
                ('10.3.0.0/24', '10.99.0.3'),
            ],
        )
        inserted = [call.args[1] for call in lr.addvalue.call_args_list]
        assert [(r.ip_prefix, r.nexthop, r.policy) for r in inserted] == [
            ('10.2.0.0/24', '10.99.0.3', 'dst-ip'),
            ('10.3.0.0/24', '10.99.0.3', 'dst-ip'),
        ]
        assert txn.insert.call_count == 2
        assert {call.args[0] for call in lr.addvalue.call_args_list} == {
            ovnconst.ROW_LR_STATIC_ROUTES
        }

    def test_remove_matches_destination_and_nexthop(self):
        kept = RouteRow('10.2.0.0/24', '10.99.0.2')
        removed = RouteRow('10.2.0.0/24', '10.99.0.3')
        other_table = RouteRow('10.2.0.0/24', '10.99.0.3', route_table='t')
        lr, _ = run_command(
            RemoveStaticRoutesCommand,
            [kept, removed, other_table],
            [('10.2.0.0/24', '10.99.0.3'), ('10.9.0.0/24', '10.99.0.3')],
        )
        lr.delvalue.assert_called_once_with(
            ovnconst.ROW_LR_STATIC_ROUTES, removed
        )

    def test_ovn_north_adds_no_command_without_routes(self):
        north = OvnNorth(mock.MagicMock())
        tx = mock.Mock()
        north.add_extra_routes(ROUTER_ID, [], transaction=tx)
        north.remove_extra_routes(ROUTER_ID, [], transaction=tx)
        tx.add.assert_not_called()
        north.add_extra_routes(
            ROUTER_ID, [('10.2.0.0/24', '10.99.0.2')], transaction=tx
        )
        assert isinstance(tx.add.call_args.args[0], AddStaticRoutesCommand)


class TestHandlers(object):
    @pytest.mark.parametrize(
        'action,method',
        [
            ('add_extraroutes', 'add_extraroutes'),
            ('remove_extraroutes', 'remove_extraroutes'),
        ],
    )
    def test_the_router_is_answered(self, action, method):
        handler, parameters = SelectingHandler.get_response_handler(
            responses(), PUT, ['routers', ROUTER_ID, action]
        )
        nb_db = mock.Mock()
        getattr(nb_db, method).return_value = {'id': ROUTER_ID}
        body = {'router': {'routes': [route('10.2.0.0/24', '10.99.0.2')]}}
        response = handler(nb_db, json.dumps(body), parameters)
        getattr(nb_db, method).assert_called_once_with(
            body['router'], ROUTER_ID
        )
        assert response.body == {'router': {'id': ROUTER_ID}}

    def test_a_body_without_router_is_refused(self):
        handler, parameters = SelectingHandler.get_response_handler(
            responses(), PUT, ['routers', ROUTER_ID, 'add_extraroutes']
        )
        with pytest.raises(BadRequestError):
            handler(mock.Mock(), json.dumps({'routes': []}), parameters)


def test_the_extension_is_listed():
    assert 'extraroute-atomic' in [
        extension['alias'] for extension in ExtensionsApi.list_extensions()
    ]
    ExtensionsApi.get_extension('extraroute-atomic')
