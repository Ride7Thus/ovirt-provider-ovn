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

import io
import json
from unittest import mock

import pytest

import http.client as http_client
from handlers.base_handler import BadRequestError
from handlers.base_handler import DELETE
from handlers.base_handler import GET
from handlers.base_handler import POST
from handlers.base_handler import PUT
from handlers.base_handler import Response
from handlers.keystone_responses import responses as keystone_responses
from handlers.keystone_responses import TOKENS
from handlers.lbaas_responses import responses
from handlers.lbaas_routes import QUERY
from handlers.load_balancer import LoadBalancerHandler
from handlers.selecting_handler import SelectingHandler


def route(method, path):
    return SelectingHandler.get_response_handler(
        responses(), method, path.split('/')
    )


class TestRoutes(object):
    def test_versions(self):
        handler, _ = route(GET, '')
        body = handler(None, None, {}).body
        assert body['versions'][0]['id'] == 'v2.0'
        assert body['versions'][0]['links'][0]['href'].endswith('/v2/')

    def test_member_routes(self):
        _, parameters = route(PUT, 'lbaas/pools/p1/members/m1')
        assert parameters == {'pool_id': 'p1', 'member_id': 'm1'}
        handler, _ = route(PUT, 'lbaas/pools/p1/members')
        nb_db = mock.Mock()
        response = handler(nb_db, '{"members": []}', {'pool_id': 'p1'})
        nb_db.replace_members.assert_called_once_with('p1', [])
        assert response.code == http_client.ACCEPTED

    def test_quota_defaults_before_project(self):
        handler, parameters = route(GET, 'lbaas/quotas/defaults')
        assert parameters == {}
        _, parameters = route(GET, 'lbaas/quotas/p1')
        assert parameters == {'project_id': 'p1'}

    @pytest.mark.parametrize('value,cascade', [(['true'], True), ([], False)])
    def test_cascade_delete(self, value, cascade):
        handler, parameters = route(DELETE, 'lbaas/loadbalancers/lb1')
        query = {'cascade': value} if value else {}
        nb_db = mock.Mock()
        handler(nb_db, None, dict(parameters, **{QUERY: query}))
        nb_db.delete_load_balancer.assert_called_once_with(
            'lb1', cascade=cascade
        )

    def test_create(self):
        handler, _ = route(POST, 'lbaas/loadbalancers')
        nb_db = mock.Mock()
        nb_db.add_load_balancer.return_value = {'id': 'lb1'}
        body = handler(nb_db, json.dumps({'loadbalancer': {'a': 1}}), {}).body
        nb_db.add_load_balancer.assert_called_once_with({'a': 1})
        assert body == {'loadbalancer': {'id': 'lb1'}}

    def test_l7_policies_are_not_supported(self):
        handler, _ = route(POST, 'lbaas/l7policies')
        with pytest.raises(BadRequestError):
            handler(None, '{}', {})

    def test_unknown_provider(self):
        handler, parameters = route(
            GET, 'lbaas/providers/amphora/flavor_capabilities'
        )
        with pytest.raises(BadRequestError):
            handler(None, None, parameters)


class TestFiltering(object):
    def _handler(self, query):
        handler = object.__new__(LoadBalancerHandler)
        handler._query = query
        return handler

    @mock.patch(
        'handlers.load_balancer.url_filter_exception', return_value='limit'
    )
    def test_list_is_filtered(self, url_filter_exception):
        handler = self._handler({'name': ['a'], 'limit': ['5']})
        response = Response({'loadbalancers': [{'name': 'a'}, {'name': 'b'}]})
        handler._filter_response(response)
        assert response.body == {'loadbalancers': [{'name': 'a'}]}
        # BaseHandler must not filter again
        assert handler._query == {}

    @mock.patch('handlers.load_balancer.url_filter_exception', return_value='')
    def test_members_by_all_tags(self, url_filter_exception):
        handler = self._handler({'tags': ['ovirt-autoscaling,asg:g1']})
        members = [
            {'id': '1', 'tags': ['ovirt-autoscaling', 'asg:g1', 'x']},
            {'id': '2', 'tags': ['ovirt-autoscaling', 'asg:g2']},
            {'id': '3', 'tags': ['asg:g1']},
        ]
        response = Response({'members': members})
        handler._filter_response(response)
        assert response.body == {'members': [members[0]]}

    @mock.patch('handlers.load_balancer.url_filter_exception', return_value='')
    def test_single_resource_is_not_filtered(self, url_filter_exception):
        handler = self._handler({'name': ['x']})
        response = Response({'loadbalancer': {'name': 'a'}})
        handler._filter_response(response)
        assert response.body == {'loadbalancer': {'name': 'a'}}

    def test_query_is_parsed(self):
        handler = object.__new__(LoadBalancerHandler)
        parts, query = handler._parse_request_path(
            '/v2/lbaas/loadbalancers/lb1?cascade=true'
        )
        assert parts == ['lbaas', 'loadbalancers', 'lb1']
        assert handler._query == {'cascade': ['true']} == query


TOKEN_REQUEST = json.dumps(
    {'auth': {'passwordCredentials': {'username': 'u', 'password': 'p'}}}
)


@mock.patch(
    'handlers.keystone_responses.auth.validate_token', return_value=True
)
@mock.patch('handlers.keystone_responses.auth.create_token', return_value='t')
class TestCatalog(object):
    def _catalog_types(self):
        handler, parameters = SelectingHandler.get_response_handler(
            keystone_responses(), POST, [TOKENS]
        )
        body = handler(content=TOKEN_REQUEST, parameters=parameters).body
        return [
            service['type'] for service in body['access']['serviceCatalog']
        ]

    @mock.patch('handlers.keystone_responses.octavia_port', return_value=9876)
    def test_load_balancer_endpoint(self, port, create, validate):
        assert 'load-balancer' in self._catalog_types()

    @mock.patch('handlers.keystone_responses.octavia_port', return_value=0)
    def test_disabled(self, port, create, validate):
        assert 'load-balancer' not in self._catalog_types()


class TestErrors(object):
    def _error_body(self, code, explain):
        handler = object.__new__(LoadBalancerHandler)
        handler.wfile = io.BytesIO()
        handler.request_version = 'HTTP/1.1'
        handler.requestline = 'POST /v2/lbaas/pools HTTP/1.1'
        handler.command = 'POST'
        handler.client_address = ('127.0.0.1', 0)
        handler.log_request = mock.Mock()
        handler.log_error = mock.Mock()
        handler.send_error(code, explain=json.dumps(explain))
        response = handler.wfile.getvalue().decode()
        return json.loads(response.split('\r\n\r\n', 1)[1])

    @pytest.mark.parametrize(
        'code,faultcode',
        [(http_client.BAD_REQUEST, 'Client'), (500, 'Server')],
    )
    def test_octavia_and_provider_fields(self, code, faultcode):
        body = self._error_body(code, 'lb_algorithm is not supported')
        assert body['faultcode'] == faultcode
        assert body['faultstring'] == 'lb_algorithm is not supported'
        assert body['debuginfo'] is None
        assert body['error']['message'] == 'lb_algorithm is not supported'
        assert body['error']['code'] == code
