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
Gateway chassis scheduling (docs/specs/gateway_scheduler.md): the pure
functions of neutron.gateway_scheduler, the NB command writing a binding,
the request paths and the reconciliation of NeutronApi, the configuration
and the background reconciler.
"""
from __future__ import absolute_import

import configparser
import random
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import neutron.gateway_scheduler as gw
import ovirt_provider_config
from neutron import gateway_reconciler
from neutron.mappers.routers import RouterMapper
from neutron.neutron_api import NeutronApi
from ovirt_provider_config_common import gateway_chassis_max
from ovirt_provider_config_common import gateway_reschedule_interval
from ovirt_provider_config_common import gateway_scheduler
from ovndb.gateway_chassis_command import SetGatewayChassisCommand

LEASTLOADED = 'leastloaded'
CHANCE = 'chance'
STATIC = 'static'
MARKER = {gw.SCHEDULER_MARKER: LEASTLOADED}


def chassis(name, cms='enable-chassis-as-gw', mappings='', column='other'):
    settings = {}
    if cms is not None:
        settings[gw.CMS_OPTIONS] = cms
    if mappings:
        settings[gw.BRIDGE_MAPPINGS] = mappings
    if column == 'other':
        return SimpleNamespace(
            name=name, other_config=settings, external_ids={}
        )
    return SimpleNamespace(name=name, other_config={}, external_ids=settings)


def gwc(name, priority, marker=None):
    external_ids = {gw.SCHEDULER_MARKER: marker} if marker else {}
    return SimpleNamespace(
        chassis_name=name, priority=priority, external_ids=external_ids
    )


def lrp(rows=(), group=None, name='lrp-gw'):
    return SimpleNamespace(
        name=name, gateway_chassis=list(rows), ha_chassis_group=group
    )


class TestEligibleChassis(object):
    def test_needs_the_gateway_option(self):
        rows = [
            chassis('a'),
            chassis('b', cms=None),
            chassis('c', cms='enable-chassis-as-gw-not'),
        ]
        assert gw.eligible_chassis(rows, None) == ['a']

    def test_other_items_of_the_cms_options(self):
        rows = [
            chassis('a', cms='availability-zones=az1, enable-chassis-as-gw')
        ]
        assert gw.eligible_chassis(rows, None) == ['a']

    def test_read_from_external_ids_of_older_ovn(self):
        rows = [chassis('a', column='external')]
        assert gw.eligible_chassis(rows, None) == ['a']

    def test_other_config_first(self):
        row = chassis('a', cms='')
        row.external_ids = {gw.CMS_OPTIONS: 'enable-chassis-as-gw'}
        assert gw.eligible_chassis([row], None) == []

    def test_physical_network_of_the_external_network(self):
        rows = [
            chassis('a', mappings='physnet1:br-ex,physnet2:br-2'),
            chassis('b', mappings='physnet2:br-2'),
            chassis('c'),
        ]
        assert gw.eligible_chassis(rows, 'physnet1') == ['a']
        assert gw.eligible_chassis(rows, None) == ['a', 'b', 'c']

    def test_allow_list(self):
        rows = [chassis('c'), chassis('a'), chassis('b')]
        assert gw.eligible_chassis(rows, None, ['b', 'c', 'x']) == ['b', 'c']

    def test_sorted(self):
        rows = [chassis('c'), chassis('a'), chassis('b')]
        assert gw.eligible_chassis(rows, None) == ['a', 'b', 'c']


class TestSchedulers(object):
    def test_ordered_chassis(self):
        rows = [gwc('b', 1), gwc('a', 3), gwc('c', 2)]
        assert gw.ordered_chassis(rows) == ['a', 'c', 'b']

    def test_leastloaded_spreads_the_active_gateway(self):
        eligible = ['ch1', 'ch2', 'ch3']
        loads = gw.compute_loads([])
        bindings = []
        for _ in range(6):
            binding = gw.schedule(LEASTLOADED, [], eligible, 5, loads)
            gw.update_loads(loads, binding, 1)
            bindings.append(binding)
        assert all(sorted(binding) == eligible for binding in bindings)
        active = [binding[0] for binding in bindings]
        assert {name: active.count(name) for name in eligible} == {
            'ch1': 2,
            'ch2': 2,
            'ch3': 2,
        }

    def test_leastloaded_per_rank(self):
        loads = gw.compute_loads([['a', 'b'], ['a', 'c']])
        assert gw.schedule(LEASTLOADED, [], ['a', 'b', 'c'], 2, loads) == [
            'b',
            'a',
        ]

    def test_leastloaded_ties_by_name(self):
        loads = gw.compute_loads([])
        assert gw.schedule(LEASTLOADED, [], ['c', 'b', 'a'], 3, loads) == [
            'a',
            'b',
            'c',
        ]

    @pytest.mark.parametrize('scheduler', [LEASTLOADED, CHANCE])
    def test_maximum(self, scheduler):
        binding = gw.schedule(
            scheduler,
            [],
            ['a', 'b', 'c'],
            2,
            gw.compute_loads([]),
            random.Random(1),
        )
        assert len(binding) == 2

    def test_chance_is_a_random_subset(self):
        eligible = ['a', 'b', 'c', 'd']
        seen = set()
        for seed in range(20):
            binding = gw.schedule(
                CHANCE, [], eligible, 3, None, random.Random(seed)
            )
            assert len(binding) == 3
            assert len(set(binding)) == 3
            assert set(binding) <= set(eligible)
            seen.add(tuple(binding))
        assert len(seen) > 1

    def test_chance_is_reproducible_with_a_seed(self):
        first = gw.schedule(
            CHANCE, [], ['a', 'b', 'c'], 3, None, random.Random(7)
        )
        second = gw.schedule(
            CHANCE, [], ['c', 'b', 'a'], 3, None, random.Random(7)
        )
        assert first == second

    def test_chance_keeps_the_kept_chassis_first(self):
        binding = gw.schedule(
            CHANCE, ['b'], ['a', 'b', 'c'], 3, None, random.Random(3)
        )
        assert binding[0] == 'b'
        assert sorted(binding) == ['a', 'b', 'c']


class TestOwnership(object):
    def test_unbound(self):
        assert gw.binding_owner(lrp(), ['a']) == gw.OWNER_UNBOUND

    def test_marked_rows(self):
        rows = [gwc('a', 2, CHANCE), gwc('b', 1, LEASTLOADED)]
        assert gw.binding_owner(lrp(rows), []) == gw.OWNER_SCHEDULER

    def test_static_list(self):
        rows = [gwc('b', 1), gwc('a', 2)]
        assert gw.binding_owner(lrp(rows), ['a', 'b']) == gw.OWNER_STATIC

    @pytest.mark.parametrize(
        'static', [[], ['b', 'a'], ['a'], ['a', 'b', 'c']]
    )
    def test_other_rows_are_not_owned(self, static):
        rows = [gwc('a', 2), gwc('b', 1)]
        assert gw.binding_owner(lrp(rows), static) == gw.OWNER_NONE

    def test_partly_marked_rows_are_not_owned(self):
        rows = [gwc('a', 2, LEASTLOADED), gwc('b', 1)]
        assert gw.binding_owner(lrp(rows), []) == gw.OWNER_NONE

    def test_ha_chassis_group_is_not_owned(self):
        assert gw.binding_owner(lrp(group=['g']), []) == gw.OWNER_NONE


class TestPlanBinding(object):
    def _plan(self, owner, current, eligible, count=3, loads=None):
        return gw.plan_binding(
            LEASTLOADED,
            owner,
            current,
            eligible,
            count,
            loads or gw.compute_loads([]),
        )

    def test_removed_active_gateway(self):
        assert self._plan(
            gw.OWNER_SCHEDULER, ['a', 'b', 'c'], ['b', 'c', 'd']
        ) == ['b', 'c', 'd']

    def test_filled_up_with_a_new_chassis(self):
        assert self._plan(gw.OWNER_SCHEDULER, ['b', 'a'], ['a', 'b', 'c']) == [
            'b',
            'a',
            'c',
        ]

    def test_full_binding_unchanged(self):
        assert (
            self._plan(
                gw.OWNER_SCHEDULER, ['c', 'a', 'b'], ['a', 'b', 'c', 'd']
            )
            is None
        )

    def test_never_emptied(self):
        assert self._plan(gw.OWNER_SCHEDULER, ['a', 'b'], []) is None

    def test_not_owned(self):
        assert self._plan(gw.OWNER_NONE, [], ['a']) is None

    def test_unbound(self):
        assert self._plan(gw.OWNER_UNBOUND, [], ['a', 'b']) == ['a', 'b']

    def test_static_is_scheduled_anew_even_if_unchanged(self):
        assert self._plan(gw.OWNER_STATIC, ['a', 'b'], ['a', 'b']) == [
            'a',
            'b',
        ]

    def test_static_is_spread(self):
        loads = gw.compute_loads([['a', 'b']])
        assert self._plan(
            gw.OWNER_STATIC, ['a', 'b'], ['a', 'b'], loads=loads
        ) == ['b', 'a']

    def test_lower_maximum_trims(self):
        assert self._plan(
            gw.OWNER_SCHEDULER, ['a', 'b', 'c'], ['a', 'b', 'c'], count=2
        ) == ['a', 'b']


class FakeRow(object):
    def __init__(self, **columns):
        self.__dict__.update(columns)
        self.added = []
        self.deleted = []
        self.verified = []

    def addvalue(self, column, value):
        self.added.append((column, value))

    def delvalue(self, column, value):
        self.deleted.append((column, value))

    def verify(self, column):
        self.verified.append(column)


class TestSetGatewayChassisCommand(object):
    def test_writes_exactly_the_binding(self):
        kept = FakeRow(chassis_name='b', priority=1, external_ids={'x': 'y'})
        dropped = FakeRow(chassis_name='z', priority=2, external_ids={})
        port = FakeRow(name='lrp-gw', gateway_chassis=[kept, dropped])
        inserted = FakeRow(external_ids={})
        api = mock.MagicMock()
        api.lookup.return_value = port
        txn = mock.Mock()
        txn.insert.return_value = inserted

        SetGatewayChassisCommand(api, 'lrp-gw', ['b', 'a'], MARKER).run_idl(
            txn
        )

        api.lookup.assert_called_once_with(ovnconst.TABLE_LRP, 'lrp-gw')
        assert port.verified == ['gateway_chassis']
        assert port.deleted == [('gateway_chassis', dropped)]
        assert port.added == [('gateway_chassis', inserted)]
        assert (kept.priority, kept.external_ids) == (
            2,
            {'x': 'y', gw.SCHEDULER_MARKER: LEASTLOADED},
        )
        assert (
            inserted.name,
            inserted.chassis_name,
            inserted.priority,
            inserted.external_ids,
        ) == ('lrp-gw_a', 'a', 1, MARKER)

    def test_port_inserted_by_the_same_transaction(self):
        port = FakeRow(name='lrp-new')
        api = mock.MagicMock()
        api.lookup.return_value = port
        txn = mock.Mock()
        txn.insert.side_effect = lambda table: FakeRow()

        SetGatewayChassisCommand(api, 'lrp-new', ['a', 'b'], MARKER).run_idl(
            txn
        )

        assert [
            (row.name, row.priority, row.external_ids) for _, row in port.added
        ] == [('lrp-new_a', 2, MARKER), ('lrp-new_b', 1, MARKER)]


ROUTER_ID = '44444444-4444-4444-4444-444444444444'
GW_LSP = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'


def make_api():
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.tx_manager = mock.MagicMock()
    api.security_group_support = False
    return api


def setup_router(api, port, physnet=None):
    gw_lsp = SimpleNamespace(name=GW_LSP, type='', options={})
    ports = [gw_lsp]
    if physnet:
        ports.append(
            SimpleNamespace(
                name='localnet',
                type=ovnconst.LSP_TYPE_LOCALNET,
                options={ovnconst.LSP_OPTION_NETWORK_NAME: physnet},
            )
        )
    network = SimpleNamespace(uuid='ext', ports=ports)
    lr = SimpleNamespace(
        uuid=ROUTER_ID,
        ports=[port],
        external_ids={RouterMapper.OVN_ROUTER_GATEWAY_PORT: GW_LSP},
    )
    api.ovn_north.list_ls.return_value = [network]
    api.ovn_north.list_lr.return_value = [lr]
    api.ovn_north.get_lrp.return_value = port
    api.ovn_north.get_ls.return_value = network
    api.ovn_north.get_lsp.return_value = gw_lsp
    return network


@pytest.fixture
def config():
    parser = configparser.ConfigParser()
    parser.add_section('NETWORK')
    with mock.patch.object(ovirt_provider_config, '_config', parser):
        yield parser['NETWORK']


@pytest.fixture
def sb_chassis():
    with mock.patch('ovn_connection.list_chassis') as list_chassis:
        yield list_chassis


def tx_of(api):
    return api.tx_manager.transaction.return_value.__enter__.return_value


class TestReconciliation(object):
    def test_static_does_nothing(self, config, sb_chassis):
        api = make_api()
        assert api.reconcile_gateway_chassis() == 0
        sb_chassis.assert_not_called()
        api.tx_manager.transaction.assert_not_called()

    def test_without_southbound_db(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        sb_chassis.return_value = None
        api = make_api()
        setup_router(api, lrp([gwc('a', 1, LEASTLOADED)]))
        assert api.reconcile_gateway_chassis() is None
        api.tx_manager.transaction.assert_not_called()

    def test_empty_chassis_table_removes_nothing(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        sb_chassis.return_value = []
        api = make_api()
        setup_router(api, lrp([gwc('a', 1, LEASTLOADED)]))
        assert api.reconcile_gateway_chassis() == 0
        api.ovn_north.set_scheduled_gateway_chassis.assert_not_called()

    def test_replaces_a_removed_chassis(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        sb_chassis.return_value = [chassis('b'), chassis('c')]
        api = make_api()
        port = lrp([gwc('a', 2, LEASTLOADED), gwc('b', 1, LEASTLOADED)])
        setup_router(api, port)

        assert api.reconcile_gateway_chassis() == 1

        api.ovn_north.set_scheduled_gateway_chassis.assert_called_once_with(
            port.name, ['b', 'c'], MARKER, transaction=tx_of(api)
        )

    def test_uses_the_physical_network(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        sb_chassis.return_value = [
            chassis('a', mappings='physnet1:br-ex'),
            chassis('b', mappings='other:br-ex'),
        ]
        api = make_api()
        port = lrp()
        setup_router(api, port, physnet='physnet1')

        api.reconcile_gateway_chassis()

        api.ovn_north.set_scheduled_gateway_chassis.assert_called_once_with(
            port.name, ['a'], MARKER, transaction=tx_of(api)
        )

    def test_leaves_bindings_it_does_not_own(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        sb_chassis.return_value = [chassis('b')]
        api = make_api()
        setup_router(api, lrp([gwc('a', 1)]))
        assert api.reconcile_gateway_chassis() == 0
        api.tx_manager.transaction.assert_not_called()

    def test_reschedules_static_bindings(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = CHANCE
        config['ovn-gateway-chassis'] = 'a'
        sb_chassis.return_value = [chassis('a'), chassis('b')]
        api = make_api()
        port = lrp([gwc('a', 1)])
        setup_router(api, port)

        assert api.reconcile_gateway_chassis() == 1

        api.ovn_north.set_scheduled_gateway_chassis.assert_called_once_with(
            port.name,
            ['a'],
            {gw.SCHEDULER_MARKER: CHANCE},
            transaction=tx_of(api),
        )


class TestRequestPaths(object):
    def test_new_port_is_scheduled_in_the_transaction(
        self, config, sb_chassis
    ):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        config['ovn-gateway-chassis-max'] = '2'
        sb_chassis.return_value = [chassis('a'), chassis('b'), chassis('c')]
        api = make_api()
        setup_router(api, lrp([gwc('a', 1, LEASTLOADED)], name='lrp-other'))
        tx = mock.Mock()

        api._bind_new_gateway_port('lrp-new', tx, network_id='ext')

        api.ovn_north.set_scheduled_gateway_chassis.assert_called_once_with(
            'lrp-new', ['b', 'a'], MARKER, transaction=tx
        )
        api.ovn_north.set_lrp_gateway_chassis.assert_not_called()

    def test_static_writes_as_before(self, config, sb_chassis):
        config['ovn-gateway-chassis'] = 'ch1,ch2'
        api = make_api()
        tx = mock.Mock()

        api._bind_new_gateway_port('lrp-new', tx, network_id='ext')

        api.ovn_north.set_lrp_gateway_chassis.assert_called_once_with(
            'lrp-new', ['ch1', 'ch2'], transaction=tx
        )
        api.ovn_north.set_scheduled_gateway_chassis.assert_not_called()
        sb_chassis.assert_not_called()

    def test_unbound_port_without_eligible_chassis(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = CHANCE
        sb_chassis.return_value = [chassis('a', cms=None)]
        api = make_api()
        port = lrp()
        setup_router(api, port)
        api.ovn_north.lrp_has_gateway_chassis.return_value = False

        assert not api._ensure_gateway_chassis(port.name)

        api.ovn_north.set_scheduled_gateway_chassis.assert_not_called()

    def test_unbound_port_is_scheduled(self, config, sb_chassis):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        sb_chassis.return_value = [chassis('a')]
        api = make_api()
        port = lrp()
        setup_router(api, port)
        api.ovn_north.lrp_has_gateway_chassis.return_value = False

        assert api._ensure_gateway_chassis(port.name)

        api.ovn_north.set_scheduled_gateway_chassis.assert_called_once_with(
            port.name, ['a'], MARKER, transaction=None
        )


class TestConfig(object):
    def test_defaults(self, config):
        assert gateway_scheduler() == STATIC
        assert gateway_chassis_max() == 5
        assert gateway_reschedule_interval() == 60

    @pytest.mark.parametrize(
        'key,value,reader',
        [
            ('ovn-gateway-scheduler', 'random', gateway_scheduler),
            ('ovn-gateway-chassis-max', '0', gateway_chassis_max),
            ('ovn-gateway-chassis-max', 'x', gateway_chassis_max),
            (
                'ovn-gateway-reschedule-interval',
                '-1',
                gateway_reschedule_interval,
            ),
        ],
    )
    def test_invalid_values(self, config, key, value, reader):
        config[key] = value
        with pytest.raises(ValueError):
            reader()
        with pytest.raises(ValueError):
            gateway_reconciler.check_config()

    def test_scheduler_without_southbound_db_is_logged(self, config):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        with mock.patch('neutron.gateway_reconciler.logging') as log:
            gateway_reconciler.check_config()
        log.error.assert_called_once()


class TestReconciler(object):
    def test_not_started_with_static(self, config):
        factory = mock.Mock()
        assert gateway_reconciler.start(factory, threading.Lock()) is None
        factory.assert_not_called()

    def test_runs_once_at_startup_with_interval_0(self, config):
        config['ovn-gateway-scheduler'] = LEASTLOADED
        config['ovn-gateway-reschedule-interval'] = '0'
        factory = mock.Mock()
        factory.return_value.reconcile_gateway_chassis.return_value = 0

        reconciler = gateway_reconciler.start(factory, threading.Lock())
        reconciler.stop()

        reconcile = factory.return_value.reconcile_gateway_chassis
        reconcile.assert_called_once_with()

    def test_run_holds_the_lock(self):
        lock = mock.MagicMock()
        factory = mock.Mock()
        reconciler = gateway_reconciler.GatewayReconciler(factory, lock, 0)
        reconciler.run_once()
        lock.__enter__.assert_called_once()
        factory.return_value.reconcile_gateway_chassis.assert_called_once()

    def test_failed_run_is_logged(self):
        factory = mock.Mock(side_effect=RuntimeError('nb down'))
        reconciler = gateway_reconciler.GatewayReconciler(
            factory, threading.Lock(), 0
        )
        with mock.patch('neutron.gateway_reconciler.logging') as log:
            reconciler.run_once()
        log.exception.assert_called_once()

    def test_southbound_db_loss_logged_once(self):
        factory = mock.Mock()
        factory.return_value.reconcile_gateway_chassis.return_value = None
        reconciler = gateway_reconciler.GatewayReconciler(
            factory, threading.Lock(), 0
        )
        with mock.patch('neutron.gateway_reconciler.logging') as log:
            reconciler.run_once()
            reconciler.run_once()
        log.warning.assert_called_once()
