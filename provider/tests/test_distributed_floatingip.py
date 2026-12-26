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
Distributed floating IPs (docs/specs/gateway_scheduler.md, "Distributed
floating IPs"): the NAT entries of the request paths, the floating IP's own
MAC, and step 4 of the reconciliation.
"""
from __future__ import absolute_import

import configparser
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import neutron.api.floating_ips as floating_ips
import neutron.ip as ip_utils
import ovirt_provider_config
from neutron import gateway_reconciler
from neutron.api.floating_ips import FloatingIpTarget
from neutron.mappers.floating_ips import FloatingIP
from neutron.mappers.floating_ips import FloatingipMapper
from neutron.mappers.ports import PortMapper
from ovirt_provider_config_common import distributed_floating_ip

from test_floatingip import EXT_NET_ID
from test_floatingip import FIP_ID
from test_floatingip import FIP_IP
from test_floatingip import Ls
from test_floatingip import ROUTER_ID
from test_floatingip import VM_PORT_ID
from test_floatingip import make_api
from test_floatingip import make_fip_lsp
from test_floatingip import make_lsp

PHYSNET = 'physnet1'
STORED_MAC = '02:00:00:00:00:aa'
OTHER_MAC = '02:00:00:00:00:bb'
NEW_MAC = '02:00:00:00:00:cc'
FIP_PORT_MAC = '00:00:00:00:00:01'
EXTERNAL_MAC = FloatingipMapper.OVN_FLOATINGIP_EXTERNAL_MAC
TARGET = FloatingIpTarget(VM_PORT_ID, ROUTER_ID, '10.0.0.2')


@pytest.fixture
def config():
    parser = configparser.ConfigParser()
    parser.add_section('NETWORK')
    with mock.patch.object(ovirt_provider_config, '_config', parser):
        yield parser['NETWORK']


@pytest.fixture
def enabled(config):
    config['ovn-distributed-floating-ip'] = 'true'
    return config


@pytest.fixture(autouse=True)
def forget_warnings():
    floating_ips._unmapped_chassis_warned.clear()


def network(physnet=PHYSNET):
    ports = []
    if physnet:
        localnet = make_lsp('localnet', [], port_type='localnet')
        localnet.options[ovnconst.LSP_OPTION_NETWORK_NAME] = physnet
        ports.append(localnet)
    return Ls(EXT_NET_ID, 'ext', ports, {})


def associated_fip(**extra_ids):
    return make_fip_lsp(
        **{
            FloatingipMapper.OVN_FLOATINGIP_PORT_ID: VM_PORT_ID,
            FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID: ROUTER_ID,
        },
        **extra_ids,
    )


def nat(external_mac=None, logical_port=None):
    return SimpleNamespace(
        uuid='nat-uuid',
        type=ovnconst.NAT_BOTH,
        external_ip=FIP_IP,
        logical_ip='10.0.0.2',
        external_mac=[external_mac] if external_mac else [],
        logical_port=[logical_port] if logical_port else [],
    )


def make_reconciliation_api(fip, nat_row, net=None, lb_vip=False):
    api = make_api()
    api._list_floatingip_lsps = mock.Mock(return_value=[fip])
    api._get_port_network = mock.Mock(return_value=net or network())
    api._is_lb_vip_port_id = mock.Mock(return_value=lb_vip)
    api.ovn_north.get_lr.return_value = SimpleNamespace(
        uuid=ROUTER_ID, nat=[nat_row] if nat_row else []
    )
    api.ovn_north.list_lsp.return_value = []
    api.ovn_north.list_lrp.return_value = []
    api.ovn_north.list_nats.return_value = [nat_row] if nat_row else []
    return api


class TestConfig(object):
    def test_off_by_default(self, config):
        assert distributed_floating_ip() is False
        assert not gateway_reconciler.is_periodic()

    def test_on(self, enabled):
        assert distributed_floating_ip() is True
        assert gateway_reconciler.is_periodic()

    def test_invalid_value_stops_the_provider(self, config):
        config['ovn-distributed-floating-ip'] = 'maybe'
        with pytest.raises(ValueError):
            gateway_reconciler.check_config()


class TestRandomUniqueMac(object):
    def test_avoids_nat_and_reserved_macs(self):
        nats = [
            SimpleNamespace(external_mac=[STORED_MAC]),
            SimpleNamespace(external_mac=[]),
        ]
        with mock.patch.object(
            ip_utils,
            '_random_mac',
            side_effect=[STORED_MAC, OTHER_MAC, NEW_MAC],
        ):
            mac = ip_utils.random_unique_mac(
                [], [], nats, reserved=(OTHER_MAC,)
            )
        assert mac == NEW_MAC


class TestDistributedNatMac(object):
    def _mac(self, net, external_ids, lb_vip=False):
        api = make_api()
        api._is_lb_vip_port_id = mock.Mock(return_value=lb_vip)
        new_values = {}
        with mock.patch.object(
            ip_utils, 'random_unique_mac', return_value=NEW_MAC
        ) as random_unique_mac:
            mac = api._distributed_nat_mac(
                net, TARGET, external_ids, new_values, reserved=('r',)
            )
        return mac, new_values, random_unique_mac

    def test_off(self, config):
        assert self._mac(network(), {})[:2] == (None, {})

    def test_network_without_physical_network(self, enabled):
        assert self._mac(network(physnet=None), {})[:2] == (None, {})

    def test_load_balancer_vip(self, enabled):
        assert self._mac(network(), {}, lb_vip=True)[:2] == (None, {})

    def test_new_mac_is_kept(self, enabled):
        mac, new_values, random_unique_mac = self._mac(network(), {})
        assert mac == NEW_MAC
        assert new_values == {EXTERNAL_MAC: NEW_MAC}
        assert random_unique_mac.call_args[0][3] == ('r',)

    def test_stored_mac_is_reused(self, enabled):
        mac, new_values, random_unique_mac = self._mac(
            network(), {EXTERNAL_MAC: STORED_MAC}
        )
        assert (mac, new_values) == (STORED_MAC, {})
        random_unique_mac.assert_not_called()


class TestRequestPaths(object):
    def test_centralized_entry(self, config):
        api = make_api()
        api._is_lb_vip_port_id = mock.Mock(return_value=False)
        api._add_floatingip_nat(FIP_IP, TARGET, 'tx')
        api.ovn_north.add_nat.assert_called_once_with(
            lr_id=ROUTER_ID,
            nat_type=ovnconst.NAT_BOTH,
            external_ip=FIP_IP,
            logical_ip='10.0.0.2',
            logical_port=None,
            external_mac=None,
            transaction='tx',
        )

    def test_distributed_entry(self, config):
        api = make_api()
        api._is_lb_vip_port_id = mock.Mock(return_value=False)
        api._add_floatingip_nat(FIP_IP, TARGET, 'tx', external_mac=NEW_MAC)
        kwargs = api.ovn_north.add_nat.call_args[1]
        assert kwargs['logical_port'] == VM_PORT_ID
        assert kwargs['external_mac'] == NEW_MAC

    def _add(self, net):
        api = make_api()
        api.ovn_north.get_ls.return_value = net
        api._get_floatingip_subnet = mock.Mock()
        api._get_floatingip_target = mock.Mock(return_value=TARGET)
        api._is_lb_vip_port_id = mock.Mock(return_value=False)
        api._allocate_ip_address = mock.Mock(return_value=FIP_IP)
        api._sync_load_balancers_of_ports = mock.Mock()
        api._get_floatingip_lsp = mock.Mock()
        api._get_floatingip = mock.Mock(
            return_value=FloatingIP(make_fip_lsp(), net, None, None)
        )
        with mock.patch.object(
            ip_utils,
            'random_unique_mac',
            side_effect=[FIP_PORT_MAC, NEW_MAC],
        ) as random_unique_mac:
            api.add_floatingip(
                {'floating_network_id': EXT_NET_ID, 'port_id': VM_PORT_ID}
            )
        return api, random_unique_mac

    def test_add_distributed(self, enabled):
        api, random_unique_mac = self._add(network())
        external_ids = api.ovn_north.add_floatingip.call_args[1][
            'external_ids'
        ]
        assert external_ids[EXTERNAL_MAC] == NEW_MAC
        assert api.ovn_north.add_floatingip.call_args[1]['addresses'] == [
            f'{FIP_PORT_MAC} {FIP_IP}'
        ]
        assert random_unique_mac.call_args[0][3] == (FIP_PORT_MAC,)
        kwargs = api.ovn_north.add_nat.call_args[1]
        assert kwargs['logical_port'] == VM_PORT_ID
        assert kwargs['external_mac'] == NEW_MAC

    def test_add_centralized_without_physical_network(self, enabled):
        api, _ = self._add(network(physnet=None))
        external_ids = api.ovn_north.add_floatingip.call_args[1][
            'external_ids'
        ]
        assert EXTERNAL_MAC not in external_ids
        assert api.ovn_north.add_nat.call_args[1]['external_mac'] is None

    def test_add_with_the_defaults(self, config):
        api, random_unique_mac = self._add(network())
        assert random_unique_mac.call_count == 1
        assert api.ovn_north.add_nat.call_args[1]['external_mac'] is None

    def _associate(self, fip):
        api = make_api()
        net = network()
        api._get_floatingip_lsp = mock.Mock(return_value=fip)
        api._get_port_network = mock.Mock(return_value=net)
        api._get_floatingip_target = mock.Mock(return_value=TARGET)
        api._is_lb_vip_port_id = mock.Mock(return_value=False)
        api._remove_floatingip_nat = mock.Mock()
        api._sync_load_balancers_of_ports = mock.Mock()
        api._get_floatingip = mock.Mock(
            return_value=FloatingIP(fip, net, None, None)
        )
        with mock.patch.object(
            ip_utils, 'random_unique_mac', return_value=NEW_MAC
        ):
            api.update_floatingip({'port_id': VM_PORT_ID}, FIP_ID)
        written = {}
        for call in api.idl.db_set.call_args_list:
            if call[0][0] == ovnconst.TABLE_LSP:
                written.update(call[0][2][1])
        return api, written

    def test_associate_gets_a_mac(self, enabled):
        api, written = self._associate(make_fip_lsp())
        assert written[EXTERNAL_MAC] == NEW_MAC
        assert api.ovn_north.add_nat.call_args[1]['external_mac'] == NEW_MAC

    def test_reassociate_keeps_the_mac(self, enabled):
        api, written = self._associate(
            make_fip_lsp(**{EXTERNAL_MAC: STORED_MAC})
        )
        assert EXTERNAL_MAC not in written
        assert api.ovn_north.add_nat.call_args[1]['external_mac'] == STORED_MAC


class TestReconciliationPlan(object):
    def _plan(self, fip, nat_row, net=None, lb_vip=False, chassis=None):
        api = make_reconciliation_api(fip, nat_row, net, lb_vip)
        with mock.patch.object(
            ip_utils, 'random_unique_mac', return_value=NEW_MAC
        ):
            return api._plan_floatingip_nats(chassis), api

    def test_centralized_entry_is_distributed(self, enabled):
        row = nat()
        fip = associated_fip()
        changes, _ = self._plan(fip, row)
        assert changes == [
            floating_ips.FloatingIpNatChange(
                fip, row, VM_PORT_ID, NEW_MAC, {EXTERNAL_MAC: NEW_MAC}
            )
        ]

    def test_stored_mac_is_reused(self, enabled):
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        changes, _ = self._plan(fip, nat())
        assert changes[0].external_mac == STORED_MAC
        assert changes[0].new_values == {}

    def test_distributed_entry_is_left(self, enabled):
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        changes, _ = self._plan(fip, nat(STORED_MAC, VM_PORT_ID))
        assert changes == []

    def test_entry_of_another_port_is_moved(self, enabled):
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        changes, _ = self._plan(fip, nat(STORED_MAC, 'old-port'))
        assert changes[0].logical_port == VM_PORT_ID

    def test_entry_distributed_by_others_is_left(self, enabled):
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        changes, _ = self._plan(fip, nat(OTHER_MAC, VM_PORT_ID))
        assert changes == []

    def test_own_entry_is_centralized_with_the_option_off(self, config):
        row = nat(STORED_MAC, VM_PORT_ID)
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        changes, _ = self._plan(fip, row)
        assert changes == [
            floating_ips.FloatingIpNatChange(fip, row, None, None, {})
        ]

    def test_own_entry_is_centralized_without_physical_network(self, enabled):
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        changes, _ = self._plan(
            fip, nat(STORED_MAC, VM_PORT_ID), net=network(physnet=None)
        )
        assert changes[0].external_mac is None

    def test_defaults_change_nothing(self, config):
        assert self._plan(associated_fip(), nat())[0] == []
        fip = associated_fip(**{EXTERNAL_MAC: STORED_MAC})
        assert self._plan(fip, nat(OTHER_MAC, VM_PORT_ID))[0] == []

    def test_load_balancer_vip_and_unassociated(self, enabled):
        assert self._plan(associated_fip(), None, lb_vip=True)[0] == []
        assert self._plan(make_fip_lsp(), nat())[0] == []

    def test_macs_of_one_run_are_distinct(self, enabled):
        first = associated_fip()
        second = make_fip_lsp(
            **{
                FloatingipMapper.OVN_FLOATINGIP_PORT_ID: 'other-port',
                FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID: ROUTER_ID,
            }
        )
        api = make_reconciliation_api(first, nat())
        api._list_floatingip_lsps.return_value = [first, second]
        with mock.patch.object(
            ip_utils,
            'random_unique_mac',
            side_effect=[NEW_MAC, OTHER_MAC],
        ) as random_unique_mac:
            api._plan_floatingip_nats()
        assert NEW_MAC in random_unique_mac.call_args_list[1][0][3]


class TestUnmappedChassisWarning(object):
    def _plan(self, mappings, requested='host1'):
        chassis = SimpleNamespace(
            name='ch1',
            hostname='host1',
            other_config={'ovn-bridge-mappings': mappings},
            external_ids={},
        )
        api = make_reconciliation_api(associated_fip(), nat())
        vm_port = make_lsp(VM_PORT_ID, ['00:00:00:00:00:02 10.0.0.2'])
        vm_port.options[PortMapper.OVN_REQUESTED_CHASSIS] = requested
        api.ovn_north.get_lsp.return_value = vm_port
        with mock.patch.object(
            ip_utils, 'random_unique_mac', return_value=NEW_MAC
        ), mock.patch.object(floating_ips.logging, 'warning') as warning:
            api._plan_floatingip_nats([chassis])
            api._plan_floatingip_nats([chassis])
        return warning

    def test_chassis_without_the_mapping(self, enabled):
        warning = self._plan('other:br-other')
        warning.assert_called_once()
        assert 'ch1' in warning.call_args[0]

    def test_chassis_with_the_mapping(self, enabled):
        self._plan(f'{PHYSNET}:br-ex').assert_not_called()

    def test_port_requested_on_an_unknown_chassis(self, enabled):
        self._plan('other:br-other', requested='host9').assert_not_called()


class TestWriteNat(object):
    def test_distribute(self):
        api = make_api()
        fip = associated_fip()
        tx = mock.Mock()
        api._write_floatingip_nat(
            floating_ips.FloatingIpNatChange(
                fip, nat(), VM_PORT_ID, NEW_MAC, {EXTERNAL_MAC: NEW_MAC}
            ),
            tx,
        )
        assert api.idl.db_set.call_args_list == [
            mock.call(
                ovnconst.TABLE_NAT,
                'nat-uuid',
                ('logical_port', VM_PORT_ID),
                ('external_mac', NEW_MAC),
            ),
            mock.call(
                ovnconst.TABLE_LSP,
                fip.uuid,
                ('external_ids', {EXTERNAL_MAC: NEW_MAC}),
            ),
        ]
        assert tx.add.call_count == 2

    def test_centralize(self):
        api = make_api()
        tx = mock.Mock()
        api._write_floatingip_nat(
            floating_ips.FloatingIpNatChange(
                associated_fip(), nat(), None, None, {}
            ),
            tx,
        )
        assert api.idl.db_clear.call_args_list == [
            mock.call(ovnconst.TABLE_NAT, 'nat-uuid', 'logical_port'),
            mock.call(ovnconst.TABLE_NAT, 'nat-uuid', 'external_mac'),
        ]
        api.idl.db_set.assert_not_called()


class TestReconciliation(object):
    def test_nat_changes_are_written_in_the_run(self, enabled):
        api = make_reconciliation_api(associated_fip(), nat())
        api.ovn_north.list_lr.return_value = []
        api.ovn_north.list_ls.return_value = []
        api.ovn_north.list_ha_chassis_groups.return_value = []
        with mock.patch(
            'ovn_connection.list_chassis', return_value=None
        ), mock.patch.object(
            ip_utils, 'random_unique_mac', return_value=NEW_MAC
        ):
            assert api.reconcile_gateway_chassis() == 1
        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        assert tx.add.call_count == 2

    def test_defaults_write_nothing(self, config):
        api = make_reconciliation_api(associated_fip(), nat())
        api.ovn_north.list_lr.return_value = []
        api.ovn_north.list_ls.return_value = []
        api.ovn_north.list_ha_chassis_groups.return_value = []
        with mock.patch('ovn_connection.list_chassis') as list_chassis:
            assert api.reconcile_gateway_chassis() == 0
        list_chassis.assert_not_called()
        api.tx_manager.transaction.assert_not_called()
