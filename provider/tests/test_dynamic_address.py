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
A port with a dynamic address gets it from ovn-northd after the commit. The
port API answers once northd has given it, as neutron answers with the
address, and so do the requests that need it right away (a floating IP, a
router interface by port), found by the integration tests, which associated
a floating IP with a port northd had not given an address yet.
"""

from __future__ import absolute_import

from unittest import mock

import pytest

from handlers.base_handler import BadRequestError
import neutron.api.ports as ports_api
from test_failed_requests import NETWORK_ID
from test_failed_requests import lsp
from test_failed_requests import make_api

MAC = '02:00:00:00:00:0b'


def dynamic_port(address=None):
    port = lsp(
        'b',
        [MAC + ' dynamic'],
        dynamic=[MAC + ' ' + address] if address else (),
    )
    port.dhcpv4_options = []
    port.dhcpv6_options = []
    port.enabled = []
    port.up = []
    return port


@pytest.fixture
def sleep():
    with mock.patch.object(ports_api.time, 'sleep') as sleep:
        yield sleep


class TestWaitForDynamicAddress(object):
    def test_waits_for_northd(self, sleep):
        api, _ = make_api([])
        filled = dynamic_port('10.0.0.7')
        api.ovn_north.get_lsp.side_effect = [dynamic_port(), filled]
        assert api._wait_for_dynamic_address(dynamic_port()) is filled
        assert sleep.call_count == 2
        api.ovn_north.get_lsp.assert_called_with(lsp_id='b')

    @pytest.mark.parametrize(
        'port',
        [
            dynamic_port('10.0.0.7'),
            lsp('b', [MAC + ' 10.0.0.7']),
            lsp('b', [MAC]),
            lsp('b', []),
        ],
        ids=['dynamic-given', 'static', 'mac-only', 'no-address'],
    )
    def test_returns_at_once(self, sleep, port):
        api, _ = make_api([])
        assert api._wait_for_dynamic_address(port) is port
        sleep.assert_not_called()
        api.ovn_north.get_lsp.assert_not_called()

    def test_gives_up_after_the_timeout(self, sleep):
        api, _ = make_api([])
        api.ovn_north.get_lsp.return_value = dynamic_port()
        clock = iter(range(100))
        with mock.patch.object(
            ports_api.time, 'monotonic', lambda: next(clock)
        ), mock.patch.object(ports_api.logging, 'warning') as warning:
            port = api._wait_for_dynamic_address(dynamic_port())
        assert port.dynamic_addresses == []
        assert sleep.call_count == int(ports_api.DYNAMIC_ADDRESS_TIMEOUT) - 1
        warning.assert_called_once()


def network_api():
    api, _ = make_api([dynamic_port(), dynamic_port('10.0.0.7')])
    return api


class TestAnswers(object):
    def test_add_port_answers_with_the_dynamic_address(self, sleep):
        api = network_api()
        api.ovn_north.get_lsp.side_effect = [
            dynamic_port(),
            dynamic_port('10.0.0.7'),
        ]
        port = api.add_port({'network_id': NETWORK_ID, 'name': 'b'})
        assert port['fixed_ips'][0]['ip_address'] == '10.0.0.7'

    def test_floating_ip_waits_for_the_address(self, sleep):
        api = network_api()
        api.ovn_north.get_lsp.side_effect = [dynamic_port(), dynamic_port()]
        with mock.patch.object(
            ports_api, 'DYNAMIC_ADDRESS_TIMEOUT', 0
        ), pytest.raises(BadRequestError, match='no IPv4 address'):
            api._get_floatingip_target(NETWORK_ID, 'b')
        api.ovn_north.get_lsp.reset_mock(side_effect=True)
        api.ovn_north.get_lsp.side_effect = [
            dynamic_port(),
            dynamic_port('10.0.0.7'),
        ]
        api._get_subnet_gateway_router_id = mock.Mock(return_value=None)
        with pytest.raises(BadRequestError, match='not connected to a router'):
            api._get_floatingip_target(NETWORK_ID, 'b')
