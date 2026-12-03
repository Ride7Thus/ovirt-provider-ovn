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

"""Pieces that let the server handle requests in parallel safely."""

from __future__ import absolute_import

import unittest.mock as mock

import pytest

import auth.plugin_facade as plugin_facade
from handlers import neutron
from handlers.neutron import NeutronHandler
from handlers.neutron_responses import responses
from handlers.selecting_handler import SelectingHandler
from handlers.selecting_handler import rest
from neutron.mappers.security_groups import SecurityGroupMapper
from ovndb.revision_command import BumpSecurityGroupRevisionCommand

REV = SecurityGroupMapper.OVN_SECURITY_GROUP_REV_NUMBER


class TestBumpSecurityGroupRevisionCommand(object):
    @staticmethod
    def _run(external_ids, extra=None):
        row = mock.Mock(external_ids=dict(external_ids))
        api = mock.Mock()
        api.lookup.return_value = row
        command = BumpSecurityGroupRevisionCommand(api, 'group-id', extra)
        command.run_idl(txn=None)
        return api, row, command

    def test_bumps_revision_from_the_row_seen_by_the_transaction(self):
        api, row, command = self._run({REV: '5', 'other': 'kept'})

        api.lookup.assert_called_once_with('Port_Group', 'group-id')
        row.verify.assert_called_once_with('external_ids')
        assert row.external_ids == {REV: '6', 'other': 'kept'}
        assert command.result == '6'

    def test_starts_missing_revision_at_one(self):
        _, row, _ = self._run({})
        assert row.external_ids == {REV: '1'}

    def test_writes_extra_external_ids_with_the_bump(self):
        _, row, _ = self._run(
            {REV: '2', 'name': 'old'}, {'name': 'new', REV: '100'}
        )
        # the revision is always computed, never taken from the caller
        assert row.external_ids == {REV: '3', 'name': 'new'}


class TestRouteSerialization(object):
    def test_modifying_routes_are_serialized_by_default(self):
        routes = {}

        @rest('POST', 'things', routes)
        def post(nb_db, content, parameters):
            pass

        @rest('GET', 'things', routes)
        def get(nb_db, content, parameters):
            pass

        @rest('DELETE', 'things/{id}', routes, serialized=False)
        def delete(nb_db, content, parameters):
            pass

        assert post.serialized is True
        assert get.serialized is False
        assert delete.serialized is False

    @pytest.mark.parametrize(
        'method,path,serialized',
        [
            ('POST', ['security-group-rules'], False),
            ('DELETE', ['security-group-rules', 'id'], False),
            ('POST', ['security-groups'], True),
            ('PUT', ['security-groups', 'id'], True),
            ('POST', ['ports'], True),
            ('GET', ['security-group-rules'], False),
        ],
    )
    def test_neutron_routes(self, method, path, serialized):
        handler, _ = SelectingHandler.get_response_handler(
            responses(), method, path
        )
        assert handler.serialized is serialized


@mock.patch('handlers.neutron.NeutronApi', mock.Mock())
@mock.patch('handlers.neutron.validate_token', lambda token: True)
class TestNeutronHandlerWriteLock(object):
    @staticmethod
    def _call(handler_function):
        handler = NeutronHandler.__new__(NeutronHandler)
        handler.headers = {}
        return handler.call_response_handler(handler_function, None, {})

    @staticmethod
    def _lock_owned():
        return neutron._write_lock._is_owned()

    def test_serialized_handler_runs_under_the_write_lock(self):
        def handler_function(nb_db, content, parameters):
            return self._lock_owned()

        handler_function.serialized = True
        assert self._call(handler_function) is True

    def test_unserialized_handler_runs_without_the_write_lock(self):
        def handler_function(nb_db, content, parameters):
            return self._lock_owned()

        handler_function.serialized = False
        assert self._call(handler_function) is False


class TestTokenValidationCache(object):
    @pytest.fixture(autouse=True)
    def plugin(self):
        plugin_facade.clear_validated_tokens()
        plugin = mock.Mock()
        with mock.patch('auth.core.plugin', plugin):
            yield plugin
        plugin_facade.clear_validated_tokens()

    @staticmethod
    def _ttl(seconds):
        return mock.patch(
            'auth.plugin_facade.auth_token_validation_cache_seconds',
            lambda: seconds,
        )

    def test_valid_token_is_checked_once_within_ttl(self, plugin):
        plugin.validate_token.return_value = True
        with self._ttl(60):
            assert plugin_facade.validate_token('token')
            assert plugin_facade.validate_token('token')
        assert plugin.validate_token.call_count == 1

    def test_invalid_token_is_never_cached(self, plugin):
        plugin.validate_token.return_value = False
        with self._ttl(60):
            assert not plugin_facade.validate_token('token')
            assert not plugin_facade.validate_token('token')
        assert plugin.validate_token.call_count == 2

    def test_tokens_are_cached_separately(self, plugin):
        plugin.validate_token.side_effect = lambda token: token == 'good'
        with self._ttl(60):
            assert plugin_facade.validate_token('good')
            assert not plugin_facade.validate_token('bad')

    def test_expired_entry_is_checked_again(self, plugin):
        plugin.validate_token.return_value = True
        with self._ttl(60), mock.patch(
            'auth.plugin_facade.time.monotonic'
        ) as clock:
            clock.return_value = 1000
            plugin_facade.validate_token('token')
            clock.return_value = 1061
            plugin_facade.validate_token('token')
        assert plugin.validate_token.call_count == 2

    def test_cache_can_be_disabled(self, plugin):
        plugin.validate_token.return_value = True
        with self._ttl(0):
            plugin_facade.validate_token('token')
            plugin_facade.validate_token('token')
        assert plugin.validate_token.call_count == 2
