# Copyright 2017-2021 Red Hat, Inc.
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
#
"""
AuthorizationByRole allows the users that have the role ovirt-admin-role-id.

ovirt-admin-role-scope tells where the role has to be assigned: 'system'
(default) reads the user's roles, which the engine lists only for the System
object; 'any' reads the user's permissions, which hold the roles on any
object (e.g. a data center), assigned to the user or to a group of the user.
"""

from __future__ import absolute_import

import binascii
import logging

import ovirt_provider_config

from auth import Unauthorized

from .plugin import OVirtPlugin
from .sso import UnauthorizedClient
from .sso import get_profiles
from .sso import get_token_info
from .sso import is_active
from .sso import get_user_id
from .sso import extract_authz_name
from .sso import get_principal_id
from .api import search_request
from .api import follow_link
from .api import get_authenticated_user_id
from .api import get_user_permissions
from .api import get_user_roles

from ovirt_provider_config import CONFIG_SECTION_OVIRT
from ovirt_provider_config import KEY_OVIRT_ADMIN_ROLE_ID
from ovirt_provider_config import DEFAULT_ENGINE_NETWORK_ADMIN_ROLE_ID
from ovirt_provider_config import KEY_OVIRT_ADMIN_ROLE_SCOPE
from ovirt_provider_config import DEFAULT_OVIRT_ADMIN_ROLE_SCOPE
from ovirt_provider_config import OVIRT_ADMIN_ROLE_SCOPE_ANY
from ovirt_provider_config import OVIRT_ADMIN_ROLE_SCOPE_SYSTEM

STRING_ENCODING = 'ascii'


class AuthorizationByRole(OVirtPlugin):
    def validate_token(self, token):
        return self._has_role(token, _admin_role_id())

    @staticmethod
    def _has_role(token, role_id):
        profiles = get_profiles(
            token=token,
            engine_url=AuthorizationByRole._engine_url(),
            ca_file=AuthorizationByRole._engine_ca_file(),
            timeout=AuthorizationByRole._timeout(),
            client_id=AuthorizationByRole._sso_client_id(),
            client_secret=AuthorizationByRole._sso_client_secret(),
        )

        try:
            token_info = get_token_info(
                token=token,
                engine_url=AuthorizationByRole._engine_url(),
                ca_file=AuthorizationByRole._engine_ca_file(),
                timeout=AuthorizationByRole._timeout(),
                client_id=AuthorizationByRole._sso_client_id(),
                client_secret=AuthorizationByRole._sso_client_secret(),
            )
        except UnauthorizedClient:
            return AuthorizationByRole._has_role_by_api(token, role_id)

        if not is_active(token_info):
            raise Unauthorized('Token is not active.')

        user_name, authn_name = get_user_id(token_info)

        authz_name = extract_authz_name(profiles, authn_name)

        principal_id = _encode(get_principal_id(token_info))
        users = search_request(
            rel_path='users',
            query='usrname={}@{}'.format(user_name, authz_name),
            engine_url=AuthorizationByRole._engine_url(),
            ca_file=AuthorizationByRole._engine_ca_file(),
            timeout=AuthorizationByRole._timeout(),
            token=token,
        )

        for user in users:
            if user['domain_entry_id'] == principal_id:
                any_scope = _any_scope()
                assigned = follow_link(
                    obj=user,
                    rel='permissions' if any_scope else 'roles',
                    engine_host=AuthorizationByRole._engine_host(),
                    ca_file=AuthorizationByRole._engine_ca_file(),
                    timeout=AuthorizationByRole._timeout(),
                    token=token,
                )
                if role_id in _role_ids(assigned, any_scope):
                    return True
        return False

    @staticmethod
    def _has_role_by_api(token, role_id):
        """
        For a token of another SSO client: the engine REST API tells the
        token's user, so its roles (or permissions) are read directly.
        """
        cls = AuthorizationByRole
        user_id = get_authenticated_user_id(
            engine_url=cls._engine_url(),
            token=token,
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
        )
        any_scope = _any_scope()
        assigned = (get_user_permissions if any_scope else get_user_roles)(
            user_id,
            engine_url=cls._engine_url(),
            token=token,
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
        )
        return role_id in _role_ids(assigned, any_scope)


def _role_ids(assigned, any_scope):
    """
    The role ids of the user's roles (the roles assigned on the System
    object), or with any_scope, of the user's permissions (roles assigned on
    any object, to the user or to a group of the user).
    """
    if any_scope:
        return {
            (permission.get('role') or {}).get('id') for permission in assigned
        }
    return {role.get('id') for role in assigned}


def _any_scope():
    scope = ovirt_provider_config.get(
        CONFIG_SECTION_OVIRT,
        KEY_OVIRT_ADMIN_ROLE_SCOPE,
        DEFAULT_OVIRT_ADMIN_ROLE_SCOPE,
    )
    if scope == OVIRT_ADMIN_ROLE_SCOPE_ANY:
        return True
    if scope != OVIRT_ADMIN_ROLE_SCOPE_SYSTEM:
        logging.warning(
            'Unknown %s "%s", using "%s"',
            KEY_OVIRT_ADMIN_ROLE_SCOPE,
            scope,
            OVIRT_ADMIN_ROLE_SCOPE_SYSTEM,
        )
    return False


def _encode(string):
    return (
        binascii.b2a_hex(string.encode(STRING_ENCODING))
        .decode(STRING_ENCODING)
        .upper()
    )


def _admin_role_id():
    return ovirt_provider_config.get(
        CONFIG_SECTION_OVIRT,
        KEY_OVIRT_ADMIN_ROLE_ID,
        DEFAULT_ENGINE_NETWORK_ADMIN_ROLE_ID,
    )
