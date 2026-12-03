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

import requests

from auth import BadGateway
from auth import Forbidden
from auth import Timeout
from auth import Unauthorized

API_PATH = '/api'
HEADERS = {'Accept': 'application/json', 'Content-Type': 'application/json'}


def search_request(rel_path, query, engine_url, token, ca_file, timeout):
    return _http_get(
        url='{}/{}'.format(_get_api_url(engine_url), rel_path),
        token=token,
        ca_file=ca_file,
        timeout=timeout,
        params={'search': query},
    )


def get_authenticated_user_id(engine_url, token, ca_file, timeout):
    """
    The id of the engine user the token belongs to. The engine accepts the
    tokens of all SSO clients here, also those token-info refuses.
    """
    api = _http_get(
        _get_api_url(engine_url), token, ca_file, timeout, unwrap=False
    )
    user = api.get('authenticated_user') if isinstance(api, dict) else None
    if not user or not user.get('id'):
        raise Unauthorized('The engine did not identify the token\'s user')
    return user['id']


def get_user(user_id, engine_url, token, ca_file, timeout):
    return _http_get(
        '{}/users/{}'.format(_get_api_url(engine_url), user_id),
        token,
        ca_file,
        timeout,
        unwrap=False,
    )


def get_user_roles(user_id, engine_url, token, ca_file, timeout):
    return _as_list(
        _http_get(
            '{}/users/{}/roles'.format(_get_api_url(engine_url), user_id),
            token,
            ca_file,
            timeout,
        )
    )


def get_user_permissions(user_id, engine_url, token, ca_file, timeout):
    return _as_list(
        _http_get(
            '{}/users/{}/permissions'.format(
                _get_api_url(engine_url), user_id
            ),
            token,
            ca_file,
            timeout,
        )
    )


def get_user_groups(user_id, engine_url, token, ca_file, timeout):
    return _as_list(
        _http_get(
            '{}/users/{}/groups'.format(_get_api_url(engine_url), user_id),
            token,
            ca_file,
            timeout,
        )
    )


def _as_list(collection):
    # An empty collection comes as {}, a non-empty one is unwrapped to a list
    return collection if isinstance(collection, list) else []


def follow_link(obj, rel, engine_host, token, ca_file, timeout):
    link = next((link for link in obj['link'] if link['rel'] == rel), None)
    assert link is not None
    url = engine_host + link['href']
    return _http_get(url, token, ca_file, timeout)


def _http_get(url, token, ca_file, timeout, params=None, unwrap=True):
    """
    The JSON of a GET. With unwrap, a collection ({"user": [...]}) comes
    as the list.
    """
    try:
        response = requests.get(
            url,
            headers=_get_headers(token),
            verify=ca_file,
            timeout=timeout,
            params=params,
        )
    except requests.exceptions.Timeout as e:
        raise Timeout(e)
    except requests.exceptions.RequestException as e:
        raise BadGateway(e)

    if response.ok:
        data = response.json()

        if unwrap and len(data) == 1:
            return list(data.values())[0]
        else:
            return data
    else:
        _handle_fail(response)


def _get_headers(token):
    headers = {}
    headers.update(HEADERS)
    headers.update({'Authorization': 'Bearer {}'.format(token)})
    return headers


def _handle_fail(response):
    if response.status_code == 401:
        raise Unauthorized('The engine refused the token')
    try:
        content = response.json()
        message = '{}: {}'.format(content['reason'], content['detail'])
    except (ValueError, KeyError, TypeError):
        message = '{} {}'.format(response.status_code, response.reason)
    if response.status_code >= 500:
        raise BadGateway(message)
    raise Forbidden(message)


def _get_api_url(engine_url):
    return engine_url + API_PATH
