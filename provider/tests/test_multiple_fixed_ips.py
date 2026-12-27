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
Several fixed IPs on a port (docs/specs/multiple_fixed_ips.md): the request
checks, the addresses written to OVN and allocated by the provider, the
port update that would strand a floating IP, floating IPs on a chosen
address, load balancer members and router interfaces.
"""

from __future__ import absolute_import

import contextlib
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import neutron.api.ports as ports_api
import neutron.ip as ip_utils
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from neutron.api.base import address_allocation_lock
from neutron.api.floating_ips import FloatingIpTarget
from neutron.mappers.base import RestDataError
from neutron.mappers.floating_ips import FloatingipMapper
from neutron.mappers.ports import PortMapper
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper
from test_failed_requests import NETWORK_ID
from test_failed_requests import SUBNET_ID
from test_failed_requests import lsp
from test_failed_requests import make_api

MAC = '02:00:00:00:00:0b'
FIP_ID = '11111111-1111-1111-1111-111111111111'
OTHER_FIP_ID = '11111111-1111-1111-1111-222222222222'
ROUTER_ID = '44444444-4444-4444-4444-444444444444'
GW_PORT_ID = '33333333-3333-3333-3333-333333333333'
EXT_NET_ID = '77777777-7777-7777-7777-777777777777'


def written_addresses(api):
    """The addresses columns written by the port requests."""
    update = api.ovn_north.create_ovn_update_command.return_value
    return [
        call.args[1]
        for call in update.add.call_args_list
        if call.args and call.args[0] == ovnconst.ROW_LSP_ADDRESSES
    ]


def port_api(ports=()):
    api, subnet = make_api(list(ports))
    api._wait_for_dynamic_address = lambda port: port
    api._get_network_port = mock.Mock()
    api._serialize_port = mock.Mock(return_value={})
    api.get_port = mock.Mock(return_value={})
    return api, subnet


def add(api, fixed_ips):
    return api.add_port(
        {
            'network_id': NETWORK_ID,
            'name': 'b',
            'mac_address': MAC,
            'port_security_enabled': False,
            'fixed_ips': fixed_ips,
        }
    )


def vm_port(name, *ips, external_ids=None):
    port = lsp(name, [' '.join((MAC,) + ips)])
    port.external_ids.update(external_ids or {})
    port.dhcpv4_options = []
    port.dhcpv6_options = []
    return port


def fip_lsp(fip_id, port_id, fixed_ip=None, address='172.16.0.10'):
    external_ids = {
        FloatingipMapper.OVN_FLOATINGIP_MARKER: 'true',
        PortMapper.OVN_NIC_NAME: FloatingipMapper.FLOATINGIP_PREFIX + fip_id,
        FloatingipMapper.OVN_FLOATINGIP_PORT_ID: port_id,
        FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID: ROUTER_ID,
    }
    if fixed_ip:
        external_ids[FloatingipMapper.OVN_FLOATINGIP_FIXED_IP] = fixed_ip
    return SimpleNamespace(
        uuid='uuid-' + fip_id,
        name=fip_id,
        type='',
        addresses=['02:00:00:00:00:f1 ' + address],
        dynamic_addresses=[],
        external_ids=external_ids,
        options={},
    )


class TestPortMapper(object):
    def test_accepts_several_entries(self):
        PortMapper.validate_update_rest_input(
            {
                'fixed_ips': [
                    {'ip_address': '10.0.0.5'},
                    {'subnet_id': SUBNET_ID},
                    {'subnet_id': SUBNET_ID, 'ip_address': '10.0.0.6'},
                ]
            }
        )

    @pytest.mark.parametrize(
        'fixed_ips',
        [
            [{'ip_address': '10.0.0.5'}, {'ip_address': '10.0.0.5'}],
            [{'ip_address': 'fd00::5'}, {'ip_address': 'fd00:0::5'}],
        ],
        ids=['same', 'same-ipv6-spelled-differently'],
    )
    def test_refuses_a_duplicate_address(self, fixed_ips):
        with pytest.raises(RestDataError, match='Duplicate IP address'):
            PortMapper.validate_update_rest_input({'fixed_ips': fixed_ips})

    @pytest.mark.parametrize(
        'second, message',
        [
            ('10.0.0.6', 'must be a dictionary'),
            ({'mac_address': MAC}, 'at least the ip_address or'),
            ({'ip_address': '10.0.0.300'}, 'Invalid IP address'),
        ],
        ids=['not-a-dict', 'no-address-nor-subnet', 'invalid-address'],
    )
    def test_checks_every_entry(self, second, message):
        with pytest.raises(RestDataError, match=message):
            PortMapper.validate_update_rest_input(
                {'fixed_ips': [{'ip_address': '10.0.0.5'}, second]}
            )

    def test_lists_every_address(self):
        port = vm_port('b', '10.0.0.5', '10.0.0.6', '10.0.0.7')
        assert PortMapper.get_fixed_ips(
            port, SimpleNamespace(uuid=SUBNET_ID), None
        ) == [
            {'ip_address': ip, 'subnet_id': SUBNET_ID}
            for ip in ('10.0.0.5', '10.0.0.6', '10.0.0.7')
        ]

    def test_lists_the_dynamic_address(self):
        port = lsp('b', [MAC + ' dynamic'], dynamic=[MAC + ' 10.0.0.9'])
        assert PortMapper.get_fixed_ips(port, None, None) == [
            {'ip_address': '10.0.0.9', 'subnet_id': None}
        ]


PORT_IPS_CASES = {
    'static': (
        vm_port('a', '10.0.0.5', '10.0.0.6'),
        None,
        ['10.0.0.5', '10.0.0.6'],
    ),
    'dynamic': (
        lsp('a', [MAC + ' dynamic'], dynamic=[MAC + ' 10.0.0.9']),
        None,
        ['10.0.0.9'],
    ),
    'dynamic-pending': (lsp('a', [MAC + ' dynamic']), None, []),
    'router': (
        lsp('a', ['router'], port_type='router'),
        SimpleNamespace(networks=['10.0.0.1/24']),
        ['10.0.0.1'],
    ),
    'vip': (lsp('a', [MAC + ' 10.0.0.5', 'unknown']), None, ['10.0.0.5']),
    'none': (lsp('a', []), None, []),
}


class TestIpHelpers(object):
    @pytest.mark.parametrize(
        'port, lrp, expected',
        list(PORT_IPS_CASES.values()),
        ids=list(PORT_IPS_CASES),
    )
    def test_port_ips(self, port, lrp, expected):
        assert ip_utils.get_port_ips(port, lrp) == expected

    def test_used_ips_are_every_address_of_every_port(self):
        updated = vm_port('b', '10.0.0.7')
        router = lsp('r', ['router'], port_type='router')
        network = SimpleNamespace(
            ports=[vm_port('a', '10.0.0.5', '10.0.0.6'), updated, router]
        )
        lrp = SimpleNamespace(networks=['10.0.0.1/24'])
        used = ip_utils.get_network_used_ips(
            network,
            router_port_of=lambda port: lrp if port is router else None,
            skip_port=updated,
        )
        assert used == {'10.0.0.5', '10.0.0.6', '10.0.0.1'}

    def test_second_address_is_not_available(self):
        network = SimpleNamespace(
            ports=[vm_port('a', '10.0.0.5', '10.0.0.6')], other_config={}
        )
        assert not ip_utils.is_ip_available_in_network(network, '10.0.0.6')


class TestAddPort(object):
    def test_one_address_is_written_as_before(self):
        api, _ = port_api()
        add(api, [{'ip_address': '10.0.0.5'}])
        assert written_addresses(api) == [[MAC + ' 10.0.0.5']]

    def test_one_entry_without_address_stays_dynamic(self):
        api, _ = port_api()
        add(api, [{'subnet_id': SUBNET_ID}])
        assert written_addresses(api) == [[MAC + ' dynamic']]

    def test_several_given_addresses(self):
        api, _ = port_api()
        add(api, [{'ip_address': '10.0.0.6'}, {'ip_address': '10.0.0.5'}])
        assert written_addresses(api) == [[MAC + ' 10.0.0.6 10.0.0.5']]

    def test_missing_addresses_are_allocated_in_order(self):
        api, _ = port_api([vm_port('a', '10.0.0.2', '10.0.0.4')])
        api.ovn_north.get_ls.return_value.other_config[
            ovnconst.LS_OPTION_EXCLUDE_IPS
        ] = '10.0.0.6..10.0.0.7'
        add(
            api,
            [
                {'subnet_id': SUBNET_ID},
                {'ip_address': '10.0.0.3'},
                {'subnet_id': SUBNET_ID},
                {'subnet_id': SUBNET_ID},
            ],
        )
        assert written_addresses(api) == [
            [MAC + ' 10.0.0.5 10.0.0.3 10.0.0.8 10.0.0.9']
        ]

    def test_address_of_a_router_port_is_not_allocated(self):
        router = lsp('r', ['router'], port_type='router')
        router.options = {ovnconst.LSP_OPTION_ROUTER_PORT: 'lrp-r'}
        api, _ = port_api([router])
        api.ovn_north.get_lrp.return_value = SimpleNamespace(
            networks=['10.0.0.2/24']
        )
        add(api, [{'subnet_id': SUBNET_ID}, {'subnet_id': SUBNET_ID}])
        assert written_addresses(api) == [[MAC + ' 10.0.0.3 10.0.0.4']]

    @pytest.mark.parametrize(
        'taken',
        [
            vm_port('a', '10.0.0.4', '10.0.0.5'),
            lsp('a', [MAC + ' dynamic'], dynamic=[MAC + ' 10.0.0.5']),
        ],
        ids=['second-static', 'dynamic'],
    )
    def test_address_in_use_is_refused(self, taken):
        api, _ = port_api([taken])
        with pytest.raises(RestDataError, match='already in use'):
            add(api, [{'ip_address': '10.0.0.5'}, {'subnet_id': SUBNET_ID}])
        [tx] = api.tx_manager.transactions
        tx.commit.assert_not_called()

    @pytest.mark.parametrize('ip', ['10.0.1.5', '10.0.0.0', '10.0.0.255'])
    def test_address_outside_the_subnet_is_refused(self, ip):
        api, _ = port_api()
        with pytest.raises(RestDataError, match='not a valid IP address'):
            add(api, [{'ip_address': ip}, {'subnet_id': SUBNET_ID}])

    def test_other_subnet_in_a_second_entry_is_refused(self):
        api, _ = port_api()
        with pytest.raises(RestDataError, match='is different from'):
            add(
                api,
                [{'ip_address': '10.0.0.5'}, {'subnet_id': str(uuid.uuid4())}],
            )

    def test_automatic_ipv6_subnet_takes_one_entry(self):
        api, subnet = port_api()
        subnet.cidr = 'fd00::/64'
        subnet.external_ids[SubnetMapper.OVN_IP_VERSION] = '6'
        subnet.external_ids[SubnetMapper.OVN_IPV6_ADDRESS_MODE] = (
            SubnetMapper.IPV6_ADDRESS_MODE_STATELESS
        )
        with pytest.raises(BadRequestError, match='only one fixed IP'):
            add(api, [{'subnet_id': SUBNET_ID}, {'subnet_id': SUBNET_ID}])

    def test_allocation_waits_for_pending_dynamic_addresses(self):
        pending = lsp('a', [MAC + ' dynamic'])
        api, _ = port_api([pending])
        network = api.ovn_north.get_ls.return_value

        def northd_gives_the_address(seconds):
            pending.dynamic_addresses = [MAC + ' 10.0.0.2']

        with mock.patch.object(
            ports_api.time, 'sleep', side_effect=northd_gives_the_address
        ) as sleep:
            add(api, [{'subnet_id': SUBNET_ID}, {'subnet_id': SUBNET_ID}])
        sleep.assert_called_once()
        assert network.ports[0] is pending
        assert written_addresses(api) == [[MAC + ' 10.0.0.3 10.0.0.4']]

    def test_allocation_gives_up_waiting_after_the_timeout(self):
        api, _ = port_api([lsp('a', [MAC + ' dynamic'])])
        clock = iter(range(100))
        with mock.patch.object(ports_api.time, 'sleep'), mock.patch.object(
            ports_api.time, 'monotonic', lambda: next(clock)
        ), mock.patch.object(ports_api.logging, 'warning') as warning:
            add(api, [{'subnet_id': SUBNET_ID}, {'subnet_id': SUBNET_ID}])
        warning.assert_called_once()
        assert written_addresses(api) == [[MAC + ' 10.0.0.2 10.0.0.3']]

    def test_allocation_holds_the_lock(self):
        assert (
            port_api()[0]._allocation_lock([{}, {}]) is address_allocation_lock
        )
        assert isinstance(
            port_api()[0]._allocation_lock([{}]), contextlib.nullcontext
        )
        assert isinstance(
            port_api()[0]._allocation_lock(None), contextlib.nullcontext
        )

    def test_lock_is_held_while_committing(self):
        api, _ = port_api()
        held = []
        tx_manager = api.tx_manager
        original = tx_manager.create_transaction

        def create_transaction(*args, **kwargs):
            tx = original(*args, **kwargs)
            tx.commit.side_effect = lambda: held.append(
                address_allocation_lock.locked()
            )
            return tx

        tx_manager.create_transaction = create_transaction
        add(api, [{'subnet_id': SUBNET_ID}, {'subnet_id': SUBNET_ID}])
        assert held == [True]
        assert not address_allocation_lock.locked()


class TestUpdatePort(object):
    def update(self, api, port, fixed_ips):
        api.ovn_north.get_lsp.return_value = port
        return api.update_port({'fixed_ips': fixed_ips}, port.name)

    def test_kept_addresses_are_not_in_use(self):
        port = vm_port('b', '10.0.0.5', '10.0.0.6')
        api, _ = port_api([port])
        self.update(
            api,
            port,
            [
                {'ip_address': '10.0.0.6'},
                {'ip_address': '10.0.0.5'},
                {'subnet_id': SUBNET_ID},
            ],
        )
        assert written_addresses(api) == [
            [MAC + ' 10.0.0.6 10.0.0.5 10.0.0.2']
        ]

    def test_one_kept_address_is_not_in_use(self):
        port = vm_port('b', '10.0.0.5')
        api, _ = port_api([port])
        self.update(api, port, [{'ip_address': '10.0.0.5'}])
        assert written_addresses(api) == [[MAC + ' 10.0.0.5']]

    def test_address_of_another_port_is_refused(self):
        port = vm_port('b', '10.0.0.5')
        api, _ = port_api([port, vm_port('a', '10.0.0.7', '10.0.0.8')])
        with pytest.raises(RestDataError, match='already in use'):
            self.update(
                api,
                port,
                [{'ip_address': '10.0.0.5'}, {'ip_address': '10.0.0.8'}],
            )

    def test_router_port_takes_one_address(self):
        port = lsp('b', ['router'], port_type=ovnconst.LSP_TYPE_ROUTER)
        api, _ = port_api([port])
        with pytest.raises(BadRequestError, match='only one fixed IP'):
            self.update(
                api,
                port,
                [{'ip_address': '10.0.0.5'}, {'ip_address': '10.0.0.6'}],
            )

    @pytest.mark.parametrize(
        'stored', ['10.0.0.6', None], ids=['stored', 'legacy-first-address']
    )
    def test_dropping_a_floating_ip_address_is_refused(self, stored):
        port = vm_port('b', '10.0.0.6', '10.0.0.7')
        fip = fip_lsp(FIP_ID, 'b', fixed_ip=stored)
        api, _ = port_api([port, fip])
        api.ovn_north.get_lr.return_value = SimpleNamespace(nat=[])
        with pytest.raises(
            BadRequestError,
            match='because its original fixed_ip has been associated',
        ):
            self.update(
                api,
                port,
                [{'ip_address': '10.0.0.7'}, {'subnet_id': SUBNET_ID}],
            )
        assert api.tx_manager.transactions == []

    def test_keeping_the_floating_ip_address_is_allowed(self):
        port = vm_port('b', '10.0.0.6')
        api, _ = port_api([port, fip_lsp(FIP_ID, 'b', fixed_ip='10.0.0.6')])
        self.update(
            api,
            port,
            [{'ip_address': '10.0.0.6'}, {'ip_address': '10.0.0.9'}],
        )
        assert written_addresses(api) == [[MAC + ' 10.0.0.6 10.0.0.9']]

    def test_floating_ip_on_a_stale_nat_address_counts(self):
        port = vm_port('b', '10.0.0.7')
        api, _ = port_api([port, fip_lsp(FIP_ID, 'b')])
        api.ovn_north.get_lr.return_value = SimpleNamespace(
            nat=[
                SimpleNamespace(
                    type=ovnconst.NAT_BOTH,
                    external_ip='172.16.0.10',
                    logical_ip='10.0.0.6',
                )
            ]
        )
        assert api._port_floatingip_fixed_ips(port) == {'10.0.0.6'}

    def test_other_attributes_are_not_checked(self):
        port = vm_port('b', '10.0.0.6')
        api, _ = port_api([port, fip_lsp(FIP_ID, 'b', fixed_ip='10.0.0.6')])
        api.ovn_north.get_lsp.return_value = port
        api.update_port({'name': 'renamed'}, port.name)
        assert written_addresses(api) == []


class TestFloatingIpAddress(object):
    def setup(self, *ips, fips=()):
        port = vm_port('b', *ips)
        gw_port = lsp(GW_PORT_ID, ['router'], port_type='router')
        internal = SimpleNamespace(
            uuid=NETWORK_ID, ports=[port] + list(fips), other_config={}
        )
        external = SimpleNamespace(
            uuid=EXT_NET_ID, ports=[gw_port], other_config={}
        )
        ports = {'b': port, GW_PORT_ID: gw_port}
        ports.update({fip.name: fip for fip in fips})
        api, subnet = make_api([port])
        api.ovn_north.get_lsp.side_effect = lambda lsp_id: ports[lsp_id]
        api.ovn_north.list_ls.return_value = [internal, external]
        subnet.external_ids[SubnetMapper.OVN_GATEWAY_ROUTER_ID] = ROUTER_ID
        api.ovn_north.get_lr.return_value = SimpleNamespace(
            uuid=ROUTER_ID,
            external_ids={RouterMapper.OVN_ROUTER_GATEWAY_PORT: GW_PORT_ID},
            nat=[],
        )
        return api

    def target(self, api, fixed_ip_address=None, floatingip_id=None):
        return api._get_floatingip_target(
            EXT_NET_ID,
            'b',
            floatingip_id=floatingip_id,
            fixed_ip_address=fixed_ip_address,
        )

    def test_one_address_needs_no_choice(self):
        api = self.setup('10.0.0.5')
        assert self.target(api) == FloatingIpTarget('b', ROUTER_ID, '10.0.0.5')

    def test_several_addresses_need_a_choice(self):
        api = self.setup('10.0.0.5', '10.0.0.6')
        with pytest.raises(BadRequestError, match='multiple fixed IPv4'):
            self.target(api)

    def test_chosen_address(self):
        api = self.setup('10.0.0.5', '10.0.0.6')
        assert self.target(api, '10.0.0.6').logical_ip == '10.0.0.6'

    def test_address_not_on_the_port(self):
        api = self.setup('10.0.0.5', '10.0.0.6')
        with pytest.raises(BadRequestError, match='does not have fixed ip'):
            self.target(api, '10.0.0.7')

    def test_another_address_of_the_port_may_have_one(self):
        other = fip_lsp(OTHER_FIP_ID, 'b', fixed_ip='10.0.0.5')
        api = self.setup('10.0.0.5', '10.0.0.6', fips=[other])
        assert self.target(api, '10.0.0.6').logical_ip == '10.0.0.6'

    def test_the_same_address_has_one(self):
        other = fip_lsp(OTHER_FIP_ID, 'b', fixed_ip='10.0.0.5')
        api = self.setup('10.0.0.5', '10.0.0.6', fips=[other])
        with pytest.raises(ConflictError, match='already has floating IP'):
            self.target(api, '10.0.0.5')

    def test_the_floating_ip_itself_is_no_conflict(self):
        fip = fip_lsp(FIP_ID, 'b', fixed_ip='10.0.0.5')
        api = self.setup('10.0.0.5', '10.0.0.6', fips=[fip])
        assert self.target(api, '10.0.0.5', FIP_ID).logical_ip == '10.0.0.5'

    def test_legacy_floating_ip_holds_the_first_address(self):
        other = fip_lsp(OTHER_FIP_ID, 'b')
        api = self.setup('10.0.0.5', fips=[other])
        with pytest.raises(ConflictError):
            self.target(api)


class TestFloatingIpUpdate(object):
    def api(self, fip, nat_logical_ip=None):
        api, _ = make_api([fip])
        api.ovn_north.get_lsp.return_value = fip
        nat = (
            [
                SimpleNamespace(
                    type=ovnconst.NAT_BOTH,
                    external_ip='172.16.0.10',
                    logical_ip=nat_logical_ip,
                    logical_port=[],
                    external_mac=[],
                )
            ]
            if nat_logical_ip
            else []
        )
        api.ovn_north.get_lr.return_value = SimpleNamespace(nat=nat)
        api._get_floatingip = mock.Mock(return_value=None)
        api._sync_load_balancers_of_ports = mock.Mock()
        api._distributed_nat_mac = mock.Mock(return_value=None)
        api._is_lb_vip_port_id = mock.Mock(return_value=False)
        return api

    def update(self, api, fixed_ip):
        api._get_floatingip_target = mock.Mock(
            return_value=FloatingIpTarget('b', ROUTER_ID, fixed_ip)
        )
        api.update_floatingip(
            {'port_id': 'b', 'fixed_ip_address': fixed_ip}, FIP_ID
        )
        assert api._get_floatingip_target.call_args.kwargs == {
            'floatingip_id': FIP_ID,
            'fixed_ip_address': fixed_ip,
        }

    def stored(self, api):
        return [
            call.args[2][1][FloatingipMapper.OVN_FLOATINGIP_FIXED_IP]
            for call in api.idl.db_set.call_args_list
            if call.args[0] == ovnconst.TABLE_LSP
        ]

    def test_moves_the_nat_entry_to_another_address(self):
        fip = fip_lsp(FIP_ID, 'b', fixed_ip='10.0.0.5')
        api = self.api(fip, nat_logical_ip='10.0.0.5')
        self.update(api, '10.0.0.6')
        api.ovn_north.remove_nat.assert_called_once()
        assert api.ovn_north.add_nat.call_args.kwargs['logical_ip'] == (
            '10.0.0.6'
        )
        assert self.stored(api) == ['10.0.0.6']

    def test_rewrites_a_stale_nat_entry(self):
        fip = fip_lsp(FIP_ID, 'b')
        api = self.api(fip, nat_logical_ip='10.0.0.5')
        self.update(api, '10.0.0.7')
        api.ovn_north.remove_nat.assert_called_once()
        assert api.ovn_north.add_nat.call_args.kwargs['logical_ip'] == (
            '10.0.0.7'
        )

    def test_same_address_leaves_the_nat_entry(self):
        fip = fip_lsp(FIP_ID, 'b')
        api = self.api(fip, nat_logical_ip='10.0.0.5')
        self.update(api, '10.0.0.5')
        api.ovn_north.remove_nat.assert_not_called()
        api.ovn_north.add_nat.assert_not_called()
        assert self.stored(api) == ['10.0.0.5']


class TestFloatingIpMapper(object):
    def test_fixed_ip_address_is_passed(self):
        func = mock.Mock()
        FloatingipMapper.rest2row(
            None,
            func,
            {'port_id': 'b', 'fixed_ip_address': '10.0.0.6'},
            floatingip_id=FIP_ID,
        )
        func.assert_called_once_with(
            None,
            floatingip_id=FIP_ID,
            description=None,
            port_id='b',
            fixed_ip_address='10.0.0.6',
        )

    @pytest.mark.parametrize(
        'body',
        [
            {'fixed_ip_address': '10.0.0.6'},
            {'port_id': None, 'fixed_ip_address': '10.0.0.6'},
        ],
        ids=['no-port', 'null-port'],
    )
    def test_fixed_ip_address_needs_a_port(self, body):
        with pytest.raises(RestDataError, match='without a port_id'):
            FloatingipMapper.validate_update_rest_input(body)

    def test_invalid_fixed_ip_address(self):
        with pytest.raises(RestDataError, match='Invalid IP address'):
            FloatingipMapper.validate_update_rest_input(
                {'port_id': 'b', 'fixed_ip_address': 'x'}
            )

    @pytest.mark.parametrize(
        'external_ids, expected',
        [
            (
                {FloatingipMapper.OVN_FLOATINGIP_FIXED_IP: '10.0.0.6'},
                '10.0.0.6',
            ),
            ({}, '10.0.0.5'),
        ],
        ids=['stored', 'legacy'],
    )
    def test_fixed_ip_address_in_responses(self, external_ids, expected):
        fixed_ips = [
            {'ip_address': '10.0.0.5', 'subnet_id': SUBNET_ID},
            {'ip_address': '10.0.0.6', 'subnet_id': SUBNET_ID},
        ]
        assert (
            FloatingipMapper.associated_fixed_ip(external_ids, fixed_ips)
            == expected
        )


class TestLoadBalancers(object):
    def test_member_is_found_on_a_second_address(self):
        from ovndb.lb_commands import IdlTopology

        ls = SimpleNamespace(
            uuid='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
            ports=[vm_port('vm', '10.0.0.5', '10.0.0.6')],
        )
        tables = {
            ovnconst.TABLE_LS: SimpleNamespace(rows={uuid.UUID(ls.uuid): ls})
        }
        topology = IdlTopology(SimpleNamespace(tables=tables))
        assert topology.port_by_address(ls.uuid, '10.0.0.6') == 'vm'
        assert topology.port_by_address(ls.uuid, '10.0.0.5') == 'vm'
        assert topology.port_by_address(ls.uuid, '10.0.0.7') is None

    def test_vip_port_takes_one_address(self):
        api, _ = make_api([])
        with pytest.raises(BadRequestError, match='several fixed IPs'):
            api._validate_vip_port(vm_port('b', '10.0.0.5', '10.0.0.6'))


class TestRouterInterface(object):
    def test_port_with_several_addresses_is_refused(self):
        api, _ = make_api([])
        with pytest.raises(BadRequestError, match='only one fixed IP'):
            api._get_ip_netmask_for_lrp(
                vm_port('b', '10.0.0.5', '10.0.0.6'), ROUTER_ID, '10.0.0.0/24'
            )
