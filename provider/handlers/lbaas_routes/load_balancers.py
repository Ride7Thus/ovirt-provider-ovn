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

import http.client as http_client

from handlers.base_handler import DELETE
from handlers.base_handler import GET
from handlers.base_handler import POST
from handlers.base_handler import PUT
from handlers.base_handler import Response
from handlers.responses_utils import get_entity
from handlers.selecting_handler import rest
from handlers.lbaas_routes import LBAAS
from handlers.lbaas_routes import QUERY
from handlers.lbaas_routes import _responses

LOADBALANCERS = f'{LBAAS}/loadbalancers'
LOADBALANCER_ID = 'loadbalancer_id'
LOADBALANCER_ENTITY = f'{LOADBALANCERS}/{{{LOADBALANCER_ID}}}'


def _is_true(parameters, name):
    values = parameters[QUERY].get(name) or ['false']
    return values[0].lower() in ('true', '1', 'yes')


@rest(GET, LOADBALANCERS, _responses)
def get_load_balancers(nb_db, content, parameters):
    return Response({'loadbalancers': nb_db.list_load_balancers()})


@rest(POST, LOADBALANCERS, _responses)
def post_load_balancer(nb_db, content, parameters):
    received = get_entity(content, 'loadbalancer')
    return Response({'loadbalancer': nb_db.add_load_balancer(received)})


@rest(GET, LOADBALANCER_ENTITY, _responses)
def show_load_balancer(nb_db, content, parameters):
    return Response(
        {'loadbalancer': nb_db.get_load_balancer(parameters[LOADBALANCER_ID])}
    )


@rest(PUT, LOADBALANCER_ENTITY, _responses)
def put_load_balancer(nb_db, content, parameters):
    received = get_entity(content, 'loadbalancer')
    return Response(
        {
            'loadbalancer': nb_db.update_load_balancer(
                parameters[LOADBALANCER_ID], received
            )
        }
    )


@rest(DELETE, LOADBALANCER_ENTITY, _responses)
def delete_load_balancer(nb_db, content, parameters):
    nb_db.delete_load_balancer(
        parameters[LOADBALANCER_ID], cascade=_is_true(parameters, 'cascade')
    )
    return Response()


@rest(GET, f'{LOADBALANCER_ENTITY}/status', _responses)
def show_load_balancer_status(nb_db, content, parameters):
    return Response(
        nb_db.get_load_balancer_status(parameters[LOADBALANCER_ID])
    )


@rest(GET, f'{LOADBALANCER_ENTITY}/stats', _responses)
def show_load_balancer_stats(nb_db, content, parameters):
    return Response(
        {'stats': nb_db.get_load_balancer_stats(parameters[LOADBALANCER_ID])}
    )


@rest(PUT, f'{LOADBALANCER_ENTITY}/failover', _responses)
def failover_load_balancer(nb_db, content, parameters):
    nb_db.failover_load_balancer(parameters[LOADBALANCER_ID])
    return Response(code=http_client.ACCEPTED)
