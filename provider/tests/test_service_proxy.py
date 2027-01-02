# Copyright 2027 the ovirt-provider-ovn contributors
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
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import neutron.metadata as metadata
import neutron.service_proxy as service_proxy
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
SVC_NAME = 'ovnsvc-' + NETWORK_ID
SVC_MAC = service_proxy.service_proxy_port_mac(NETWORK_ID)
META_MAC = metadata.metadata_port_mac(NETWORK_ID)


def lsp(name, addresses=(), port_type='', external_ids=None):
    return SimpleNamespace(
        uuid='uuid-' + name,
        name=name,
        type=port_type,
        addresses=list(addresses),
        dynamic_addresses=[],
        external_ids=dict(external_ids or {}),
        options={},
        tag=[],
    )


def vm_port(name, ip):
    port = lsp(
        name,
        addresses=['56:6f:00:00:00:01 dynamic'],
        external_ids={'ovirt_nic_name': name},
    )
    port.dynamic_addresses = ['56:6f:00:00:00:01 ' + ip]
    return port


def meta_port(ip):
    return lsp(
        'ovnmeta-' + NETWORK_ID,
        addresses=['{} {}'.format(META_MAC, ip)],
        port_type=ovnconst.LSP_TYPE_LOCALPORT,
        external_ids={metadata.KEY_DEVICE_OWNER: 'ovirt:metadata'},
    )


def svc_port(ip, tcp_port='9443', mtu='1442'):
    return lsp(
        SVC_NAME,
        addresses=['{} {}'.format(SVC_MAC, ip)],
        port_type=ovnconst.LSP_TYPE_LOCALPORT,
        external_ids={
            'ovirt_device_owner': 'ovirt:service-proxy',
            'ovirt_network_id': NETWORK_ID,
            'ovirt_service_proxy_cidrs': ip + '/24',
            'ovirt_service_proxy_port': tcp_port,
            'ovirt_mtu': mtu,
        },
    )


def acl(match, owner='ovirt:service-proxy', action='allow-related'):
    return SimpleNamespace(
        uuid='acl-' + match,
        direction='from-lport',
        priority=1100,
        match=match,
        action=action,
        external_ids={'ovirt_device_owner': owner} if owner else {},
    )


def network(ports=(), acls=(), enabled=True, mtu=None):
    external_ids = {NetworkMapper.OVN_NETWORK_NAME: 'net'}
    if enabled is not None:
        external_ids[service_proxy.OVN_SERVICE_PROXY_ENABLED] = str(enabled)
    if mtu:
        external_ids[NetworkMapper.OVN_MTU] = mtu
    return SimpleNamespace(
        uuid=NETWORK_ID,
        name='ovirt-net-' + NETWORK_ID,
        ports=list(ports),
        acls=list(acls),
        external_ids=external_ids,
        other_config={'subnet': '10.0.0.0/24'},
    )


def subnet(cidr='10.0.0.0/24', gateway='10.0.0.1', version=4):
    options = {SubnetMapper.OVN_GATEWAY: gateway} if gateway else {}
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
    tx = api.tx_manager.transaction.return_value.__enter__.return_value
    return [c.args[0] for c in tx.add.call_args_list]


def added_port(api):
    api.idl.lsp_add.assert_called_once()
    args, kwargs = api.idl.lsp_add.call_args
    assert args == (NETWORK_ID, SVC_NAME)
    assert kwargs.pop('may_exist') is False
    return kwargs


def added_acl(api):
    api.idl.acl_add.assert_called_once()
    return api.idl.acl_add.call_args


def removed_acls(api):
    return [
        c.args
        for c in api.idl.db_remove.call_args_list
        if c.args[:3] == (ovnconst.TABLE_LS, NETWORK_ID, 'acls')
    ]


@pytest.fixture
def tcp_port():
    with mock.patch(
        'neutron.api.service_proxy.service_proxy_port', return_value=9443
    ) as port:
        yield port


class TestContract(object):
    def test_port_columns(self):
        columns = service_proxy.port_columns(
            NETWORK_ID, SVC_MAC, '10.0.0.3', '10.0.0.0/24', 9443, 1400
        )
        assert columns == {
            'type': 'localport',
            'addresses': [SVC_MAC + ' 10.0.0.3'],
            'external_ids': {
                'ovirt_device_owner': 'ovirt:service-proxy',
                'ovirt_network_id': NETWORK_ID,
                'ovirt_service_proxy_cidrs': '10.0.0.3/24',
                'ovirt_service_proxy_port': '9443',
                'ovirt_mtu': '1400',
            },
        }

    def test_name(self):
        assert service_proxy.service_proxy_port_name(NETWORK_ID) == SVC_NAME

    def test_mac_is_stable_and_not_the_metadata_mac(self):
        assert SVC_MAC == service_proxy.service_proxy_port_mac(NETWORK_ID)
        assert SVC_MAC != META_MAC
        assert re.match(r'^02(:[0-9a-f]{2}){5}$', SVC_MAC)

    def test_acl_match(self):
        assert (
            service_proxy.acl_match('10.0.0.3', 9443)
            == 'ip4.dst == 10.0.0.3 && tcp.dst == 9443'
        )

    def test_acl_is_above_the_security_groups(self):
        from neutron import constants as neutron_constants

        assert (
            service_proxy.ACL_PRIORITY > neutron_constants.ACL_ALLOW_PRIORITY
        )

    def test_port_kinds(self):
        assert service_proxy.is_service_proxy_port(svc_port('10.0.0.3'))
        assert not service_proxy.is_service_proxy_port(meta_port('10.0.0.2'))
        assert not service_proxy.is_service_proxy_port(lsp(SVC_NAME))
        assert service_proxy.is_provider_localport(svc_port('10.0.0.3'))
        assert service_proxy.is_provider_localport(meta_port('10.0.0.2'))
        assert not service_proxy.is_provider_localport(
            vm_port('vm', '10.0.0.5')
        )


class TestSyncCreates(object):
    def test_port_and_acl(self, tcp_port):
        api = make_api(network(), subnet())
        assert api.sync_service_proxy(NETWORK_ID) is True
        columns = added_port(api)
        assert columns['type'] == 'localport'
        assert columns['addresses'] == [SVC_MAC + ' 10.0.0.2']
        assert columns['external_ids']['ovirt_service_proxy_port'] == '9443'
        args, kwargs = added_acl(api)
        assert args == (
            NETWORK_ID,
            'from-lport',
            1100,
            'ip4.dst == 10.0.0.2 && tcp.dst == 9443',
            'allow-related',
        )
        assert kwargs == {
            'ovirt_device_owner': 'ovirt:service-proxy',
            'ovirt_network_id': NETWORK_ID,
        }
        assert len(committed(api)) == 2

    def test_dhcp_options_are_not_touched(self, tcp_port):
        api = make_api(network(), subnet())
        api.sync_service_proxy(NETWORK_ID)
        tables = [c.args[0] for c in api.idl.db_set.call_args_list]
        assert ovnconst.TABLE_DHCP_Options not in tables
        api.idl.db_remove.assert_not_called()

    def test_address_other_than_the_metadata_port(self, tcp_port):
        api = make_api(network(ports=[meta_port('10.0.0.2')]), subnet())
        api.sync_service_proxy(NETWORK_ID)
        assert added_port(api)['addresses'] == [SVC_MAC + ' 10.0.0.3']

    def test_skips_vm_addresses(self, tcp_port):
        ls = network(ports=[meta_port('10.0.0.2'), vm_port('vm', '10.0.0.3')])
        api = make_api(ls, subnet())
        api.sync_service_proxy(NETWORK_ID)
        assert added_port(api)['addresses'] == [SVC_MAC + ' 10.0.0.4']

    def test_network_mtu(self, tcp_port):
        api = make_api(network(mtu='1400'), subnet())
        api.sync_service_proxy(NETWORK_ID)
        assert added_port(api)['external_ids']['ovirt_mtu'] == '1400'

    def test_no_free_address(self, tcp_port):
        ls = network(ports=[meta_port('10.0.0.2')])
        api = make_api(ls, subnet(cidr='10.0.0.0/30'))
        with pytest.raises(ConflictError):
            api.sync_service_proxy(NETWORK_ID)


class TestSyncUpdates(object):
    MATCH = 'ip4.dst == 10.0.0.3 && tcp.dst == 9443'

    def test_in_sync_writes_nothing(self, tcp_port):
        ls = network(
            ports=[meta_port('10.0.0.2'), svc_port('10.0.0.3')],
            acls=[acl(self.MATCH)],
        )
        api = make_api(ls, subnet())
        assert api.sync_service_proxy(NETWORK_ID) is False
        api.tx_manager.transaction.assert_not_called()

    def test_changed_tcp_port(self, tcp_port):
        tcp_port.return_value = 8443
        ls = network(
            ports=[meta_port('10.0.0.2'), svc_port('10.0.0.3')],
            acls=[acl(self.MATCH)],
        )
        api = make_api(ls, subnet())
        api.sync_service_proxy(NETWORK_ID)
        table, row, *columns = api.idl.db_set.call_args_list[0].args
        assert (table, row) == (ovnconst.TABLE_LSP, 'uuid-' + SVC_NAME)
        external_ids = dict(columns)['external_ids']
        assert external_ids['ovirt_service_proxy_port'] == '8443'
        assert removed_acls(api) == [
            (ovnconst.TABLE_LS, NETWORK_ID, 'acls', 'acl-' + self.MATCH)
        ]
        assert added_acl(api).args[3] == (
            'ip4.dst == 10.0.0.3 && tcp.dst == 8443'
        )

    def test_address_taken_by_the_new_gateway_moves(self, tcp_port):
        ls = network(ports=[svc_port('10.0.0.3')], acls=[acl(self.MATCH)])
        api = make_api(ls, subnet(gateway='10.0.0.3'))
        api.sync_service_proxy(NETWORK_ID)
        table, row, *columns = api.idl.db_set.call_args_list[0].args
        assert dict(columns)['addresses'] == [SVC_MAC + ' 10.0.0.2']
        assert added_acl(api).args[3] == (
            'ip4.dst == 10.0.0.2 && tcp.dst == 9443'
        )

    def test_changed_acl_is_replaced(self, tcp_port):
        ls = network(
            ports=[svc_port('10.0.0.3')],
            acls=[acl(self.MATCH, action='allow')],
        )
        api = make_api(ls, subnet())
        api.sync_service_proxy(NETWORK_ID)
        assert len(removed_acls(api)) == 1
        assert added_acl(api).args[4] == 'allow-related'

    def test_other_acls_of_the_switch_are_kept(self, tcp_port):
        ls = network(
            ports=[svc_port('10.0.0.3')],
            acls=[acl(self.MATCH), acl('ip4', owner=None)],
        )
        api = make_api(ls, subnet())
        assert api.sync_service_proxy(NETWORK_ID) is False


class TestSyncRemoves(object):
    MATCH = 'ip4.dst == 10.0.0.3 && tcp.dst == 9443'

    def _assert_removed(self, api):
        api.idl.lsp_del.assert_called_once_with('uuid-' + SVC_NAME)
        assert removed_acls(api) == [
            (ovnconst.TABLE_LS, NETWORK_ID, 'acls', 'acl-' + self.MATCH)
        ]
        api.idl.lsp_add.assert_not_called()
        api.idl.acl_add.assert_not_called()

    def _ls(self, enabled=True, extra=()):
        return network(
            ports=[svc_port('10.0.0.3'), *extra],
            acls=[acl(self.MATCH)],
            enabled=enabled,
        )

    def test_flag_off(self, tcp_port):
        api = make_api(self._ls(enabled=False), subnet())
        api.sync_service_proxy(NETWORK_ID)
        self._assert_removed(api)

    def test_subnet_deleted(self, tcp_port):
        api = make_api(self._ls(), None)
        api.sync_service_proxy(NETWORK_ID)
        self._assert_removed(api)

    def test_external_network(self, tcp_port):
        localnet = lsp('localnet', port_type=ovnconst.LSP_TYPE_LOCALNET)
        api = make_api(self._ls(extra=[localnet]), subnet())
        api.sync_service_proxy(NETWORK_ID)
        self._assert_removed(api)

    def test_ipv6_subnet_gets_nothing(self, tcp_port):
        api = make_api(network(), subnet(cidr='fd00::/64', version=6))
        assert api.sync_service_proxy(NETWORK_ID) is False
        api.tx_manager.transaction.assert_not_called()

    def test_network_without_the_flag_writes_nothing(self, tcp_port):
        api = make_api(network(enabled=None), subnet())
        assert api.sync_service_proxy(NETWORK_ID) is False
        api.tx_manager.transaction.assert_not_called()
        tcp_port.assert_not_called()


class TestNetworkFlag(object):
    def _rest(self, ls):
        return NetworkMapper.row2rest(Network(ls=ls, localnet_lsp=None))

    def test_rest_values(self):
        rest = self._rest(network(ports=[svc_port('10.0.0.3', '8443')]))
        assert rest['ovn_service_proxy_enabled'] is True
        assert rest['ovn_service_proxy_ip'] == '10.0.0.3'
        assert rest['ovn_service_proxy_port'] == 8443

    def test_without_a_port_the_values_are_null(self):
        rest = self._rest(network())
        assert rest['ovn_service_proxy_enabled'] is True
        assert rest['ovn_service_proxy_ip'] is None
        assert rest['ovn_service_proxy_port'] is None

    def test_network_without_the_key_is_disabled(self):
        rest = self._rest(network(enabled=None))
        assert rest['ovn_service_proxy_enabled'] is False
        assert rest['ovn_service_proxy_ip'] is None

    def test_not_a_boolean(self):
        with pytest.raises(RestDataError):
            NetworkMapper.validate_add_rest_input(
                {'name': 'n', 'ovn_service_proxy_enabled': 'yes'}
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
            api.add_network(
                self._external_rest(ovn_service_proxy_enabled=True)
            )
        api.tx_manager.transaction.assert_not_called()

    def _created_external_ids(self, rest):
        api = make_api(network(), None)
        api._get_network = mock.Mock(return_value=None)
        with mock.patch(
            'neutron.api.networks.default_ovn_metadata_enabled',
            return_value=False,
        ):
            api.add_network(rest)
        return api.ovn_north.add_ls.call_args.kwargs['external_ids']

    def test_add_stores_the_flag_when_given(self):
        ids = self._created_external_ids(
            {'name': 'n', 'ovn_service_proxy_enabled': True}
        )
        assert ids['ovn_service_proxy_enabled'] == 'True'

    def test_add_without_the_flag_stores_nothing(self):
        ids = self._created_external_ids({'name': 'n'})
        assert 'ovn_service_proxy_enabled' not in ids

    def test_update_makes_enabled_network_external(self):
        api = make_api(network(enabled=True), None)
        with pytest.raises(BadRequestError, match='service proxy'):
            api.update_network(self._external_rest(), NETWORK_ID)
        api.tx_manager.transaction.assert_not_called()

    def test_update_enables_and_syncs_after_metadata(self):
        api = make_api(network(enabled=False), None)
        order = mock.Mock()
        api.sync_metadata = order.sync_metadata
        api.sync_service_proxy = order.sync_service_proxy
        api.get_network = mock.Mock()
        api.update_network({'ovn_service_proxy_enabled': True}, NETWORK_ID)
        tx = api.tx_manager.transaction.return_value.__enter__.return_value
        assert tx.add.called
        assert [c[0] for c in order.mock_calls] == [
            'sync_metadata',
            'sync_service_proxy',
        ]
        order.sync_service_proxy.assert_called_once_with(NETWORK_ID)


class TestPortsApi(object):
    def test_delete_service_proxy_port(self):
        api = make_api(network(), None)
        api.ovn_north.get_lsp.return_value = svc_port('10.0.0.3')
        with pytest.raises(ElementNotFoundError):
            api.delete_port(SVC_NAME)
        api.tx_manager.transaction.assert_not_called()

    def test_router_interface_on_service_proxy_port(self):
        api = make_api(network(), None)
        api.ovn_north.get_lsp.return_value = svc_port('10.0.0.3')
        with pytest.raises(ElementNotFoundError):
            api._update_routing_lsp_by_port(SVC_NAME, 'router-id', mock.Mock())

    def test_delete_network_with_service_proxy_port(self):
        ls = network(ports=[meta_port('10.0.0.2'), svc_port('10.0.0.3')])
        api = make_api(ls, None)
        api.ovn_north.list_dhcp.return_value = []
        api._validate_network_not_used_by_load_balancers = mock.Mock()
        api.delete_network(NETWORK_ID)
        api.ovn_north.remove_ls.assert_called_once_with(ls_id=NETWORK_ID)

    def test_subnet_operations_sync_after_metadata(self):
        port = vm_port('vm1', '10.0.0.5')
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
        api.sync_service_proxy = order.sync_service_proxy
        api._attach_port_to_subnet = order.update_port_addr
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
        assert names[:3] == [
            'sync_metadata',
            'sync_service_proxy',
            'update_port_addr',
        ]


class TestSyncAll(object):
    def test_only_networks_with_the_flag_the_port_or_the_acl(self):
        plain = network(enabled=None)
        plain.uuid = 'plain'
        flagged = network()
        flagged.uuid = 'flagged'
        leftover = network(enabled=None, acls=[acl('x')])
        leftover.uuid = 'leftover'
        api = make_api(None, None)
        api.ovn_north.list_ls.return_value = [plain, flagged, leftover]
        api.sync_service_proxy = mock.Mock(side_effect=[True, False])
        assert api.sync_service_proxies() == (['flagged'], [])
        assert [c.args[0] for c in api.sync_service_proxy.call_args_list] == [
            'flagged',
            'leftover',
        ]

    def test_a_failed_network_does_not_stop_the_others(self):
        first = network()
        first.uuid = 'first'
        second = network()
        second.uuid = 'second'
        api = make_api(None, None)
        api.ovn_north.list_ls.return_value = [first, second]
        error = ConflictError('no free address')
        api.sync_service_proxy = mock.Mock(side_effect=[error, True])
        assert api.sync_service_proxies() == (
            ['second'],
            [('first', error)],
        )


class TestConfig(object):
    @pytest.mark.parametrize('value', [1, 9443, 65535])
    def test_valid(self, value):
        from ovirt_provider_config_common import service_proxy_port

        with mock.patch(
            'ovirt_provider_config.getint', return_value=value
        ) as getint:
            assert service_proxy_port() == value
        assert getint.call_args.args == (
            'NETWORK',
            'ovn-service-proxy-port',
            9443,
        )

    @pytest.mark.parametrize('value', [0, -1, 65536])
    def test_invalid(self, value):
        from ovirt_provider_config_common import service_proxy_port

        with mock.patch('ovirt_provider_config.getint', return_value=value):
            with pytest.raises(ValueError, match='ovn-service-proxy-port'):
                service_proxy_port()
