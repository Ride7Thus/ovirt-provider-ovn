# Copyright 2026 Red Hat, Inc.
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

import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import neutron.metadata as metadata
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.mappers.base import RestDataError
from neutron.mappers.networks import Network
from neutron.mappers.networks import NetworkMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.neutron_api import NeutronApi

NETWORK_ID = '55555555-5555-5555-5555-555555555555'
SUBNET_ID = '66666666-6666-6666-6666-666666666666'
META_NAME = 'ovnmeta-' + NETWORK_ID
META_MAC = metadata.metadata_port_mac(NETWORK_ID)


def lsp(
    name,
    addresses=(),
    dynamic=(),
    port_type='',
    external_ids=None,
    options=None,
):
    return SimpleNamespace(
        uuid='uuid-' + name,
        name=name,
        type=port_type,
        addresses=list(addresses),
        dynamic_addresses=list(dynamic),
        external_ids=dict(external_ids or {}),
        options=dict(options or {}),
        tag=[],
    )


def vm_port(name, ip):
    return lsp(
        name,
        addresses=['56:6f:00:00:00:01 dynamic'],
        dynamic=['56:6f:00:00:00:01 ' + ip],
        external_ids={'ovirt_nic_name': name},
    )


def meta_port(ip, mtu='1442', cidr_prefix=24, **extra_ids):
    external_ids = {
        metadata.KEY_DEVICE_OWNER: metadata.DEVICE_OWNER_METADATA,
        metadata.KEY_NETWORK_ID: NETWORK_ID,
        metadata.KEY_CIDRS: '{}/{}'.format(ip, cidr_prefix),
        metadata.KEY_MTU: mtu,
    }
    external_ids.update(extra_ids)
    return lsp(
        META_NAME,
        addresses=['{} {}'.format(META_MAC, ip)],
        port_type=ovnconst.LSP_TYPE_LOCALPORT,
        external_ids=external_ids,
    )


def network(ports=(), enabled=True, exclude_ips=None, mtu=None):
    external_ids = {
        NetworkMapper.OVN_NETWORK_NAME: 'net',
        metadata.OVN_METADATA_ENABLED: str(enabled),
    }
    if mtu:
        external_ids[NetworkMapper.OVN_MTU] = mtu
    other_config = {'subnet': '10.0.0.0/24'}
    if exclude_ips:
        other_config[ovnconst.LS_OPTION_EXCLUDE_IPS] = exclude_ips
    return SimpleNamespace(
        uuid=NETWORK_ID,
        name='ovirt-net-' + NETWORK_ID,
        ports=list(ports),
        external_ids=external_ids,
        other_config=other_config,
    )


def subnet(cidr='10.0.0.0/24', gateway='10.0.0.1', route=None, version=4):
    options = {}
    if gateway:
        options[SubnetMapper.OVN_GATEWAY] = gateway
    if route:
        options[metadata.DHCP_CLASSLESS_STATIC_ROUTE] = route
    return SimpleNamespace(
        uuid=SUBNET_ID,
        cidr=cidr,
        options=options,
        external_ids={
            SubnetMapper.OVN_NETWORK_ID: NETWORK_ID,
            SubnetMapper.OVN_IP_VERSION: str(version),
        },
    )


def make_api(ls, dhcp):
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.ovn_north = mock.MagicMock()
    api.tx_manager = mock.MagicMock()
    api.security_group_support = False
    api.ovn_north.get_ls.return_value = ls
    api.ovn_north.get_dhcp.return_value = dhcp
    return api


def committed(api):
    """The commands added to the sync transaction."""
    tx = api.tx_manager.transaction.return_value.__enter__.return_value
    return [c.args[0] for c in tx.add.call_args_list]


def added_port(api):
    """The columns of the metadata port added with lsp_add."""
    api.idl.lsp_add.assert_called_once()
    args, kwargs = api.idl.lsp_add.call_args
    assert args == (NETWORK_ID, META_NAME)
    assert kwargs.pop('may_exist') is False
    return kwargs


def route_set(api):
    """The classless static route set on the subnet, or None."""
    for call in api.idl.db_set.call_args_list:
        if call.args[0] == ovnconst.TABLE_DHCP_Options:
            column, value = call.args[2]
            assert column == ovnconst.ROW_DHCP_OPTIONS
            return value[metadata.DHCP_CLASSLESS_STATIC_ROUTE]
    return None


class TestContract(object):
    def test_routes_with_gateway(self):
        assert (
            metadata.classless_routes('10.0.0.2', '10.0.0.1')
            == '{169.254.169.254/32,10.0.0.2,0.0.0.0/0,10.0.0.1}'
        )

    def test_routes_without_gateway(self):
        assert (
            metadata.classless_routes('10.0.0.2', None)
            == '{169.254.169.254/32,10.0.0.2}'
        )

    def test_mac_is_stable_and_locally_administered(self):
        mac = metadata.metadata_port_mac(NETWORK_ID)
        assert mac == metadata.metadata_port_mac(NETWORK_ID)
        assert mac != metadata.metadata_port_mac(SUBNET_ID)
        assert re.match(r'^02(:[0-9a-f]{2}){5}$', mac)

    def test_port_columns(self):
        columns = metadata.port_columns(
            NETWORK_ID, META_MAC, '10.0.0.2', '10.0.0.0/24', 1400
        )
        assert columns == {
            'type': 'localport',
            'addresses': [META_MAC + ' 10.0.0.2'],
            'external_ids': {
                'ovirt_device_owner': 'ovirt:metadata',
                'ovirt_network_id': NETWORK_ID,
                'ovirt_metadata_cidrs': '10.0.0.2/24',
                'ovirt_mtu': '1400',
            },
        }

    @pytest.mark.parametrize(
        'ip,cidr,usable',
        [
            ('10.0.0.2', '10.0.0.0/24', True),
            ('10.0.0.0', '10.0.0.0/24', False),
            ('10.0.0.255', '10.0.0.0/24', False),
            ('10.0.1.2', '10.0.0.0/24', False),
            ('10.0.0.0', '10.0.0.0/31', True),
            (None, '10.0.0.0/24', False),
        ],
    )
    def test_usable_ip(self, ip, cidr, usable):
        assert metadata.is_usable_ip(ip, cidr) is usable

    def test_is_metadata_port(self):
        assert metadata.is_metadata_port(meta_port('10.0.0.2'))
        # a localport of someone else
        assert not metadata.is_metadata_port(
            lsp('other', port_type=ovnconst.LSP_TYPE_LOCALPORT)
        )
        assert not metadata.is_metadata_port(lsp(META_NAME))


class TestSyncCreates(object):
    def test_first_host_address_after_the_gateway(self):
        api = make_api(network(), subnet())
        api.sync_metadata(NETWORK_ID)
        columns = added_port(api)
        assert columns['type'] == 'localport'
        assert columns['addresses'] == [META_MAC + ' 10.0.0.2']
        assert columns['external_ids']['ovirt_metadata_cidrs'] == (
            '10.0.0.2/24'
        )
        assert route_set(api) == (
            '{169.254.169.254/32,10.0.0.2,0.0.0.0/0,10.0.0.1}'
        )
        assert len(committed(api)) == 2

    def test_no_exclude_ips_is_set(self):
        api = make_api(network(), subnet())
        api.sync_metadata(NETWORK_ID)
        tables = [c.args[0] for c in api.idl.db_set.call_args_list]
        assert ovnconst.TABLE_LS not in tables

    def test_skips_used_and_excluded_addresses(self):
        ls = network(
            ports=[vm_port('vm1', '10.0.0.2')],
            exclude_ips='10.0.0.3 10.0.0.5..10.0.0.7',
        )
        api = make_api(ls, subnet())
        api.sync_metadata(NETWORK_ID)
        assert added_port(api)['addresses'] == [META_MAC + ' 10.0.0.4']

    def test_skips_router_port_addresses(self):
        router_lsp = lsp(
            'rp',
            addresses=['router'],
            port_type=ovnconst.LSP_TYPE_ROUTER,
            options={ovnconst.LSP_OPTION_ROUTER_PORT: 'lrp-rp'},
        )
        api = make_api(network(ports=[router_lsp]), subnet())
        api.ovn_north.get_lrp.return_value = SimpleNamespace(
            networks=['10.0.0.2/24']
        )
        api.sync_metadata(NETWORK_ID)
        api.ovn_north.get_lrp.assert_called_once_with(lrp_name='lrp-rp')
        assert added_port(api)['addresses'] == [META_MAC + ' 10.0.0.3']

    def test_without_gateway(self):
        api = make_api(network(), subnet(gateway=None))
        api.sync_metadata(NETWORK_ID)
        # OVN keeps the first host address even without a gateway
        assert added_port(api)['addresses'] == [META_MAC + ' 10.0.0.2']
        assert route_set(api) == '{169.254.169.254/32,10.0.0.2}'

    def test_first_host_address_stays_free_when_the_gateway_is_elsewhere(
        self,
    ):
        api = make_api(network(), subnet(gateway='10.0.0.254'))
        api.sync_metadata(NETWORK_ID)
        assert added_port(api)['addresses'] == [META_MAC + ' 10.0.0.2']

    @pytest.mark.parametrize(
        'cidr,reserved',
        [
            ('10.0.0.0/24', {'10.0.0.1'}),
            ('10.0.0.0/29', {'10.0.0.1'}),
            ('10.0.0.0/30', set()),
        ],
    )
    def test_ipam_reserved_ips(self, cidr, reserved):
        assert metadata.ipam_reserved_ips(cidr) == reserved

    def test_network_mtu(self):
        api = make_api(network(mtu='1400'), subnet())
        api.sync_metadata(NETWORK_ID)
        assert added_port(api)['external_ids']['ovirt_mtu'] == '1400'

    def test_no_free_address(self):
        ls = network(ports=[vm_port('vm1', '10.0.0.2')])
        api = make_api(ls, subnet(cidr='10.0.0.0/30'))
        with pytest.raises(ConflictError):
            api.sync_metadata(NETWORK_ID)


class TestSyncUpdates(object):
    ROUTE = '{169.254.169.254/32,10.0.0.2,0.0.0.0/0,10.0.0.1}'

    def test_in_sync_writes_nothing(self):
        ls = network(ports=[meta_port('10.0.0.2')])
        api = make_api(ls, subnet(route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        api.tx_manager.transaction.assert_not_called()

    def test_extra_external_ids_are_kept(self):
        ls = network(ports=[meta_port('10.0.0.2', other='x')])
        api = make_api(ls, subnet(route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        api.tx_manager.transaction.assert_not_called()

    def test_gateway_change_keeps_the_address(self):
        ls = network(ports=[meta_port('10.0.0.2')])
        api = make_api(ls, subnet(gateway='10.0.0.254', route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        api.idl.lsp_add.assert_not_called()
        assert route_set(api) == (
            '{169.254.169.254/32,10.0.0.2,0.0.0.0/0,10.0.0.254}'
        )
        assert len(committed(api)) == 1

    def test_address_taken_by_the_new_gateway_moves(self):
        ls = network(ports=[meta_port('10.0.0.2')])
        api = make_api(ls, subnet(gateway='10.0.0.2', route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        table, row, *columns = api.idl.db_set.call_args_list[0].args
        assert (table, row) == (ovnconst.TABLE_LSP, 'uuid-' + META_NAME)
        assert dict(columns)['addresses'] == [META_MAC + ' 10.0.0.3']
        assert route_set(api) == (
            '{169.254.169.254/32,10.0.0.3,0.0.0.0/0,10.0.0.2}'
        )

    def test_mtu_change_updates_the_port(self):
        ls = network(ports=[meta_port('10.0.0.2')], mtu='1300')
        api = make_api(ls, subnet(route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        table, row, *columns = api.idl.db_set.call_args_list[0].args
        assert table == ovnconst.TABLE_LSP
        assert dict(columns)['external_ids']['ovirt_mtu'] == '1300'
        assert len(committed(api)) == 1


class TestSyncRemoves(object):
    ROUTE = '{169.254.169.254/32,10.0.0.2,0.0.0.0/0,10.0.0.1}'

    def _assert_removed(self, api, route=True):
        api.idl.lsp_del.assert_called_once_with('uuid-' + META_NAME)
        if route:
            api.idl.db_remove.assert_called_once_with(
                ovnconst.TABLE_DHCP_Options,
                SUBNET_ID,
                ovnconst.ROW_DHCP_OPTIONS,
                metadata.DHCP_CLASSLESS_STATIC_ROUTE,
            )
        api.idl.lsp_add.assert_not_called()

    def test_flag_off(self):
        ls = network(ports=[meta_port('10.0.0.2')], enabled=False)
        api = make_api(ls, subnet(route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        self._assert_removed(api)

    def test_subnet_deleted(self):
        ls = network(ports=[meta_port('10.0.0.2')])
        api = make_api(ls, None)
        api.sync_metadata(NETWORK_ID)
        self._assert_removed(api, route=False)

    def test_external_network(self):
        localnet = lsp('localnet', port_type=ovnconst.LSP_TYPE_LOCALNET)
        ls = network(ports=[meta_port('10.0.0.2'), localnet])
        api = make_api(ls, subnet(route=self.ROUTE))
        api.sync_metadata(NETWORK_ID)
        self._assert_removed(api)

    def test_ipv6_subnet_gets_no_port(self):
        api = make_api(network(), subnet(cidr='fd00::/64', version=6))
        api.sync_metadata(NETWORK_ID)
        api.tx_manager.transaction.assert_not_called()

    def test_disabled_network_without_port_writes_nothing(self):
        api = make_api(network(enabled=False), subnet())
        api.sync_metadata(NETWORK_ID)
        api.tx_manager.transaction.assert_not_called()


class TestNetworkFlag(object):
    def test_rest_value(self):
        ls = network(enabled=True)
        rest = NetworkMapper.row2rest(Network(ls=ls, localnet_lsp=None))
        assert rest['ovn_metadata_enabled'] is True

    def test_network_without_the_key_is_disabled(self):
        ls = network()
        del ls.external_ids[metadata.OVN_METADATA_ENABLED]
        rest = NetworkMapper.row2rest(Network(ls=ls, localnet_lsp=None))
        assert rest['ovn_metadata_enabled'] is False

    def test_not_a_boolean(self):
        with pytest.raises(RestDataError):
            NetworkMapper.validate_add_rest_input(
                {'name': 'n', 'ovn_metadata_enabled': 'yes'}
            )

    def _external_rest(self, **values):
        rest = {
            'name': 'n',
            'provider:network_type': 'flat',
            'provider:physical_network': 'phys',
        }
        rest.update(values)
        return rest

    def test_add_external_with_flag(self):
        api = make_api(network(), None)
        with pytest.raises(BadRequestError, match='physical network'):
            api.add_network(self._external_rest(ovn_metadata_enabled=True))
        api.tx_manager.transaction.assert_not_called()

    def test_default_does_not_apply_to_external_networks(self):
        api = make_api(network(), None)
        api._add_localnet_network = mock.Mock(return_value=NETWORK_ID)
        api._create_network = mock.Mock(return_value=NETWORK_ID)
        api._get_network = mock.Mock(return_value=None)
        with mock.patch(
            'neutron.api.networks.default_ovn_metadata_enabled',
            return_value=True,
        ):
            api.add_network({'name': 'n'})
            api.add_network(self._external_rest())
        assert api._create_network.call_args.args[-1] is True
        api._add_localnet_network.assert_called_once()

    def test_update_makes_enabled_network_external(self):
        api = make_api(network(enabled=True), None)
        with pytest.raises(BadRequestError, match='physical network'):
            api.update_network(self._external_rest(), NETWORK_ID)
        api.tx_manager.transaction.assert_not_called()

    def test_update_enables_and_syncs(self):
        api = make_api(network(enabled=False), None)
        api.sync_metadata = mock.Mock()
        api.get_network = mock.Mock()
        api.update_network({'ovn_metadata_enabled': True}, NETWORK_ID)
        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        assert tx.add.called
        api.sync_metadata.assert_called_once_with(NETWORK_ID)

    def test_set_metadata_enabled(self):
        api = make_api(network(enabled=False), None)
        api.sync_metadata = mock.Mock()
        api.set_metadata_enabled(NETWORK_ID, True)
        api.ovn_north.db_set.assert_called_once_with(
            ovnconst.TABLE_LS,
            NETWORK_ID,
            (ovnconst.ROW_LS_EXTERNAL_IDS, {'ovn_metadata_enabled': 'True'}),
        )
        api.sync_metadata.assert_called_once_with(NETWORK_ID)

    def test_set_metadata_enabled_refused_on_external(self):
        localnet = lsp('localnet', port_type=ovnconst.LSP_TYPE_LOCALNET)
        api = make_api(network(ports=[localnet], enabled=False), None)
        with pytest.raises(BadRequestError):
            api.set_metadata_enabled(NETWORK_ID, True)
        api.ovn_north.db_set.assert_not_called()

    def test_delete_network_with_metadata_port(self):
        api = make_api(network(ports=[meta_port('10.0.0.2')]), None)
        api.ovn_north.list_dhcp.return_value = []
        api._validate_network_not_used_by_load_balancers = mock.Mock()
        api.delete_network(NETWORK_ID)
        api.ovn_north.remove_ls.assert_called_once_with(ls_id=NETWORK_ID)

    def test_delete_network_with_vm_port_is_refused(self):
        ls = network(ports=[meta_port('10.0.0.2'), vm_port('vm', '10.0.0.3')])
        api = make_api(ls, None)
        with pytest.raises(RestDataError):
            api.delete_network(NETWORK_ID)


class TestPortsApi(object):
    def test_delete_metadata_port(self):
        api = make_api(network(), None)
        api.ovn_north.get_lsp.return_value = meta_port('10.0.0.2')
        with pytest.raises(ElementNotFoundError):
            api.delete_port(META_NAME)
        api.tx_manager.transaction.assert_not_called()

    def test_metadata_port_address_is_static(self):
        api = make_api(network(), None)
        assert api._is_port_address_value_static(ovnconst.LSP_TYPE_LOCALPORT)

    def test_router_interface_on_metadata_port(self):
        api = make_api(network(), None)
        api.ovn_north.get_lsp.return_value = meta_port('10.0.0.2')
        with pytest.raises(ElementNotFoundError):
            api._update_routing_lsp_by_port(META_NAME, 'router-id')

    def test_add_subnet_syncs_before_the_ports_get_addresses(self):
        port = vm_port('vm1', '10.0.0.2')
        ls = network(ports=[port])
        ls.other_config = {}
        new_subnet = subnet()
        api = make_api(ls, None)
        api.ovn_north.get_dhcp.side_effect = lambda **kwargs: (
            None if 'ls_id' in kwargs else new_subnet
        )
        api.ovn_north.add_dhcp_options.return_value = new_subnet
        order = mock.Mock()
        api.sync_metadata = order.sync_metadata
        api.get_update_port_addr_command = order.update_port_addr
        api.get_subnet = mock.Mock(return_value=new_subnet)
        with mock.patch('neutron.api.subnets.SubnetMapper.row2rest'):
            api.add_subnet(
                {
                    'name': 's',
                    'network_id': NETWORK_ID,
                    'cidr': '10.0.0.0/24',
                    'gateway_ip': '10.0.0.1',
                    'ip_version': 4,
                }
            )
        names = [c[0] for c in order.mock_calls]
        assert names[0] == 'sync_metadata'
        assert 'update_port_addr' in names


class TestSyncTool(object):
    def _api(self, *networks):
        api = make_api(None, None)
        by_id = {ls.uuid: ls for ls in networks}
        api.ovn_north.list_ls.return_value = list(networks)
        api.ovn_north.get_ls.side_effect = lambda ls_id: by_id[ls_id]
        api.sync_metadata = mock.Mock()
        api.set_metadata_enabled = mock.Mock()
        return api

    def test_sync_all(self):
        import ovn_metadata_sync

        api = self._api(network(ports=[meta_port('10.0.0.2')]))
        assert ovn_metadata_sync.sync(api, None, None) == 0
        api.sync_metadata.assert_called_once_with(NETWORK_ID)
        api.set_metadata_enabled.assert_not_called()

    def test_enable_all_skips_external_networks(self, capsys):
        import ovn_metadata_sync

        localnet = lsp('localnet', port_type=ovnconst.LSP_TYPE_LOCALNET)
        external = network(ports=[localnet], enabled=False)
        external.uuid = 'external'
        api = self._api(network(enabled=False), external)
        assert ovn_metadata_sync.sync(api, None, True) == 0
        api.set_metadata_enabled.assert_called_once_with(NETWORK_ID, True)
        assert 'external: skipped' in capsys.readouterr().out

    def test_explicit_external_network_fails(self, capsys):
        import ovn_metadata_sync

        localnet = lsp('localnet', port_type=ovnconst.LSP_TYPE_LOCALNET)
        api = self._api(network(ports=[localnet], enabled=False))
        api.set_metadata_enabled.side_effect = BadRequestError('physical')
        assert ovn_metadata_sync.sync(api, [NETWORK_ID], True) == 1
        assert 'failed: physical' in capsys.readouterr().err

    def test_arguments(self):
        import ovn_metadata_sync

        args = ovn_metadata_sync._parse_args(
            ['--disable', '--network', 'a', '--network', 'b']
        )
        assert (args.enable, args.disable, args.network) == (
            False,
            True,
            ['a', 'b'],
        )
        with pytest.raises(SystemExit):
            ovn_metadata_sync._parse_args(['--enable', '--disable'])


class TestNorthLookups(object):
    def test_non_ovirt_port_is_not_found(self):
        from ovndb.ovn_north import OvnNorth

        north = object.__new__(OvnNorth)
        north.idl = mock.MagicMock()
        with mock.patch(
            'ovn_connection.execute', return_value=meta_port('10.0.0.2')
        ):
            with pytest.raises(ElementNotFoundError):
                north.get_lsp(ovirt_lsp_id=META_NAME)

    def test_load_balancer_member_lookup_skips_the_metadata_port(self):
        from ovndb.lb_commands import IdlTopology

        ls = network(ports=[meta_port('10.0.0.2'), vm_port('vm', '10.0.0.3')])
        ls.uuid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        tables = {
            ovnconst.TABLE_LS: SimpleNamespace(rows={uuid.UUID(ls.uuid): ls})
        }
        topology = IdlTopology(SimpleNamespace(tables=tables))
        assert topology.port_by_address(ls.uuid, '10.0.0.2') is None
        assert topology.port_by_address(ls.uuid, '10.0.0.3') == 'vm'
