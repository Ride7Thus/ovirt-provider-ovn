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

from handlers.base_handler import DELETE
from handlers.base_handler import GET
from handlers.base_handler import POST
from handlers.base_handler import PUT
from handlers.base_handler import Response
from handlers.responses_utils import get_entity
from handlers.selecting_handler import rest
from handlers.lbaas_routes import LBAAS
from handlers.lbaas_routes import _responses

LISTENERS = f'{LBAAS}/listeners'
LISTENER_ID = 'listener_id'
LISTENER_ENTITY = f'{LISTENERS}/{{{LISTENER_ID}}}'


@rest(GET, LISTENERS, _responses)
def get_listeners(nb_db, content, parameters):
    return Response({'listeners': nb_db.list_listeners()})


@rest(POST, LISTENERS, _responses)
def post_listener(nb_db, content, parameters):
    received = get_entity(content, 'listener')
    return Response({'listener': nb_db.add_listener(received)})


@rest(GET, LISTENER_ENTITY, _responses)
def show_listener(nb_db, content, parameters):
    return Response({'listener': nb_db.get_listener(parameters[LISTENER_ID])})


@rest(PUT, LISTENER_ENTITY, _responses)
def put_listener(nb_db, content, parameters):
    received = get_entity(content, 'listener')
    return Response(
        {'listener': nb_db.update_listener(parameters[LISTENER_ID], received)}
    )


@rest(DELETE, LISTENER_ENTITY, _responses)
def delete_listener(nb_db, content, parameters):
    nb_db.delete_listener(parameters[LISTENER_ID])
    return Response()


@rest(GET, f'{LISTENER_ENTITY}/stats', _responses)
def show_listener_stats(nb_db, content, parameters):
    return Response(
        {'stats': nb_db.get_listener_stats(parameters[LISTENER_ID])}
    )
