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

HEALTHMONITORS = f'{LBAAS}/healthmonitors'
HEALTHMONITOR_ID = 'healthmonitor_id'
HEALTHMONITOR_ENTITY = f'{HEALTHMONITORS}/{{{HEALTHMONITOR_ID}}}'


@rest(GET, HEALTHMONITORS, _responses)
def get_health_monitors(nb_db, content, parameters):
    return Response({'healthmonitors': nb_db.list_health_monitors()})


@rest(POST, HEALTHMONITORS, _responses)
def post_health_monitor(nb_db, content, parameters):
    received = get_entity(content, 'healthmonitor')
    return Response({'healthmonitor': nb_db.add_health_monitor(received)})


@rest(GET, HEALTHMONITOR_ENTITY, _responses)
def show_health_monitor(nb_db, content, parameters):
    return Response(
        {
            'healthmonitor': nb_db.get_health_monitor(
                parameters[HEALTHMONITOR_ID]
            )
        }
    )


@rest(PUT, HEALTHMONITOR_ENTITY, _responses)
def put_health_monitor(nb_db, content, parameters):
    received = get_entity(content, 'healthmonitor')
    return Response(
        {
            'healthmonitor': nb_db.update_health_monitor(
                parameters[HEALTHMONITOR_ID], received
            )
        }
    )


@rest(DELETE, HEALTHMONITOR_ENTITY, _responses)
def delete_health_monitor(nb_db, content, parameters):
    nb_db.delete_health_monitor(parameters[HEALTHMONITOR_ID])
    return Response()
