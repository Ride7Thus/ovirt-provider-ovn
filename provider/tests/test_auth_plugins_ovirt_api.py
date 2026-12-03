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

import pytest
from requests.exceptions import ConnectionError

from auth import BadGateway
from auth import Forbidden
from auth import Unauthorized
from auth.plugins.ovirt import api

ENGINE_URL = 'http://test.com/ovirt-engine'
API_URL = ENGINE_URL + '/api'
USER_ID = '58ca6050-0aa0-11f1-b7d5-525400000001'
TOKEN = 'the_secret_token'

API_ROOT = {
    'product_info': {'name': 'oVirt Engine'},
    'authenticated_user': {
        'href': '/ovirt-engine/api/users/' + USER_ID,
        'id': USER_ID,
    },
    'effective_user': {'id': USER_ID},
}


def _kwargs():
    return dict(engine_url=ENGINE_URL, token=TOKEN, ca_file=None, timeout=None)


class TestAuthenticatedUser(object):
    def test_user_id(self, requests_mock):
        requests_mock.get(API_URL, text=json.dumps(API_ROOT))
        assert api.get_authenticated_user_id(**_kwargs()) == USER_ID
        assert (
            requests_mock.last_request.headers['Authorization']
            == 'Bearer ' + TOKEN
        )

    def test_no_authenticated_user(self, requests_mock):
        requests_mock.get(
            API_URL, text=json.dumps({'product_info': {}, 'x': 1})
        )
        with pytest.raises(Unauthorized):
            api.get_authenticated_user_id(**_kwargs())

    def test_token_refused(self, requests_mock):
        requests_mock.get(API_URL, status_code=401, text='')
        with pytest.raises(Unauthorized):
            api.get_authenticated_user_id(**_kwargs())

    def test_engine_error(self, requests_mock):
        requests_mock.get(API_URL, status_code=503, text='')
        with pytest.raises(BadGateway):
            api.get_authenticated_user_id(**_kwargs())

    def test_engine_unreachable(self, requests_mock):
        requests_mock.get(API_URL, exc=ConnectionError)
        with pytest.raises(BadGateway):
            api.get_authenticated_user_id(**_kwargs())

    def test_forbidden_with_fault(self, requests_mock):
        requests_mock.get(
            API_URL,
            status_code=403,
            text=json.dumps({'reason': 'Operation Failed', 'detail': 'no'}),
        )
        with pytest.raises(Forbidden) as e:
            api.get_authenticated_user_id(**_kwargs())
        assert str(e.value) == 'Operation Failed: no'


class TestUserCollections(object):
    def test_roles(self, requests_mock):
        requests_mock.get(
            '{}/users/{}/roles'.format(API_URL, USER_ID),
            text=json.dumps({'role': [{'id': 'r1'}, {'id': 'r2'}]}),
        )
        roles = api.get_user_roles(USER_ID, **_kwargs())
        assert [r['id'] for r in roles] == ['r1', 'r2']

    def test_permissions(self, requests_mock):
        requests_mock.get(
            '{}/users/{}/permissions'.format(API_URL, USER_ID),
            text=json.dumps(
                {'permission': [{'id': 'p1', 'role': {'id': 'r1'}}]}
            ),
        )
        permissions = api.get_user_permissions(USER_ID, **_kwargs())
        assert [p['role']['id'] for p in permissions] == ['r1']

    def test_no_groups(self, requests_mock):
        requests_mock.get(
            '{}/users/{}/groups'.format(API_URL, USER_ID), text='{}'
        )
        assert api.get_user_groups(USER_ID, **_kwargs()) == []

    def test_user(self, requests_mock):
        requests_mock.get(
            '{}/users/{}'.format(API_URL, USER_ID),
            text=json.dumps(
                {'id': USER_ID, 'user_name': 'admin@internal-authz'}
            ),
        )
        user = api.get_user(USER_ID, **_kwargs())
        assert user['user_name'] == 'admin@internal-authz'
