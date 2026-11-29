# Copyright 2026 Red Hat, Inc.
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

import constants as ovnconst
from neutron.neutron_api import NeutronApi
from neutron.mappers.routers import RemoveRouterInterfaceMapper
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper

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

        result = api._delete_router_interface_by_subnet(ROUTER_ID, SUBNET_ID)
        rest = RemoveRouterInterfaceMapper.row2rest(result)

        assert rest['port_id'] == lsp.name
        assert json.loads(json.dumps(rest))['port_id'] == lsp.name
        api.ovn_north.remove_lsp.assert_called_once_with(lsp.name)

    def test_removing_the_gateway_subnet_clears_the_gateway(self):
        api = make_api()
        lsp, lrp = make_port(
            '88888888-8888-8888-8888-888888888888', '10.0.0.5'
        )
        lr = setup_interface(api, lsp, lrp, gateway_port=lsp.name)

        api._delete_router_interface_by_subnet(ROUTER_ID, SUBNET_ID)

        api.ovn_north.remove_key_from_column.assert_any_call(
            ovnconst.TABLE_LR,
            ROUTER_ID,
            ovnconst.ROW_LR_EXTERNAL_IDS,
            RouterMapper.OVN_ROUTER_GATEWAY_PORT,
        )
        api.ovn_north.remove_static_route.assert_any_call(
            lr, ovnconst.DEFAULT_ROUTE4
        )
        api.ovn_north.remove_key_from_column.assert_any_call(
            ovnconst.TABLE_LS,
            NETWORK_ID,
            ovnconst.ROW_LS_OTHER_CONFIG,
            ovnconst.LS_OPTION_EXCLUDE_IPS,
        )
