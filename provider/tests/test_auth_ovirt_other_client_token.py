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
"""
Tokens of another SSO client (a WebAdmin session token), which token-info
refuses with unauthorized_client: the plugins identify the user through the
engine REST API instead.
"""
from __future__ import absolute_import

import json
from unittest import mock

import pytest

from auth import Unauthorized
from auth.plugins.ovirt import AuthorizationByGroup
from auth.plugins.ovirt import AuthorizationByRole
from auth.plugins.ovirt import AuthorizationByUserName

ENGINE = 'https://engine.example.com'
TOKEN_INFO_URL = ENGINE + '/ovirt-engine/sso/oauth/token-info'
API_URL = ENGINE + '/ovirt-engine/api'
USER_ID = '58ca6050-0aa0-11f1-b7d5-525400000001'
USER_URL = '{}/users/{}'.format(API_URL, USER_ID)
TOKEN = 'webadmin-session-token'

NETADMIN_ROLE = 'def00005-0000-0000-0000-def000000005'
GROUP_NAME_KEY = (
    'AAA_AUTHZ_GROUP_NAME;java.lang.String;'
    '0eebe54f-b429-44f3-aa80-4704cbb16835'
)
PROFILES = {
    'result': [
        'java.util.ArrayList',
        [
            [
                'java.util.HashMap',
                {'authn_name': 'internal', 'authz_name': 'internal-authz'},
            ]
        ],
    ]
}


def _config(settings):
    def get(section, key, default=None):
        return settings.get(key, default)

    return get


@pytest.fixture
def engine(requests_mock):
    """The engine of a WebAdmin session token."""

    def token_info(request, context):
        if 'public-authz-search' in request.text:
            # profile-list skips the client check
            return json.dumps(PROFILES)
        context.status_code = 400
        return json.dumps(
            {'error': 'unauthorized_client', 'error_description': 'x'}
        )

    requests_mock.post(TOKEN_INFO_URL, text=token_info)
    requests_mock.get(
        API_URL,
        text=json.dumps({'authenticated_user': {'id': USER_ID}}),
    )
    requests_mock.get(
        USER_URL,
        text=json.dumps(
            {'id': USER_ID, 'user_name': 'netadmin@internal-authz'}
        ),
    )
    requests_mock.get(
        USER_URL + '/roles',
        text=json.dumps({'role': [{'id': 'other'}, {'id': NETADMIN_ROLE}]}),
    )
    requests_mock.get(
        USER_URL + '/groups',
        text=json.dumps(
            {
                'group': [
                    {
                        'id': '6E65746164',
                        'name': 'NetAdmin',
                        'namespace': 'dc=example',
                    }
                ]
            }
        ),
    )
    return requests_mock


def _with_config(**settings):
    settings.setdefault('ovirt-host', ENGINE)
    return mock.patch(
        'ovirt_provider_config.get', side_effect=_config(settings)
    )


class TestUserName(object):
    @pytest.mark.parametrize(
        'admin,valid',
        [
            ('netadmin@internal', True),
            ('admin@internal', False),
            # an authn profile the engine does not know
            ('netadmin@other', False),
        ],
    )
    def test_user_name(self, engine, admin, valid):
        with _with_config(**{'ovirt-admin-user-name': admin}):
            assert AuthorizationByUserName().validate_token(TOKEN) is valid


class TestRole(object):
    @pytest.mark.parametrize(
        'role,valid', [(NETADMIN_ROLE, True), ('missing-role', False)]
    )
    def test_role(self, engine, role, valid):
        with _with_config(**{'ovirt-admin-role-id': role}):
            assert AuthorizationByRole().validate_token(TOKEN) is valid

    @pytest.mark.parametrize(
        'scope,valid', [('any', True), ('system', False), (None, False)]
    )
    def test_role_on_data_center(self, engine, scope, valid):
        # The engine lists in roles only the roles assigned on the System
        # object; a role on a data center shows up in the permissions only.
        engine.get(USER_URL + '/roles', text=json.dumps({'role': []}))
        engine.get(
            USER_URL + '/permissions',
            text=json.dumps(
                {
                    'permission': [
                        {
                            'role': {'id': NETADMIN_ROLE},
                            'user': {'id': USER_ID},
                            'data_center': {'id': 'dc-id'},
                        }
                    ]
                }
            ),
        )
        settings = {'ovirt-admin-role-scope': scope} if scope else {}
        with _with_config(**settings):
            assert AuthorizationByRole().validate_token(TOKEN) is valid


class TestGroup(object):
    @pytest.mark.parametrize(
        'name,value,valid',
        [
            (GROUP_NAME_KEY, 'NetAdmin', True),
            (GROUP_NAME_KEY, 'Other', False),
            (
                'AAA_AUTHZ_GROUP_NAMESPACE;java.lang.String;x',
                'dc=example',
                True,
            ),
            # the REST API encodes the directory id
            ('AAA_AUTHZ_GROUP_ID;java.lang.String;x', 'netad', True),
            # no REST attribute for it
            ('AAA_AUTHZ_GROUP_DISPLAY_NAME;java.lang.String;x', 'x', False),
        ],
    )
    def test_group(self, engine, name, value, valid):
        with _with_config(
            **{
                'ovirt-admin-group-attribute-name': name,
                'ovirt-admin-group-attribute-value': value,
            }
        ):
            assert AuthorizationByGroup().validate_token(TOKEN) is valid


@pytest.mark.parametrize(
    'plugin',
    [AuthorizationByUserName, AuthorizationByRole, AuthorizationByGroup],
)
def test_token_the_engine_refuses(engine, plugin):
    engine.get(API_URL, status_code=401, text='')
    with _with_config():
        with pytest.raises(Unauthorized):
            plugin().validate_token(TOKEN)


@pytest.mark.parametrize(
    'plugin',
    [AuthorizationByUserName, AuthorizationByRole, AuthorizationByGroup],
)
def test_other_sso_errors_do_not_fall_back(requests_mock, plugin):
    requests_mock.post(
        TOKEN_INFO_URL,
        status_code=400,
        text=json.dumps({'error': 'invalid_grant', 'error_description': 'x'}),
    )
    with _with_config():
        with pytest.raises(Unauthorized):
            plugin().validate_token(TOKEN)
    assert not any(
        r.url.startswith(API_URL) for r in requests_mock.request_history
    )
