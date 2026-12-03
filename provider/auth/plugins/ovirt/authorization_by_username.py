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
from __future__ import absolute_import

import ovirt_provider_config

from auth import Unauthorized

from .api import get_authenticated_user_id
from .api import get_user
from .plugin import OVirtPlugin
from .sso import UnauthorizedClient
from .sso import extract_authz_name
from .sso import get_profiles
from .sso import get_token_info
from .sso import is_active
from ovirt_provider_config import CONFIG_SECTION_OVIRT
from ovirt_provider_config import KEY_OVIRT_ADMIN_USER_NAME
from ovirt_provider_config import DEFAULT_ENGINE_NETWORK_ADMIN_USER_NAME


class AuthorizationByUserName(OVirtPlugin):
    def validate_token(self, token):
        return self._is_user_name(token, _admin_user_name())

    @staticmethod
    def _is_user_name(token, admin_user_name):
        try:
            token_info = get_token_info(
                token=token,
                engine_url=AuthorizationByUserName._engine_url(),
                ca_file=AuthorizationByUserName._engine_ca_file(),
                client_id=AuthorizationByUserName._sso_client_id(),
                client_secret=AuthorizationByUserName._sso_client_secret(),
                timeout=AuthorizationByUserName._timeout(),
            )
        except UnauthorizedClient:
            return AuthorizationByUserName._is_user_name_by_api(
                token, admin_user_name
            )

        if not is_active(token_info):
            raise Unauthorized('Token is not active.')

        return admin_user_name == token_info['user_id']

    @staticmethod
    def _is_user_name_by_api(token, admin_user_name):
        """
        For a token of another SSO client: the engine REST API names the
        user as <login>@<authz>, the setting as <login>@<authn profile>.
        """
        cls = AuthorizationByUserName
        user_id = get_authenticated_user_id(
            engine_url=cls._engine_url(),
            token=token,
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
        )
        user = get_user(
            user_id,
            engine_url=cls._engine_url(),
            token=token,
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
        )
        login, _, authn_name = admin_user_name.rpartition('@')
        profiles = get_profiles(
            token=token,
            engine_url=cls._engine_url(),
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
            client_id=cls._sso_client_id(),
            client_secret=cls._sso_client_secret(),
        )
        try:
            authz_name = extract_authz_name(profiles, authn_name)
        except KeyError:
            return False
        return user.get('user_name') == '{}@{}'.format(login, authz_name)


def _admin_user_name():
    return ovirt_provider_config.get(
        CONFIG_SECTION_OVIRT,
        KEY_OVIRT_ADMIN_USER_NAME,
        DEFAULT_ENGINE_NETWORK_ADMIN_USER_NAME,
    )
