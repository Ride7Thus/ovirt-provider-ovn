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

from unittest import mock

import constants as ovnconst
import ovn_connection


class Rows(dict):
    def __init__(self, *index_names):
        super(Rows, self).__init__()
        self.indexes = {name: object() for name in index_names}


def make_idl(**tables):
    return mock.Mock(
        tables={name: mock.Mock(rows=rows) for name, rows in tables.items()}
    )


class TestDropUnsafeIndexes(object):
    def test_drops_the_router_name_index_only(self):
        lr_rows = Rows('name', 'external_ids')
        ls_rows = Rows('name')
        idl = make_idl(
            **{ovnconst.TABLE_LR: lr_rows, ovnconst.TABLE_LS: ls_rows}
        )
        ovn_connection.drop_unsafe_indexes(idl)
        assert list(lr_rows.indexes) == ['external_ids']
        assert list(ls_rows.indexes) == ['name']

    def test_rows_without_indexes(self):
        # older python-ovs: table.rows is a plain dict
        ovn_connection.drop_unsafe_indexes(make_idl(**{ovnconst.TABLE_LR: {}}))

    def test_no_router_table(self):
        ovn_connection.drop_unsafe_indexes(make_idl())


class TestCreateConnection(object):
    @mock.patch('ovn_connection.configure_ssl_connection', mock.Mock())
    @mock.patch('ovn_connection.ovn_remote', mock.Mock(return_value='tcp:x'))
    @mock.patch('ovn_connection.OvnNbApiIdlImpl')
    @mock.patch('ovsdbapp.backend.ovs_idl.connection.Connection')
    @mock.patch('ovsdbapp.backend.ovs_idl.connection.OvsdbIdl.from_server')
    def test_drops_indexes_before_the_connection_starts(
        self, from_server, connection, api_class
    ):
        lr_rows = Rows('name')
        from_server.return_value = make_idl(**{ovnconst.TABLE_LR: lr_rows})
        api = api_class.return_value
        api.start_connection.side_effect = lambda conn: (
            # the IDL thread must not see the index
            assert_no_name_index(lr_rows)
        )

        assert ovn_connection._create_new_connection() is api
        api_class.assert_called_once_with(connection.return_value, start=False)
        api.start_connection.assert_called_once_with(connection.return_value)


def assert_no_name_index(rows):
    assert 'name' not in rows.indexes
