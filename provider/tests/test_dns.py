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
"""
The dns-integration extension (docs/specs/dns.md): the pure contract in
neutron.dns and the NB rows written by neutron.api.dns.DnsApi, with the
API built on MagicMock idl, ovn_north and tx_manager.
"""

from __future__ import absolute_import

from contextlib import ExitStack
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

import pytest

import constants as ovnconst
import neutron.dns as dns
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from neutron.api.extensions import ExtensionsApi
from neutron.mappers.base import RestDataError
from neutron.mappers.networks import Network
from neutron.mappers.networks import NetworkMapper
from neutron.mappers.ports import NetworkPort
from neutron.mappers.ports import PortMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.neutron_api import NeutronApi
from ovndb.lb_render import OVN_LB_ID

NETWORK_ID = '55555555-5555-5555-5555-555555555555'
SUBNET_ID = '66666666-6666-6666-6666-666666666666'
DOMAIN = 'example.org.'

DNS_SWITCHES = (
    'neutron.api.dns.dns_enabled',
    'neutron.api.extensions.dns_enabled',
    'neutron.mappers.networks.dns_enabled',
    'neutron.mappers.ports.dns_enabled',
)


@pytest.fixture
def dns_on():
    with ExitStack() as stack:
        for target in DNS_SWITCHES:
            stack.enter_context(mock.patch(target, return_value=True))
        stack.enter_context(
            mock.patch('neutron.api.dns.dns_meter_rate', return_value=1000)
        )
        yield


@pytest.fixture
def dns_off():
    with ExitStack() as stack:
        for target in DNS_SWITCHES:
            stack.enter_context(mock.patch(target, return_value=False))
        stack.enter_context(
            mock.patch('neutron.api.dns.dns_meter_rate', return_value=1000)
        )
        yield


def vm_port(name, ip, dns_name=None):
    external_ids = {PortMapper.OVN_NIC_NAME: name}
    if dns_name is not None:
        external_ids[dns.LSP_NAME] = dns_name
    return SimpleNamespace(
        uuid='uuid-' + name,
        name=name,
        type='',
        addresses=['56:6f:00:00:00:01 ' + ip],
        dynamic_addresses=[],
        external_ids=external_ids,
        options={},
        enabled=[],
        up=[True],
        port_security=[],
        tag=[],
    )


def owned(uuid, **columns):
    return SimpleNamespace(
        uuid=uuid, external_ids=dns.owner_ids(NETWORK_ID), **columns
    )


def network(ports=(), domain=DOMAIN, dns_records=(), copp=()):
    external_ids = {NetworkMapper.OVN_NETWORK_NAME: 'net'}
    if domain:
        external_ids[dns.LS_DOMAIN] = domain
    return SimpleNamespace(
        uuid=NETWORK_ID,
        name='ovirt-net-' + NETWORK_ID,
        ports=list(ports),
        external_ids=external_ids,
        other_config={},
        dns_records=list(dns_records),
        copp=list(copp),
    )


def subnet(version=4, options=None, marked=False):
    external_ids = {
        SubnetMapper.OVN_NETWORK_ID: NETWORK_ID,
        SubnetMapper.OVN_IP_VERSION: str(version),
    }
    if marked:
        external_ids[dns.DHCP_DOMAIN_MARK] = DOMAIN
    return SimpleNamespace(
        uuid=SUBNET_ID,
        cidr='10.0.0.0/24',
        options=dict(options or {}),
        external_ids=external_ids,
    )


def meter(rate=1000, fair=(True,)):
    return SimpleNamespace(
        uuid='meter-1',
        name=dns.METER_NAME,
        fair=list(fair),
        bands=[SimpleNamespace(uuid='band-1', rate=rate)],
    )


def table(columns, rows=()):
    return SimpleNamespace(
        columns=dict.fromkeys(columns),
        rows={row.uuid: row for row in rows},
    )


def make_api(
    ls,
    dhcp=None,
    dns_rows=(),
    copp_rows=(),
    meters=(),
    dns_columns=('external_ids', 'records'),
):
    api = object.__new__(NeutronApi)
    api.idl = mock.MagicMock()
    api.idl.tables = {
        'DNS': table(dns_columns, dns_rows),
        'Copp': table(('external_ids', 'meters', 'name'), copp_rows),
        'Meter': table(('name', 'unit', 'bands', 'fair'), meters),
    }
    api.ovn_north = mock.MagicMock()
    api.tx_manager = mock.MagicMock()
    api.security_group_support = False
    api.ovn_north.get_ls.return_value = ls
    api.ovn_north.list_ls.return_value = [ls]
    api.ovn_north.get_dhcp.return_value = dhcp
    return api


def committed(api):
    """The commands added to the transactions of the sync."""
    tx = api.tx_manager.transaction.return_value.__enter__.return_value
    return [c.args[0] for c in tx.add.call_args_list]


RECORDS = {
    'vm1': '10.0.0.5',
    'vm1.example.org': '10.0.0.5',
    '5.0.0.10.in-addr.arpa': 'vm1.example.org',
}


class TestValidation(object):
    @pytest.mark.parametrize(
        'value,expected',
        [
            ('', ''),
            ('example.org.', 'example.org.'),
            ('Example.ORG.', 'example.org.'),
        ],
    )
    def test_valid_domain(self, value, expected):
        assert dns.validate_dns_domain(value) == expected

    @pytest.mark.parametrize(
        'value',
        ['example.org', 'a..org.', '-a.org.', 'a.123.', 'a_b.org.', 5],
    )
    def test_invalid_domain(self, value):
        with pytest.raises(dns.DnsValueError):
            dns.validate_dns_domain(value)

    def test_domain_leaves_room_for_a_name(self):
        long_domain = '.'.join(['a' * 63] * 3) + '.' + 'b' * 61 + '.'
        with pytest.raises(dns.DnsValueError, match='sub-domain'):
            dns.validate_dns_domain(long_domain)

    @pytest.mark.parametrize(
        'value,expected',
        [('', ''), ('VM1', 'vm1'), ('vm1.example.org.', 'vm1.example.org.')],
    )
    def test_valid_name(self, value, expected):
        assert dns.validate_dns_name_format(value) == expected

    @pytest.mark.parametrize('value', ['vm_1', 'vm1-', 'a..b', None])
    def test_invalid_name(self, value):
        with pytest.raises(dns.DnsValueError):
            dns.validate_dns_name_format(value)

    def test_fqdn_name_must_be_in_the_domain(self):
        dns.validate_dns_name_for_domain('vm1.example.org.', DOMAIN)
        dns.validate_dns_name_for_domain('vm1', DOMAIN)
        dns.validate_dns_name_for_domain('vm1.other.org.', '')
        with pytest.raises(dns.DnsValueError, match='dns_domain'):
            dns.validate_dns_name_for_domain('vm1.other.org.', DOMAIN)
        with pytest.raises(dns.DnsValueError, match='dns_domain'):
            dns.validate_dns_name_for_domain('example.org.', DOMAIN)


class TestContract(object):
    def test_assignment_with_domain(self):
        assert dns.assignment('vm1', DOMAIN, ['10.0.0.5']) == [
            {
                'hostname': 'vm1',
                'ip_address': '10.0.0.5',
                'fqdn': 'vm1.example.org.',
            }
        ]

    def test_assignment_of_a_fqdn_name(self):
        assert dns.assignment('vm1.example.org.', DOMAIN, ['10.0.0.5'])[0][
            'hostname'
        ] == ('vm1')

    def test_assignment_without_name_and_domain(self):
        assert dns.assignment('', '', ['10.0.0.5', 'fd00::5']) == [
            {
                'hostname': 'host-10-0-0-5',
                'ip_address': '10.0.0.5',
                'fqdn': 'host-10-0-0-5.openstacklocal.',
            },
            {
                'hostname': 'host-fd00--5',
                'ip_address': 'fd00::5',
                'fqdn': 'host-fd00--5.openstacklocal.',
            },
        ]

    def test_records(self):
        assert dns.records(DOMAIN, [('vm1', ['10.0.0.5'])]) == RECORDS

    def test_no_records_without_domain_name_or_address(self):
        assert dns.records('', [('vm1', ['10.0.0.5'])]) == {}
        assert dns.records(DOMAIN, [('', ['10.0.0.5']), ('vm2', [])]) == {}

    def test_a_shared_name_answers_with_all_addresses(self):
        records = dns.records(
            DOMAIN,
            [('web', ['10.0.0.10']), ('web.example.org.', ['10.0.0.9'])],
        )
        assert records['web'] == '10.0.0.9 10.0.0.10'
        assert records['web.example.org'] == '10.0.0.9 10.0.0.10'
        assert records['9.0.0.10.in-addr.arpa'] == 'web.example.org'

    def test_ipv6_ptr(self):
        records = dns.records(DOMAIN, [('vm6', ['fd00::5'])])
        assert records['vm6'] == 'fd00::5'
        ptr = [k for k in records if k.endswith('.ip6.arpa')]
        assert ptr == ['5.' + '0.' * 29 + 'd.f.ip6.arpa']
        assert records[ptr[0]] == 'vm6.example.org'

    def test_dhcp_value(self):
        assert dns.dhcp_domain_value(DOMAIN) == '"example.org"'


class TestSync(object):
    def test_nothing_while_the_option_is_off(self, dns_off):
        api = make_api(network([vm_port('p1', '10.0.0.5', 'vm1')]))
        assert api.sync_dns(NETWORK_ID) is False
        api.tx_manager.transaction.assert_not_called()

    def test_creates_the_rows(self, dns_on):
        ls = network([vm_port('p1', '10.0.0.5', 'vm1')])
        api = make_api(ls, subnet())
        with mock.patch.object(
            NeutronApi, '_wait_for_pending_dynamic_addresses', lambda s, n: n
        ):
            assert api.sync_dns(NETWORK_ID) is True
        commands = committed(api)
        api.idl.db_create.assert_any_call(
            'DNS',
            external_ids=dns.owner_ids(NETWORK_ID),
            records=RECORDS,
        )
        api.idl.db_add.assert_called_once_with(
            ovnconst.TABLE_LS,
            NETWORK_ID,
            'dns_records',
            api.idl.db_create.return_value,
        )
        api.idl.db_set.assert_any_call(
            ovnconst.TABLE_DHCP_Options,
            SUBNET_ID,
            ('options', {'domain_name': '"example.org"'}),
            ('external_ids', {dns.DHCP_DOMAIN_MARK: DOMAIN}),
        )
        api.idl.meter_add.assert_called_once_with(
            'ovirt-dns',
            'pktps',
            rate=1000,
            fair=True,
            action='drop',
            may_exist=True,
            external_ids={dns.KEY_OWNER: dns.OWNER_DNS},
        )
        api.idl.db_create.assert_any_call(
            'Copp',
            meters={'dns': 'ovirt-dns'},
            external_ids=dns.owner_ids(NETWORK_ID),
            name='ovirt-dns-' + NETWORK_ID,
        )
        assert api.idl.db_add.return_value in commands
        assert api.idl.meter_add.return_value in commands

    def test_ipv6_subnet_gets_the_search_list(self, dns_on):
        api = make_api(network([]), subnet(version=6))
        api.sync_dns(NETWORK_ID)
        api.idl.db_set.assert_any_call(
            ovnconst.TABLE_DHCP_Options,
            SUBNET_ID,
            ('options', {'domain_search': '"example.org"'}),
            ('external_ids', {dns.DHCP_DOMAIN_MARK: DOMAIN}),
        )

    def test_in_sync_commits_nothing(self, dns_on):
        row = owned('dns-1', records=dict(RECORDS))
        copp = owned('copp-1', meters={'dns': 'ovirt-dns'})
        ls = network(
            [vm_port('p1', '10.0.0.5', 'vm1')], dns_records=[row], copp=[copp]
        )
        dhcp = subnet(options={'domain_name': '"example.org"'}, marked=True)
        api = make_api(ls, dhcp, [row], [copp], [meter()])
        assert api.sync_dns(NETWORK_ID) is False
        api.tx_manager.transaction.assert_not_called()

    def test_updates_changed_records_and_rate(self, dns_on):
        row = owned('dns-1', records={'old': '10.0.0.9'})
        copp = owned('copp-1', meters={'dns': 'ovirt-dns'})
        ls = network(
            [vm_port('p1', '10.0.0.5', 'vm1')], dns_records=[row], copp=[copp]
        )
        dhcp = subnet(options={'domain_name': '"example.org"'}, marked=True)
        api = make_api(ls, dhcp, [row], [copp], [meter(rate=50, fair=())])
        assert api.sync_dns(NETWORK_ID) is True
        api.idl.dns_set_records.assert_called_once_with('dns-1', **RECORDS)
        api.idl.db_set.assert_any_call('Meter_Band', 'band-1', ('rate', 1000))
        api.idl.db_set.assert_any_call('Meter', 'meter-1', ('fair', True))
        api.idl.db_create.assert_not_called()
        api.idl.meter_add.assert_not_called()

    def test_ovn_owned_where_the_schema_has_options(self, dns_on):
        ls = network([vm_port('p1', '10.0.0.5', 'vm1')])
        api = make_api(ls, dns_columns=('external_ids', 'records', 'options'))
        api.sync_dns(NETWORK_ID)
        api.idl.db_create.assert_any_call(
            'DNS',
            external_ids=dns.owner_ids(NETWORK_ID),
            records=RECORDS,
            options={'ovn-owned': 'true'},
        )

    def test_removing_the_domain_removes_the_rows(self, dns_on):
        row = owned('dns-1', records=dict(RECORDS))
        copp = owned('copp-1', meters={'dns': 'ovirt-dns'})
        ls = network(
            [vm_port('p1', '10.0.0.5', 'vm1')],
            domain='',
            dns_records=[row],
            copp=[copp],
        )
        dhcp = subnet(options={'domain_name': '"example.org"'}, marked=True)
        api = make_api(ls, dhcp, [row], [copp], [meter()])
        assert api.sync_dns(NETWORK_ID) is True
        api.idl.db_remove.assert_any_call(
            ovnconst.TABLE_LS, NETWORK_ID, 'dns_records', 'dns-1'
        )
        api.idl.db_destroy.assert_any_call('DNS', 'dns-1')
        api.idl.db_remove.assert_any_call(
            ovnconst.TABLE_DHCP_Options,
            SUBNET_ID,
            'external_ids',
            dns.DHCP_DOMAIN_MARK,
        )
        api.idl.db_remove.assert_any_call(
            ovnconst.TABLE_DHCP_Options, SUBNET_ID, 'options', 'domain_name'
        )
        api.idl.db_clear.assert_called_once_with(
            ovnconst.TABLE_LS, NETWORK_ID, 'copp'
        )
        api.idl.db_destroy.assert_any_call('Copp', 'copp-1')

    @pytest.mark.parametrize('domain', ['', DOMAIN])
    def test_a_domain_option_of_another_writer_stays(self, dns_on, domain):
        dhcp = subnet(options={'domain_name': '"corp.example"'})
        api = make_api(network([], domain=domain), dhcp)
        api.sync_dns(NETWORK_ID)
        api.idl.db_remove.assert_not_called()
        for call in api.idl.db_set.call_args_list:
            assert call.args[0] != ovnconst.TABLE_DHCP_Options

    def test_a_foreign_copp_stays(self, dns_on):
        foreign = SimpleNamespace(
            uuid='copp-x', meters={'arp': 'm'}, external_ids={}
        )
        ls = network([vm_port('p1', '10.0.0.5', 'vm1')], copp=[foreign])
        api = make_api(ls)
        api.sync_dns(NETWORK_ID)
        api.idl.meter_add.assert_not_called()
        for call in api.idl.db_create.call_args_list:
            assert call.args[0] != 'Copp'
        api.idl.db_clear.assert_not_called()

    def test_no_copp_with_rate_zero(self, dns_on):
        ls = network([vm_port('p1', '10.0.0.5', 'vm1')])
        api = make_api(ls)
        with mock.patch('neutron.api.dns.dns_meter_rate', return_value=0):
            api.sync_dns(NETWORK_ID)
        api.idl.meter_add.assert_not_called()
        assert [c.args[0] for c in api.idl.db_create.call_args_list] == ['DNS']

    def test_only_ovirt_ports_with_a_name(self, dns_on):
        router = vm_port('r1', '10.0.0.1', 'gw')
        del router.external_ids[PortMapper.OVN_NIC_NAME]
        ls = network(
            [
                vm_port('p1', '10.0.0.5', 'vm1'),
                vm_port('p2', '10.0.0.6'),
                router,
            ]
        )
        api = make_api(ls)
        api.sync_dns(NETWORK_ID)
        api.idl.db_create.assert_any_call(
            'DNS',
            external_ids=dns.owner_ids(NETWORK_ID),
            records=RECORDS,
        )

    def test_startup_with_the_option_off_removes_everything(self, dns_off):
        row = owned('dns-1', records=dict(RECORDS))
        copp = owned('copp-1', meters={'dns': 'ovirt-dns'})
        ls = network(
            [vm_port('p1', '10.0.0.5', 'vm1')], dns_records=[row], copp=[copp]
        )
        dhcp = subnet(options={'domain_name': '"example.org"'}, marked=True)
        api = make_api(ls, dhcp, [row], [copp], [meter()])
        api.idl.tables['Copp'].rows.clear()
        assert api.sync_dns_all() == [NETWORK_ID]
        api.idl.db_destroy.assert_any_call('DNS', 'dns-1')
        api.idl.db_destroy.assert_any_call('Copp', 'copp-1')
        api.idl.meter_del.assert_called_once_with('meter-1')

    def test_startup_removes_rows_of_deleted_networks(self, dns_on):
        orphan = SimpleNamespace(
            uuid='dns-9',
            records={},
            external_ids=dns.owner_ids('77777777-7777-7777-7777-777777777777'),
        )
        api = make_api(network([], domain=''), dns_rows=[orphan])
        api.sync_dns_all()
        api.idl.db_destroy.assert_called_once_with('DNS', 'dns-9')

    def test_network_delete_removes_the_rows(self, dns_on):
        row = owned('dns-1', records=dict(RECORDS))
        copp = owned('copp-1', meters={'dns': 'ovirt-dns'})
        api = make_api(network([]), dns_rows=[row], copp_rows=[copp])
        assert (
            api.dns_cleanup_commands(network([]))
            == [api.idl.db_destroy.return_value] * 2
        )
        api.idl.db_destroy.assert_any_call('DNS', 'dns-1')
        api.idl.db_destroy.assert_any_call('Copp', 'copp-1')


class TestRest(object):
    def test_extension_only_when_enabled(self, dns_off):
        aliases = [e['alias'] for e in ExtensionsApi.list_extensions()]
        assert 'dns-integration' not in aliases
        with mock.patch(
            'neutron.api.extensions.dns_enabled', return_value=True
        ):
            aliases = [e['alias'] for e in ExtensionsApi.list_extensions()]
            ExtensionsApi.get_extension('dns-integration')
        assert 'dns-integration' in aliases

    def test_network_attribute_ignored_when_disabled(self, dns_off):
        assert NetworkMapper.dns_domain_from_rest({'dns_domain': 'x'}) is None
        rest = NetworkMapper.row2rest(Network(ls=network(), localnet_lsp=None))
        assert 'dns_domain' not in rest

    def test_network_attribute(self, dns_on):
        assert NetworkMapper.dns_domain_from_rest({}) is None
        assert NetworkMapper.dns_domain_from_rest({'dns_domain': None}) == ''
        assert (
            NetworkMapper.dns_domain_from_rest({'dns_domain': 'A.org.'})
            == 'a.org.'
        )
        with pytest.raises(RestDataError, match='dns_domain'):
            NetworkMapper.dns_domain_from_rest({'dns_domain': 'a.org'})
        rest = NetworkMapper.row2rest(Network(ls=network(), localnet_lsp=None))
        assert rest['dns_domain'] == DOMAIN
        rest = NetworkMapper.row2rest(
            Network(ls=network(domain=''), localnet_lsp=None)
        )
        assert rest['dns_domain'] == ''

    def test_port_attributes(self, dns_on):
        with pytest.raises(RestDataError, match='dns_name'):
            PortMapper.dns_name_from_rest({'dns_name': 'vm_1'})
        assert PortMapper.dns_name_from_rest({'dns_name': 'VM1'}) == 'vm1'
        port = vm_port('p1', '10.0.0.5', 'vm1')
        rest = PortMapper.row2rest(
            NetworkPort(lsp=port, ls=network(), dhcp_options=None, lrp=None)
        )
        assert rest['dns_name'] == 'vm1'
        assert rest['dns_assignment'] == [
            {
                'hostname': 'vm1',
                'ip_address': '10.0.0.5',
                'fqdn': 'vm1.example.org.',
            }
        ]

    def test_port_attributes_hidden_when_disabled(self, dns_off):
        port = vm_port('p1', '10.0.0.5', 'vm1')
        rest = PortMapper.row2rest(
            NetworkPort(lsp=port, ls=network(), dhcp_options=None, lrp=None)
        )
        assert 'dns_name' not in rest
        assert 'dns_assignment' not in rest
        assert PortMapper.dns_name_from_rest({'dns_name': 'vm_1'}) is None

    def test_port_fqdn_outside_the_network_domain(self, dns_on):
        api = make_api(network())
        with pytest.raises(BadRequestError, match='dns_domain'):
            api._validate_dns_name(NETWORK_ID, 'vm1.other.org.')
        api._validate_dns_name(NETWORK_ID, 'vm1.example.org.')

    def test_clearing_the_network_domain(self, dns_on):
        ls = network()
        api = make_api(ls)
        tx = mock.MagicMock()
        api._update_network_data(NETWORK_ID, None, None, None, tx, None, None)
        api.idl.db_remove.assert_not_called()
        tx.reset_mock()
        api._update_network_data(
            NETWORK_ID, None, None, None, tx, dns_domain=''
        )
        api.idl.db_remove.assert_called_once_with(
            ovnconst.TABLE_LS, NETWORK_ID, 'external_ids', dns.LS_DOMAIN
        )
        added = [c.args[0] for c in tx.add.call_args_list]
        assert added[-1] is api.idl.db_remove.return_value, (
            'the db_set of the whole external_ids map must come first, or '
            'it puts the removed key back'
        )
        assert len(added) == 2


def vip_port(dns_name=None):
    """A VIP port the provider created for a load balancer."""
    port = vm_port('ovirtlb-vip-1', '10.0.0.7', dns_name)
    port.external_ids[OVN_LB_ID] = 'lb-1'
    port.addresses = ['56:6f:00:00:00:07 10.0.0.7', 'unknown']
    return port


def update_port(port, rest_data):
    """
    NeutronApi.update_port() with the body of a PUT of port, with the steps
    around the transaction mocked; returns the api and the mocks of
    _update_port_values and sync_dns.
    """
    api = make_api(network([port]))
    api.ovn_north.get_lsp.return_value = port
    with mock.patch.object(
        api, '_get_validated_port_network_id', return_value=NETWORK_ID
    ), mock.patch.object(
        api, '_allocation_lock', return_value=nullcontext()
    ), mock.patch.object(
        api, '_update_port_values'
    ) as values, mock.patch.object(
        api, 'update_port_security'
    ), mock.patch.object(
        api, '_update_port_security_groups'
    ), mock.patch.object(
        api, '_wait_for_dynamic_address'
    ), mock.patch.object(
        api, 'get_port'
    ), mock.patch.object(
        api, 'sync_dns'
    ) as sync:
        api.update_port(rest_data, port.name)
    return api, values, sync


class TestClientContracts(object):
    """
    Behavior that clients rely on: the engine updates ports without
    dns_name, ovirt-k8s-service names the VIP ports of its load balancers.
    """

    def test_a_request_without_dns_name_has_none(self, dns_on):
        assert PortMapper.dns_name_from_rest({'name': 'nic1'}) is None

    def test_port_update_without_dns_name_keeps_the_name(self, dns_on):
        api, values, sync = update_port(
            vm_port('p1', '10.0.0.5', 'vm1'), {'name': 'nic2'}
        )
        assert values.call_args.kwargs['dns_name'] is None
        api.idl.db_remove.assert_not_called()
        sync.assert_not_called()

    def test_vip_port_takes_a_dns_name(self, dns_on):
        api, values, sync = update_port(vip_port(), {'dns_name': 'web'})
        assert values.call_args.kwargs['dns_name'] == 'web'
        sync.assert_called_once_with(NETWORK_ID)

    def test_vip_port_addresses_stay_refused(self, dns_on):
        with pytest.raises(ConflictError, match='used by a load balancer'):
            update_port(
                vip_port(), {'fixed_ips': [{'ip_address': '10.0.0.8'}]}
            )

    def test_named_vip_port_gets_records(self, dns_on):
        api = make_api(network([vip_port('web')]))
        api.sync_dns(NETWORK_ID)
        api.idl.db_create.assert_any_call(
            'DNS',
            external_ids=dns.owner_ids(NETWORK_ID),
            records={
                'web': '10.0.0.7',
                'web.example.org': '10.0.0.7',
                '7.0.0.10.in-addr.arpa': 'web.example.org',
            },
        )
