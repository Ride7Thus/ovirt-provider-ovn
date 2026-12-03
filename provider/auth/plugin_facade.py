# Copyright 2017 Red Hat, Inc.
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

import hashlib
import threading
import time

import auth.core
from ovirt_provider_config_common import auth_token_validation_cache_seconds


def create_token(user_at_domain, user_password):
    auth.core.plugin_loaded()
    return auth.core.plugin.create_token(user_at_domain, user_password)


# Successful token validations are remembered for a short time, so that
# parallel clients (e.g. Terraform) do not query the oVirt SSO on every
# request. Failed validations are never cached.
_validated_tokens = {}
_validated_tokens_lock = threading.Lock()


def validate_token(token):
    auth.core.plugin_loaded()
    ttl = auth_token_validation_cache_seconds()
    if ttl <= 0:
        return auth.core.plugin.validate_token(token)

    key = hashlib.sha256(token.encode('utf-8')).hexdigest()
    now = time.monotonic()
    with _validated_tokens_lock:
        if _validated_tokens.get(key, 0) > now:
            return True

    valid = auth.core.plugin.validate_token(token)
    if valid:
        with _validated_tokens_lock:
            _forget_expired(now)
            _validated_tokens[key] = now + ttl
    return valid


def _forget_expired(now):
    for key in [k for k, until in _validated_tokens.items() if until <= now]:
        del _validated_tokens[key]


def clear_validated_tokens():
    with _validated_tokens_lock:
        _validated_tokens.clear()
