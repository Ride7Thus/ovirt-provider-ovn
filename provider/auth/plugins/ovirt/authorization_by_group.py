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

import binascii
import logging

import ovirt_provider_config

from auth import Unauthorized

from .api import get_authenticated_user_id
from .api import get_user_groups
from .plugin import OVirtPlugin
from .sso import UnauthorizedClient
from .sso import extract_groups
from .sso import get_token_info
from .sso import is_active

from ovirt_provider_config import CONFIG_SECTION_OVIRT
from ovirt_provider_config import KEY_OVIRT_ADMIN_GROUP_ATTRIBUTE_NAME
from ovirt_provider_config import KEY_OVIRT_ADMIN_GROUP_ATTRIBUTE_VALUE
from ovirt_provider_config import DEFAULT_ENGINE_ADMIN_GROUP_ATTRIBUTE_NAME
from ovirt_provider_config import DEFAULT_ENGINE_ADMIN_GROUP_ATTRIBUTE_VALUE


class AuthorizationByGroup(OVirtPlugin):
    def validate_token(self, token):
        return self._has_group(
            token,
            _admin_group_attribute_name(),
            _admin_group_attribute_value(),
        )

    @staticmethod
    def _has_group(token, attribute_name, attribute_value):
        try:
            token_info = get_token_info(
                token=token,
                engine_url=AuthorizationByGroup._engine_url(),
                ca_file=AuthorizationByGroup._engine_ca_file(),
                timeout=AuthorizationByGroup._timeout(),
                client_id=AuthorizationByGroup._sso_client_id(),
                client_secret=AuthorizationByGroup._sso_client_secret(),
            )
        except UnauthorizedClient:
            return AuthorizationByGroup._has_group_by_api(
                token, attribute_name, attribute_value
            )

        if not is_active(token_info):
            raise Unauthorized('Token is not active.')

        return any(
            [
                _contains(group, attribute_name, attribute_value)
                for group in extract_groups(token_info)
            ]
        )

    @staticmethod
    def _has_group_by_api(token, attribute_name, attribute_value):
        """
        For a token of another SSO client: the engine REST API lists the
        authz groups of the token's user, with REST attribute names.
        """
        cls = AuthorizationByGroup
        rest_attribute = _rest_group_attribute(attribute_name)
        if rest_attribute is None:
            logging.getLogger(__name__).warning(
                'Group attribute %s can not be checked through the engine '
                'REST API',
                attribute_name,
            )
            return False
        rest_name, encode = rest_attribute
        user_id = get_authenticated_user_id(
            engine_url=cls._engine_url(),
            token=token,
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
        )
        groups = get_user_groups(
            user_id,
            engine_url=cls._engine_url(),
            token=token,
            ca_file=cls._engine_ca_file(),
            timeout=cls._timeout(),
        )
        expected = _encode(attribute_value) if encode else attribute_value
        return any(group.get(rest_name) == expected for group in groups)


# Authz group record keys (the configured attribute name is the ExtMap key,
# "<name>;<type>;<uuid>") and the attribute of a REST group that holds the
# same value; the REST API encodes the directory id.
_REST_GROUP_ATTRIBUTES = {
    'AAA_AUTHZ_GROUP_NAME': ('name', False),
    'AAA_AUTHZ_GROUP_NAMESPACE': ('namespace', False),
    'AAA_AUTHZ_GROUP_ID': ('id', True),
}


def _rest_group_attribute(attribute_name):
    return _REST_GROUP_ATTRIBUTES.get(attribute_name.split(';', 1)[0])


def _encode(string):
    # DirectoryEntryIdUtils.encode() of the engine
    return binascii.b2a_hex(string.encode('utf-8')).decode('ascii').upper()


def _contains(d, key, value):
    return key in d and d[key] == value


def _admin_group_attribute_name():
    return ovirt_provider_config.get(
        CONFIG_SECTION_OVIRT,
        KEY_OVIRT_ADMIN_GROUP_ATTRIBUTE_NAME,
        DEFAULT_ENGINE_ADMIN_GROUP_ATTRIBUTE_NAME,
    )


def _admin_group_attribute_value():
    return ovirt_provider_config.get(
        CONFIG_SECTION_OVIRT,
        KEY_OVIRT_ADMIN_GROUP_ATTRIBUTE_VALUE,
        DEFAULT_ENGINE_ADMIN_GROUP_ATTRIBUTE_VALUE,
    )
