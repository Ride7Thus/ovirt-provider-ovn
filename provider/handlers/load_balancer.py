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

from auth import validate_token
from auth import Forbidden
from auth import TOKEN_HTTP_HEADER_FIELD_NAME
from handlers import GET
from handlers.base_handler import BaseHandler
from handlers.lbaas_responses import responses
from handlers.lbaas_routes import QUERY
from handlers.neutron import _write_lock
from handlers.selecting_handler import SelectingHandler
from neutron.mappers.load_balancers import filter_items
from neutron.neutron_api import NeutronApi
from ovirt_provider_config_common import url_filter_exception

LB_ERROR_MESSAGE = """
{
  "faultcode": "@FAULTCODE@",
  "faultstring": %(explain)s,
  "debuginfo": null,
  "error": {
    "message": %(explain)s,
    "code": %(code)d,
    "title": "%(message)s"
  }
}
"""


class LoadBalancerHandler(SelectingHandler):
    """
    The Octavia v2 API, on its own port.

    Errors carry Octavia's faultcode/faultstring/debuginfo, which the Octavia
    clients (python-octaviaclient, openstacksdk) show, next to the error
    object of the other APIs of the provider.
    """

    def send_error(self, code, message=None, explain=None):
        self.error_message_format = LB_ERROR_MESSAGE.replace(
            '@FAULTCODE@', 'Server' if code >= 500 else 'Client'
        )
        super(LoadBalancerHandler, self).send_error(code, message, explain)

    def _parse_request_path(self, full_path):
        path_parts, query = BaseHandler._parse_request_path(full_path)
        self._query = query
        return path_parts, query

    def handle_request(self, method, path_parts, content):
        response = super(LoadBalancerHandler, self).handle_request(
            method, path_parts, content
        )
        if method == GET and self._query:
            self._filter_response(response)
        return response

    def _filter_response(self, response):
        body = response.body
        if not isinstance(body, dict) or len(body) != 1:
            return
        name, items = list(body.items())[0]
        if isinstance(items, list):
            body[name] = filter_items(
                items, self._query, url_filter_exception().split(',')
            )
            # filtered here, the generic filter of BaseHandler must not run
            self._query.clear()

    def call_response_handler(self, response_handler, content, parameters):
        if not validate_token(
            self.headers.get(TOKEN_HTTP_HEADER_FIELD_NAME, '')
        ):
            raise Forbidden()
        parameters = dict(parameters)
        parameters[QUERY] = getattr(self, '_query', {})
        nb_db = NeutronApi()
        # The same lock as the networking API: load balancers allocate
        # addresses and change ports, routers and floating IPs.
        if getattr(response_handler, 'serialized', True):
            with _write_lock:
                return response_handler(nb_db, content, parameters)
        return response_handler(nb_db, content, parameters)

    @staticmethod
    def get_responses():
        return responses()
