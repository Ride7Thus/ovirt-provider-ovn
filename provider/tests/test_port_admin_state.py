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
admin_state_up of a port is Logical_Switch_Port.enabled: true and false are
written, a request without it leaves the column alone.
"""

from __future__ import absolute_import

from unittest import mock

import pytest

import constants as ovnconst
from neutron.neutron_api import NeutronApi
from ovndb.db_set_command import DbSetCommand
from test_failed_requests import lsp
from test_failed_requests import make_api


def written_columns(idl):
    columns = {}
    for call in idl.db_set.call_args_list:
        table, row, *values = call.args
        assert table == ovnconst.TABLE_LSP
        columns.update(dict(values))
    return columns


def port_values_api():
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.ovn_north.create_ovn_update_command.side_effect = (
        lambda table, row: DbSetCommand(api.idl, table, row)
    )
    return api


class TestPortValues(object):
    @pytest.mark.parametrize('enabled', [True, False])
    def test_admin_state_is_written(self, enabled):
        api = port_values_api()
        tx = mock.Mock()
        api._update_port_values('port-1', is_enabled=enabled, transaction=tx)
        assert written_columns(api.idl)[ovnconst.ROW_LSP_ENABLED] is enabled
        tx.add.assert_called_once_with(api.idl.db_set.return_value)

    def test_missing_admin_state_is_left_alone(self):
        api = port_values_api()
        tx = mock.Mock()
        api._update_port_values('port-1', name='vm', transaction=tx)
        assert ovnconst.ROW_LSP_ENABLED not in written_columns(api.idl)


class TestUpdatePort(object):
    def test_admin_state_up_false_disables_the_port(self):
        port = lsp('a', ['02:00:00:00:00:0a 10.0.0.5'])
        api, _ = make_api([port])
        api.ovn_north.get_lsp.return_value = port
        api.ovn_north.create_ovn_update_command.side_effect = (
            lambda table, row: DbSetCommand(api.idl, table, row)
        )
        api.get_port = mock.Mock()
        api.update_port({'admin_state_up': False}, port.name)
        assert written_columns(api.idl)[ovnconst.ROW_LSP_ENABLED] is False
        [tx] = api.tx_manager.transactions
        tx.commit.assert_called_once_with()
