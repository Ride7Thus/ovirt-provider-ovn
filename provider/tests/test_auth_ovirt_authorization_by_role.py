# Copyright 2017-2021 Red Hat, Inc.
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

import pytest
import unittest.mock as mock
from unittest.mock import ANY

from auth.plugins.ovirt import AuthorizationByRole

TOKEN = 'the_secret_token'

PROFILES = [{'authn_name': 'internal', 'authz_name': 'internal-authz'}]

INFO = {
    'user_id': 'netadmin@internal',
    'active': True,
    'ovirt': [
        'java.util.HashMap',
        {'principal_id': '1222a19d-e081-437c-be68-d18d36341222'},
    ],
}


DOMAIN_ENTRY_ID = (
    '31323232613139642D653038312D343337632D626536382D643138643336333431323232'
)

USER = {
    'domain_entry_id': DOMAIN_ENTRY_ID,
    'link': [
        {'href': '/ovirt-engine/api/users/USER_ID/roles', 'rel': 'roles'}
    ],
}

USERS = [USER]

ROLE_0 = {'id': 'def00021-0000-0000-0000-def000000015'}

ROLE_1 = {'id': 'def00005-0000-0000-0000-def000000005'}

ROLES_VALID = [ROLE_0, ROLE_1]

ROLES_INVALID = [ROLE_0]


@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.get_token_info',
    return_value=INFO,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.get_profiles',
    return_value=PROFILES,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.search_request',
    return_value=USERS,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.follow_link',
    return_value=ROLES_VALID,
    autospec=True,
)
def test_validate_token_success(
    mock_follow_link, mock_search, mock_get_profiles, mock_get_token_info
):
    authorizationByRole = AuthorizationByRole()
    assert authorizationByRole.validate_token(TOKEN)
    query = 'usrname=netadmin@internal-authz'
    mock_search.assert_called_once_with(
        rel_path='users',
        query=query,
        ca_file=ANY,
        engine_url=ANY,
        token=TOKEN,
        timeout=ANY,
    )
    mock_follow_link.assert_called_once_with(
        obj=USER,
        rel='roles',
        ca_file=ANY,
        engine_host=ANY,
        token=TOKEN,
        timeout=ANY,
    )


@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.get_token_info',
    return_value=INFO,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.get_profiles',
    return_value=PROFILES,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.search_request',
    return_value=USERS,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.follow_link',
    return_value=ROLES_INVALID,
    autospec=True,
)
def test_validate_token_fail(
    mock_follow_link, mock_search, mock_get_profiles, mock_get_token_info
):
    authorizationByRole = AuthorizationByRole()
    assert not authorizationByRole.validate_token(TOKEN)


PERMISSIONS_VALID = [
    {'role': ROLE_0, 'group': {'id': 'eee00000'}},
    {'role': ROLE_1, 'user': {'id': 'USER_ID'}, 'data_center': {'id': 'dc'}},
]

PERMISSIONS_INVALID = [{'role': ROLE_0, 'group': {'id': 'eee00000'}}]


def _with_role_scope(scope):
    def get(section, key, default=None):
        if key == 'ovirt-admin-role-scope':
            return scope
        return default

    return mock.patch('ovirt_provider_config.get', side_effect=get)


@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.get_token_info',
    return_value=INFO,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.get_profiles',
    return_value=PROFILES,
    autospec=True,
)
@mock.patch(
    'auth.plugins.ovirt.authorization_by_role.search_request',
    return_value=USERS,
    autospec=True,
)
class TestRoleScope(object):
    @pytest.mark.parametrize(
        'permissions,valid',
        [(PERMISSIONS_VALID, True), (PERMISSIONS_INVALID, False)],
    )
    def test_any_scope_reads_permissions(
        self,
        mock_search,
        mock_get_profiles,
        mock_get_token_info,
        permissions,
        valid,
    ):
        with _with_role_scope('any'), mock.patch(
            'auth.plugins.ovirt.authorization_by_role.follow_link',
            return_value=permissions,
            autospec=True,
        ) as mock_follow_link:
            assert AuthorizationByRole().validate_token(TOKEN) is valid
        mock_follow_link.assert_called_once_with(
            obj=USER,
            rel='permissions',
            ca_file=ANY,
            engine_host=ANY,
            token=TOKEN,
            timeout=ANY,
        )

    @pytest.mark.parametrize('scope', ['system', 'everywhere'])
    def test_system_and_unknown_scope_read_roles(
        self, mock_search, mock_get_profiles, mock_get_token_info, scope
    ):
        # a role on a data center only shows up in the permissions
        with _with_role_scope(scope), mock.patch(
            'auth.plugins.ovirt.authorization_by_role.follow_link',
            side_effect=lambda obj, rel, **kwargs: (
                ROLES_INVALID if rel == 'roles' else PERMISSIONS_VALID
            ),
        ) as mock_follow_link:
            assert not AuthorizationByRole().validate_token(TOKEN)
        assert mock_follow_link.call_args.kwargs['rel'] == 'roles'
