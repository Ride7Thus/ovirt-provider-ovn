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

from handlers.base_handler import BadRequestError
from handlers.base_handler import GET
from handlers.base_handler import POST
from handlers.base_handler import Response
from handlers.selecting_handler import rest
from handlers.lbaas_routes import LBAAS
from handlers.lbaas_routes import _responses
import neutron.mappers.load_balancers as lbm
from ovirt_provider_config_common import octavia_url_with_version
from ovirt_provider_config_common import tenant_id

PROVIDER = 'provider'
PROJECT_ID = 'project_id'


@rest(GET, '', _responses, serialized=False)
def get_versions(nb_db, content, parameters):
    return Response(
        {
            'versions': [
                {
                    'id': 'v2.0',
                    'status': 'CURRENT',
                    'updated': '2016-12-11T00:00:00Z',
                    'links': [
                        {'href': octavia_url_with_version(), 'rel': 'self'}
                    ],
                }
            ]
        }
    )


@rest(GET, f'{LBAAS}/providers', _responses, serialized=False)
def get_providers(nb_db, content, parameters):
    return Response(
        {
            'providers': [
                {
                    'name': lbm.PROVIDER_NAME,
                    'description': lbm.PROVIDER_DESCRIPTION,
                }
            ]
        }
    )


def _validate_provider(parameters):
    if parameters[PROVIDER] != lbm.PROVIDER_NAME:
        raise BadRequestError(
            f'Provider {parameters[PROVIDER]} is not enabled, the only '
            f'provider is {lbm.PROVIDER_NAME}'
        )


@rest(
    GET,
    f'{LBAAS}/providers/{{provider}}/flavor_capabilities',
    _responses,
    serialized=False,
)
def get_flavor_capabilities(nb_db, content, parameters):
    _validate_provider(parameters)
    return Response({'flavor_capabilities': []})


@rest(
    GET,
    f'{LBAAS}/providers/{{provider}}/availability_zone_capabilities',
    _responses,
    serialized=False,
)
def get_availability_zone_capabilities(nb_db, content, parameters):
    _validate_provider(parameters)
    return Response({'availability_zone_capabilities': []})


@rest(GET, f'{LBAAS}/flavors', _responses, serialized=False)
def get_flavors(nb_db, content, parameters):
    return Response({'flavors': []})


@rest(GET, f'{LBAAS}/flavorprofiles', _responses, serialized=False)
def get_flavor_profiles(nb_db, content, parameters):
    return Response({'flavorprofiles': []})


@rest(GET, f'{LBAAS}/availabilityzones', _responses, serialized=False)
def get_availability_zones(nb_db, content, parameters):
    return Response({'availability_zones': []})


@rest(GET, f'{LBAAS}/availabilityzoneprofiles', _responses, serialized=False)
def get_availability_zone_profiles(nb_db, content, parameters):
    return Response({'availability_zone_profiles': []})


@rest(GET, f'{LBAAS}/l7policies', _responses, serialized=False)
def get_l7policies(nb_db, content, parameters):
    return Response({'l7policies': []})


@rest(POST, f'{LBAAS}/l7policies', _responses, serialized=False)
def post_l7policies(nb_db, content, parameters):
    raise BadRequestError(
        f'L7 policies are not supported by the {lbm.PROVIDER_NAME} provider'
    )


def _quota(project_id):
    return dict(lbm.quota(), project_id=project_id)


@rest(GET, f'{LBAAS}/quotas', _responses, serialized=False)
def get_quotas(nb_db, content, parameters):
    return Response({'quotas': [_quota(tenant_id())]})


@rest(GET, f'{LBAAS}/quotas/defaults', _responses, serialized=False)
def get_default_quotas(nb_db, content, parameters):
    return Response({'quota': lbm.quota()})


@rest(GET, f'{LBAAS}/quotas/{{project_id}}', _responses, serialized=False)
def get_project_quotas(nb_db, content, parameters):
    return Response({'quota': lbm.quota()})
