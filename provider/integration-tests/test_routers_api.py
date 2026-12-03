# Copyright 2019-2021 Red Hat, Inc.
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

import pytest

from lib.ansiblelib import get_playbook
from lib.api_lib import create_entity
from lib.api_lib import delete_entity
from lib.api_lib import get_entity
from lib.api_lib import get_routers
from lib.api_lib import update_and_assert

PLAYBOOK_CONFIG = {
    'cloud_name': 'ovirt',
}


@pytest.mark.parametrize('family', [4, 6], ids=['IPv4', 'IPv6'])
def test_router_api(family):
    config = {'ip_version': family}
    config.update(PLAYBOOK_CONFIG)

    get_playbook('create_routers_api.yml', config).run()
    get_playbook('cleanup_routers_api.yml', config).run()


def test_renamed_router_is_found_by_id():
    router = create_entity('routers', {'router': {'name': 'before_rename'}})
    router_id = router['router']['id']
    try:
        update_and_assert(
            'routers', router_id, {'router': {'name': 'after_rename'}}
        )
        stored = get_entity('routers', router_id)['router']
        assert stored['name'] == 'after_rename'
        assert stored['status'] == 'ACTIVE'
        listed = get_routers()
        assert [r['name'] for r in listed if r['id'] == router_id] == [
            'after_rename'
        ]
    finally:
        delete_entity('routers', router_id)
