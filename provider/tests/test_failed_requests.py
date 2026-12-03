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
A request that fails after it added commands to its OVN transaction must not
commit them, and ports created before their network had a subnet join the
subnet once it is created.
"""

from __future__ import absolute_import

from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
from neutron.mappers.base import RestDataError
from neutron.mappers.ports import PortMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.neutron_api import NeutronApi
from test_ovn_connection import make_tx_manager

NETWORK_ID = '55555555-5555-5555-5555-555555555555'
SUBNET_ID = '66666666-6666-6666-6666-666666666666'


def lsp(name, addresses, port_type='', dynamic=()):
    return SimpleNamespace(
        uuid='uuid-' + name,
        name=name,
        type=port_type,
        addresses=list(addresses),
        dynamic_addresses=list(dynamic),
        external_ids={PortMapper.OVN_NIC_NAME: name},
        options={},
        port_security=[],
    )


def make_api(ports):
    subnet = SimpleNamespace(
        uuid=SUBNET_ID,
        cidr='10.0.0.0/24',
        options={SubnetMapper.OVN_GATEWAY: '10.0.0.1'},
        external_ids={
            SubnetMapper.OVN_NETWORK_ID: NETWORK_ID,
            SubnetMapper.OVN_IP_VERSION: '4',
        },
    )
    ls = SimpleNamespace(
        uuid=NETWORK_ID,
        ports=list(ports),
        external_ids={},
        other_config={'subnet': '10.0.0.0/24'},
    )
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.ovn_north.get_ls.return_value = ls
    api.ovn_north.list_ls.return_value = [ls]
    api.ovn_north.get_dhcp.return_value = subnet
    api.tx_manager = make_tx_manager()
    api.security_group_support = False
    return api, subnet


class TestFailedRequestsCommitNothing(object):
    def test_add_port_with_a_taken_address(self):
        api, _ = make_api([lsp('a', ['02:00:00:00:00:0a 10.0.0.5'])])
        with pytest.raises(RestDataError, match='already in use'):
            api.add_port(
                {
                    'network_id': NETWORK_ID,
                    'name': 'b',
                    'fixed_ips': [{'ip_address': '10.0.0.5'}],
                }
            )
        api.ovn_north.add_lsp.assert_called_once()
        [tx] = api.tx_manager.transactions
        tx.commit.assert_not_called()

    def test_update_port_with_a_taken_address(self):
        port_a = lsp('a', ['02:00:00:00:00:0a 10.0.0.5'])
        port_b = lsp('b', ['02:00:00:00:00:0b 10.0.0.6'])
        api, _ = make_api([port_a, port_b])
        api.ovn_north.get_lsp.return_value = port_b
        with pytest.raises(RestDataError, match='already in use'):
            api.update_port(
                {'name': 'renamed', 'fixed_ips': [{'ip_address': '10.0.0.5'}]},
                port_b.name,
            )
        [tx] = api.tx_manager.transactions
        assert tx.add.called
        tx.commit.assert_not_called()

    def test_add_port_commits_when_it_succeeds(self):
        api, _ = make_api([lsp('a', ['02:00:00:00:00:0a 10.0.0.5'])])
        api._get_network_port = mock.Mock()
        api._serialize_port = mock.Mock()
        api.add_port(
            {
                'network_id': NETWORK_ID,
                'name': 'b',
                'fixed_ips': [{'ip_address': '10.0.0.6'}],
            }
        )
        [tx] = api.tx_manager.transactions
        tx.commit.assert_called_once_with()


class TestPortsJoinANewSubnet(object):
    def _attach(self, port):
        api, subnet = make_api([port])
        command = api.ovn_north.create_ovn_update_command.return_value
        command.add.return_value = command
        api._attach_port_to_subnet(port, subnet, 4)
        api.ovn_north.create_ovn_update_command.assert_called_once_with(
            ovnconst.TABLE_LSP, port.uuid
        )
        command.execute.assert_called_once_with()
        return dict(call.args for call in command.add.call_args_list)

    def test_port_created_before_the_subnet_gets_a_dynamic_address(self):
        columns = self._attach(lsp('vm', ['02:00:00:00:00:0a']))
        assert columns == {
            ovnconst.ROW_LSP_DHCPV4_OPTIONS: SUBNET_ID,
            ovnconst.ROW_LSP_ADDRESSES: ['02:00:00:00:00:0a dynamic'],
        }

    @pytest.mark.parametrize(
        'addresses',
        [
            ['02:00:00:00:00:0a dynamic'],
            ['02:00:00:00:00:0a 10.0.0.5'],
            ['unknown'],
            [],
        ],
    )
    def test_other_addresses_are_kept(self, addresses):
        columns = self._attach(lsp('vm', addresses))
        assert columns == {ovnconst.ROW_LSP_DHCPV4_OPTIONS: SUBNET_ID}
