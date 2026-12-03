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
from handlers.lbaas_routes import _responses

POOLS = f'{LBAAS}/pools'
POOL_ID = 'pool_id'
POOL_ENTITY = f'{POOLS}/{{{POOL_ID}}}'
MEMBERS = f'{POOL_ENTITY}/members'
MEMBER_ID = 'member_id'
MEMBER_ENTITY = f'{MEMBERS}/{{{MEMBER_ID}}}'


@rest(GET, POOLS, _responses)
def get_pools(nb_db, content, parameters):
    return Response({'pools': nb_db.list_pools()})


@rest(POST, POOLS, _responses)
def post_pool(nb_db, content, parameters):
    received = get_entity(content, 'pool')
    return Response({'pool': nb_db.add_pool(received)})


@rest(GET, POOL_ENTITY, _responses)
def show_pool(nb_db, content, parameters):
    return Response({'pool': nb_db.get_pool(parameters[POOL_ID])})


@rest(PUT, POOL_ENTITY, _responses)
def put_pool(nb_db, content, parameters):
    received = get_entity(content, 'pool')
    return Response({'pool': nb_db.update_pool(parameters[POOL_ID], received)})


@rest(DELETE, POOL_ENTITY, _responses)
def delete_pool(nb_db, content, parameters):
    nb_db.delete_pool(parameters[POOL_ID])
    return Response()


@rest(GET, MEMBERS, _responses)
def get_members(nb_db, content, parameters):
    return Response({'members': nb_db.list_members(parameters[POOL_ID])})


@rest(POST, MEMBERS, _responses)
def post_member(nb_db, content, parameters):
    received = get_entity(content, 'member')
    return Response(
        {'member': nb_db.add_member(parameters[POOL_ID], received)}
    )


@rest(PUT, MEMBERS, _responses)
def put_members(nb_db, content, parameters):
    received = get_entity(content, 'members')
    nb_db.replace_members(parameters[POOL_ID], received)
    return Response(code=http_client.ACCEPTED)


@rest(GET, MEMBER_ENTITY, _responses)
def show_member(nb_db, content, parameters):
    return Response(
        {
            'member': nb_db.get_member(
                parameters[POOL_ID], parameters[MEMBER_ID]
            )
        }
    )


@rest(PUT, MEMBER_ENTITY, _responses)
def put_member(nb_db, content, parameters):
    received = get_entity(content, 'member')
    return Response(
        {
            'member': nb_db.update_member(
                parameters[POOL_ID], parameters[MEMBER_ID], received
            )
        }
    )


@rest(DELETE, MEMBER_ENTITY, _responses)
def delete_member(nb_db, content, parameters):
    nb_db.delete_member(parameters[POOL_ID], parameters[MEMBER_ID])
    return Response()
