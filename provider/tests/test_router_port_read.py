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
Reading a router LSP while its router interface is being added: the LSP
already points to an LRP that does not exist yet. Listing ports must not fail
then (found by the Terraform tests, which read ports while the interface of
another network is being added).
"""

from __future__ import absolute_import

from ovsdbapp.backend.ovs_idl.idlutils import RowNotFound

import constants as ovnconst
from test_failed_requests import lsp
from test_failed_requests import make_api

LRP_NAME = 'lrp-a'


def switch_port(name, addresses, port_type=''):
    port = lsp(name, addresses, port_type=port_type)
    port.dhcpv4_options = []
    port.dhcpv6_options = []
    return port


def router_lsp():
    port = switch_port('a', ['router'], port_type=ovnconst.LSP_TYPE_ROUTER)
    port.options = {ovnconst.LSP_OPTION_ROUTER_PORT: LRP_NAME}
    return port


def test_router_port_without_its_lrp_is_read():
    port = router_lsp()
    api, _ = make_api([port])
    api.ovn_north.get_lrp.side_effect = RowNotFound(
        table=ovnconst.TABLE_LRP, col='name', match=LRP_NAME
    )
    assert api._get_network_port(port).lrp is None


def test_router_port_gets_its_lrp():
    port = router_lsp()
    api, _ = make_api([port])
    assert (
        api._get_network_port(port).lrp is api.ovn_north.get_lrp.return_value
    )
    api.ovn_north.get_lrp.assert_called_once_with(lrp_name=LRP_NAME)


def test_port_without_router_does_not_look_up_an_lrp():
    port = switch_port('b', ['02:00:00:00:00:0b 10.0.0.6'])
    api, _ = make_api([port])
    assert api._get_network_port(port).lrp is None
    api.ovn_north.get_lrp.assert_not_called()
