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
"""
provider:segmentation_id of a vlan network: the OpenStack CLI sends it as a
string, which used to create a flat network that could not be deleted.
"""

from __future__ import absolute_import

from unittest import mock

import pytest

from neutron.mappers.networks import NetworkMapper
from neutron.mappers.networks import PhysicalNetworkProviderDataError


def vlan_network(segmentation_id):
    return {
        'name': 'vlan',
        'provider:network_type': 'vlan',
        'provider:physical_network': 'physnet',
        'provider:segmentation_id': segmentation_id,
    }


@pytest.mark.parametrize('vlan,expected', [(42, 42), ('43', 43), (' 7 ', 7)])
def test_vlan_id_is_an_integer(vlan, expected):
    rest = vlan_network(vlan)
    NetworkMapper.validate_add_rest_input(rest)
    func = mock.Mock()
    NetworkMapper.rest2row(None, func, rest, None)
    assert func.call_args.kwargs['vlan'] == expected


@pytest.mark.parametrize('vlan', ['x', '', 0, 4095, '4095', 1.5, True, None])
def test_invalid_vlan_id_is_refused(vlan):
    with pytest.raises(PhysicalNetworkProviderDataError, match='1 to 4094'):
        NetworkMapper.validate_add_rest_input(vlan_network(vlan))


def test_flat_network_has_no_vlan():
    rest = {
        'name': 'flat',
        'provider:network_type': 'flat',
        'provider:physical_network': 'physnet',
    }
    NetworkMapper.validate_add_rest_input(rest)
    func = mock.Mock()
    NetworkMapper.rest2row(None, func, rest, None)
    assert func.call_args.kwargs['vlan'] is None
