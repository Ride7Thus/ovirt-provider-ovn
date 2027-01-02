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
Compatibility with the OpenStack CLI (python-openstackclient and
python-octaviaclient): the commands users and scripts run against Neutron and
Octavia, written as on a shell, with their output read back as JSON.

The CLI finds the provider through the Keystone v2 catalog of the cloud
"ovirt" in ansible/clouds.yml, or in the file named by OS_CLIENT_CONFIG_FILE.
The catalog must point at addresses the test host reaches, including the
load balancer port.

A known difference from Neutron is marked xfail(strict=True) and described in
BACKLOG.md; a fix makes it pass, and the mark has to go.
"""

import json
import os
import shlex
import subprocess
import sys
import uuid

import pytest

pytest.importorskip('openstackclient')
pytest.importorskip('octaviaclient')

CLOUDS_FILE = os.environ.get(
    'OS_CLIENT_CONFIG_FILE',
    os.path.join(os.path.dirname(__file__), 'ansible', 'clouds.yml'),
)
CLOUD = os.environ.get('OS_CLOUD', 'ovirt')


class CliError(Exception):
    def __init__(self, command, result):
        super(CliError, self).__init__(
            'openstack {} failed ({}): {}'.format(
                command, result.returncode, result.stderr.strip()
            )
        )
        self.stderr = result.stderr


def osc(command, output=True):
    """
    Run "openstack <command>". With output, add -f json and return the parsed
    output.
    """
    args = [sys.executable, '-m', 'openstackclient.shell', '--os-cloud', CLOUD]
    args += shlex.split(command)
    if output:
        args += ['-f', 'json']
    env = dict(os.environ, OS_CLIENT_CONFIG_FILE=CLOUDS_FILE)
    result = subprocess.run(
        args, capture_output=True, text=True, env=env, timeout=300
    )
    if result.returncode:
        raise CliError(command, result)
    return json.loads(result.stdout) if output else result.stdout


def osc_fails(command):
    with pytest.raises(CliError) as error:
        osc(command, output=False)
    return error.value.stderr


def ids(listed, key='ID'):
    return [item[key] for item in listed]


def unique(name):
    return 'osc-{}-{}'.format(name, uuid.uuid4().hex[:6])


@pytest.fixture
def cleanup():
    """Delete commands, run in reverse order after the test."""
    commands = []
    yield commands.append
    for command in reversed(commands):
        try:
            osc(command, output=False)
        except CliError:
            pass


@pytest.fixture
def network(cleanup):
    net = osc('network create ' + unique('net'))
    cleanup('network delete ' + net['id'])
    return net


@pytest.fixture
def subnet(cleanup, network):
    sub = osc(
        'subnet create {} --network {} --subnet-range 10.40.0.0/24 '
        '--gateway 10.40.0.1'.format(unique('sub'), network['id'])
    )
    cleanup('subnet delete ' + sub['id'])
    return sub


@pytest.fixture
def external_subnet(cleanup):
    net = osc(
        'network create {} --provider-network-type flat '
        '--provider-physical-network physnet-cli --external'.format(
            unique('ext')
        )
    )
    cleanup('network delete ' + net['id'])
    sub = osc(
        'subnet create {} --network {} --subnet-range 172.31.0.0/24 '
        '--gateway 172.31.0.1'.format(unique('ext-sub'), net['id'])
    )
    cleanup('subnet delete ' + sub['id'])
    return sub


def test_catalog():
    services = {service['Type'] for service in osc('catalog list')}
    assert {'identity', 'network', 'load-balancer'} <= services


class TestNetworks(object):
    def test_lifecycle(self, cleanup):
        name = unique('net')
        net = osc(
            'network create {} --mtu 1400 --disable-port-security'.format(name)
        )
        cleanup('network delete ' + net['id'])
        assert net['mtu'] == 1400
        assert net['port_security_enabled'] is False
        assert net['status'] == 'ACTIVE'

        assert osc('network show ' + name)['id'] == net['id']
        assert ids(osc('network list --name ' + name)) == [net['id']]

        osc(
            'network set --name {}-renamed --mtu 1300 '
            '--enable-port-security {}'.format(name, net['id']),
            output=False,
        )
        shown = osc('network show ' + net['id'])
        assert shown['name'] == name + '-renamed'
        assert shown['mtu'] == 1300
        assert shown['port_security_enabled'] is True

    def test_provider_network(self, cleanup):
        net = osc(
            'network create {} --provider-network-type vlan '
            '--provider-physical-network physnet-cli '
            '--provider-segment 42'.format(unique('vlan'))
        )
        cleanup('network delete ' + net['id'])
        shown = osc('network show ' + net['id'])
        assert shown['provider:network_type'] == 'vlan'
        assert shown['provider:physical_network'] == 'physnet-cli'
        assert shown['provider:segmentation_id'] == 42

    def test_invalid_vlan_is_refused_with_a_reason(self):
        error = osc_fails(
            'network create {} --provider-network-type vlan '
            '--provider-physical-network physnet-cli '
            '--provider-segment 5000'.format(unique('vlan'))
        )
        assert 'VLAN id from 1 to 4094' in error

    def test_delete_several(self):
        created = [osc('network create ' + unique('del'))['id'] for _ in '12']
        osc('network delete ' + ' '.join(created), output=False)
        assert not set(ids(osc('network list'))) & set(created)

    def test_description(self, cleanup):
        net = osc('network create {} --description first'.format(unique('d')))
        cleanup('network delete ' + net['id'])
        assert osc('network show ' + net['id'])['description'] == 'first'
        osc('network set --description second ' + net['id'], output=False)
        assert osc('network show ' + net['id'])['description'] == 'second'


class TestSubnets(object):
    def test_lifecycle(self, network, cleanup):
        sub = osc(
            'subnet create {} --network {} --subnet-range 10.41.0.0/24 '
            '--gateway 10.41.0.1 --dns-nameserver 8.8.8.8'.format(
                unique('sub'), network['id']
            )
        )
        cleanup('subnet delete ' + sub['id'])
        assert sub['cidr'] == '10.41.0.0/24'
        assert sub['gateway_ip'] == '10.41.0.1'
        assert sub['dns_nameservers'] == ['8.8.8.8']
        assert sub['enable_dhcp'] is True

        listed = osc('subnet list --network ' + network['id'])
        assert ids(listed) == [sub['id']]

        osc(
            'subnet set --name renamed --gateway 10.41.0.254 '
            '--dns-nameserver 1.1.1.1 ' + sub['id'],
            output=False,
        )
        shown = osc('subnet show ' + sub['id'])
        assert shown['name'] == 'renamed'
        assert shown['gateway_ip'] == '10.41.0.254'
        assert '1.1.1.1' in shown['dns_nameservers']

    def test_ipv6_stateless(self, network, cleanup):
        sub = osc(
            'subnet create {} --network {} --ip-version 6 '
            '--subnet-range fd00:41::/64 '
            '--ipv6-address-mode dhcpv6-stateless '
            '--ipv6-ra-mode dhcpv6-stateless'.format(
                unique('sub6'), network['id']
            )
        )
        cleanup('subnet delete ' + sub['id'])
        assert sub['ip_version'] == 6
        assert sub['ipv6_address_mode'] == 'dhcpv6-stateless'

    def test_no_dhcp_is_refused_with_a_reason(self, network):
        error = osc_fails(
            'subnet create {} --network {} --subnet-range 10.42.0.0/24 '
            '--no-dhcp'.format(unique('nodhcp'), network['id'])
        )
        assert 'enable_dhcp value to False is not supported' in error


class TestPorts(object):
    def test_lifecycle(self, network, subnet, cleanup):
        port = osc(
            'port create {} --network {} '
            '--fixed-ip subnet={},ip-address=10.40.0.50 '
            '--mac-address fa:16:3e:00:40:50 '
            '--device-owner oVirt --device vm-cli'.format(
                unique('port'), network['id'], subnet['id']
            )
        )
        cleanup('port delete ' + port['id'])
        assert port['fixed_ips'] == [
            {'ip_address': '10.40.0.50', 'subnet_id': subnet['id']}
        ]
        assert port['mac_address'] == 'fa:16:3e:00:40:50'
        assert port['device_owner'] == 'oVirt'
        assert port['device_id'] == 'vm-cli'

        for flt in (
            '--network ' + network['id'],
            '--mac-address fa:16:3e:00:40:50',
            '--device-owner oVirt',
        ):
            assert port['id'] in ids(osc('port list ' + flt)), flt

        osc(
            'port set --name renamed --no-fixed-ip '
            '--fixed-ip subnet={},ip-address=10.40.0.60 {}'.format(
                subnet['id'], port['id']
            ),
            output=False,
        )
        shown = osc('port show ' + port['id'])
        assert shown['name'] == 'renamed'
        assert ids(shown['fixed_ips'], 'ip_address') == ['10.40.0.60']

    def test_description(self, network, subnet, cleanup):
        port = osc(
            'port create {} --network {} --description first'.format(
                unique('d'), network['id']
            )
        )
        cleanup('port delete ' + port['id'])
        osc('port set --description second ' + port['id'], output=False)
        assert osc('port show ' + port['id'])['description'] == 'second'
        osc('subnet set --description sub ' + subnet['id'], output=False)
        assert osc('subnet show ' + subnet['id'])['description'] == 'sub'

    def test_filter_by_fixed_ip(self, network, subnet, cleanup):
        for address in ('10.40.0.55', '10.40.0.56'):
            port = osc(
                'port create {} --network {} --fixed-ip ip-address={}'.format(
                    unique('f'), network['id'], address
                )
            )
            cleanup('port delete ' + port['id'])
        listed = osc('port list --fixed-ip ip-address=10.40.0.56')
        assert ids(listed) == [port['id']]

    def test_several_fixed_ips(self, network, subnet, cleanup):
        port = osc(
            'port create {} --network {} '
            '--fixed-ip subnet={},ip-address=10.40.0.80 '
            '--fixed-ip subnet={} --fixed-ip ip-address=10.40.0.82'.format(
                unique('multi'), network['id'], subnet['id'], subnet['id']
            )
        )
        cleanup('port delete ' + port['id'])
        addresses = ids(port['fixed_ips'], 'ip_address')
        assert len(addresses) == 3
        assert {'10.40.0.80', '10.40.0.82'} < set(addresses)
        assert {f['subnet_id'] for f in port['fixed_ips']} == {subnet['id']}
        listed = osc('port list --fixed-ip ip-address=10.40.0.82')
        assert ids(listed) == [port['id']]

        osc(
            'port set --fixed-ip ip-address=10.40.0.83 ' + port['id'],
            output=False,
        )
        osc(
            'port unset --fixed-ip subnet={},ip-address=10.40.0.80 {}'.format(
                subnet['id'], port['id']
            ),
            output=False,
        )
        shown = ids(osc('port show ' + port['id'])['fixed_ips'], 'ip_address')
        assert len(shown) == 3
        assert '10.40.0.80' not in shown
        assert {'10.40.0.82', '10.40.0.83'} < set(shown)

    def test_duplicate_fixed_ip_is_refused(self, network, subnet):
        error = osc_fails(
            'port create {} --network {} --fixed-ip ip-address=10.40.0.84 '
            '--fixed-ip ip-address=10.40.0.84'.format(
                unique('dup'), network['id']
            )
        )
        assert 'Duplicate IP address 10.40.0.84' in error

    def test_dynamic_address(self, network, subnet, cleanup):
        port = osc(
            'port create {} --network {}'.format(unique('dyn'), network['id'])
        )
        cleanup('port delete ' + port['id'])
        [fixed_ip] = osc('port show ' + port['id'])['fixed_ips']
        assert fixed_ip['subnet_id'] == subnet['id']
        assert fixed_ip['ip_address'].startswith('10.40.0.')

    def test_taken_address_is_refused_and_leaves_nothing(
        self, network, subnet, cleanup
    ):
        create = 'port create {} --network {} --fixed-ip ip-address=10.40.0.70'
        port = osc(create.format(unique('a'), network['id']))
        cleanup('port delete ' + port['id'])
        error = osc_fails(create.format(unique('b'), network['id']))
        assert 'already in use' in error
        listed = osc('port list --network ' + network['id'])
        assert ids(listed) == [port['id']]

    def test_port_security(self, network, subnet, cleanup):
        port = osc(
            'port create {} --network {} --enable-port-security'.format(
                unique('sec'), network['id']
            )
        )
        cleanup('port delete ' + port['id'])
        assert port['port_security_enabled'] is True
        osc(
            'port set --no-security-group --disable-port-security '
            + port['id'],
            output=False,
        )
        shown = osc('port show ' + port['id'])
        assert shown['port_security_enabled'] is False
        assert shown['security_group_ids'] == []

    def test_admin_state_up_is_the_administrative_state(
        self, network, cleanup
    ):
        port = osc(
            'port create {} --network {}'.format(unique('adm'), network['id'])
        )
        cleanup('port delete ' + port['id'])
        assert port['admin_state_up'] is True
        assert port['status'] == 'DOWN'

        osc('port set --disable ' + port['id'], output=False)
        shown = osc('port show ' + port['id'])
        assert (shown['admin_state_up'], shown['status']) == (False, 'DOWN')
        osc('port set --enable ' + port['id'], output=False)
        assert osc('port show ' + port['id'])['admin_state_up'] is True

        disabled = osc(
            'port create {} --network {} --disable'.format(
                unique('off'), network['id']
            )
        )
        cleanup('port delete ' + disabled['id'])
        assert disabled['admin_state_up'] is False


@pytest.fixture
def dns_integration():
    aliases = ids(osc('extension list --network'), 'Alias')
    if 'dns-integration' not in aliases:
        pytest.skip('the provider runs without ovn-dns-enabled')


class TestDns(object):
    """
    The dns-integration extension (docs/specs/dns.md), where the provider
    serves it.
    """

    def test_lifecycle(self, dns_integration, cleanup):
        net = osc(
            'network create {} --dns-domain Example.ORG.'.format(unique('dns'))
        )
        cleanup('network delete ' + net['id'])
        assert net['dns_domain'] == 'example.org.'
        sub = osc(
            'subnet create {} --network {} --subnet-range 10.43.0.0/24'.format(
                unique('dns-sub'), net['id']
            )
        )
        cleanup('subnet delete ' + sub['id'])
        port = osc(
            'port create {} --network {} --dns-name VM1 '
            '--fixed-ip ip-address=10.43.0.10'.format(
                unique('dns-port'), net['id']
            )
        )
        cleanup('port delete ' + port['id'])
        assert port['dns_name'] == 'vm1'
        assert port['dns_assignment'] == [
            {
                'hostname': 'vm1',
                'ip_address': '10.43.0.10',
                'fqdn': 'vm1.example.org.',
            }
        ]

        osc('port set --dns-name db.example.org. ' + port['id'], output=False)
        shown = osc('port show ' + port['id'])
        assert shown['dns_assignment'][0]['hostname'] == 'db'

        osc('network set --dns-domain corp.test. ' + net['id'], output=False)
        assert osc('network show ' + net['id'])['dns_domain'] == 'corp.test.'
        shown = osc('port show ' + port['id'])
        assert shown['dns_assignment'][0]['fqdn'] == 'db.example.org.'

        osc("port set --dns-name '' " + port['id'], output=False)
        shown = osc('port show ' + port['id'])
        assert shown['dns_name'] == ''
        assert shown['dns_assignment'][0]['hostname'] == 'host-10-43-0-10'

    def test_invalid_names_are_refused_with_a_reason(
        self, dns_integration, cleanup
    ):
        error = osc_fails(
            'network create {} --dns-domain example.org'.format(unique('d'))
        )
        assert 'is not a FQDN' in error
        net = osc(
            'network create {} --dns-domain example.org.'.format(unique('d'))
        )
        cleanup('network delete ' + net['id'])
        error = osc_fails(
            'port create {} --network {} --dns-name vm_1'.format(
                unique('p'), net['id']
            )
        )
        assert 'not a valid PQDN or FQDN' in error
        error = osc_fails(
            'port create {} --network {} --dns-name vm1.other.org.'.format(
                unique('p'), net['id']
            )
        )
        assert 'dns_domain of the network' in error


class TestSecurityGroups(object):
    def test_lifecycle(self, cleanup):
        name = unique('sg')
        group = osc('security group create {} --description cli'.format(name))
        cleanup('security group delete ' + group['id'])
        assert group['description'] == 'cli'

        rules = [
            '--protocol tcp --dst-port 22 --remote-ip 10.0.0.0/8 '
            '--description ssh',
            '--protocol tcp --dst-port 8000:8080',
            '--protocol icmp --ingress',
            '--egress --ethertype IPv6',
            '--protocol udp --dst-port 53 --remote-group ' + group['id'],
        ]
        created = [
            osc('security group rule create {} {}'.format(rule, group['id']))
            for rule in rules
        ]
        ssh, web = created[0], created[1]
        assert (ssh['port_range_min'], ssh['port_range_max']) == (22, 22)
        assert ssh['remote_ip_prefix'] == '10.0.0.0/8'
        assert ssh['description'] == 'ssh'
        assert ssh['ether_type'] == 'IPv4'
        assert (web['port_range_min'], web['port_range_max']) == (8000, 8080)
        assert created[4]['remote_group_id'] == group['id']

        listed = osc('security group rule list ' + group['id'])
        assert set(ids(created, 'id')) <= set(ids(listed))
        tcp = osc('security group rule list --protocol tcp ' + group['id'])
        assert set(ids(tcp)) == {ssh['id'], web['id']}

        osc(
            'security group set --name {}-2 --description "cli 2" {}'.format(
                name, group['id']
            ),
            output=False,
        )
        shown = osc('security group show ' + group['id'])
        assert (shown['name'], shown['description']) == (name + '-2', 'cli 2')

        osc('security group rule delete ' + created[2]['id'], output=False)
        listed = osc('security group rule list ' + group['id'])
        assert created[2]['id'] not in ids(listed)

    def test_port_with_a_group(self, network, subnet, cleanup):
        group = osc('security group create ' + unique('sg'))
        cleanup('security group delete ' + group['id'])
        port = osc(
            'port create {} --network {} --security-group {}'.format(
                unique('p'), network['id'], group['id']
            )
        )
        cleanup('port delete ' + port['id'])
        assert group['id'] in port['security_group_ids']

    @pytest.mark.parametrize('name', ['default', 'Default', 'DEFAULT'])
    def test_default_group(self, name):
        group = osc('security group show ' + name)
        assert group['name'] == 'Default'
        listed = osc('security group list')
        assert [g['ID'] for g in listed if g['Name'] == 'Default'] == [
            group['id']
        ]

    def test_default_group_on_a_port_and_in_a_rule(
        self, network, subnet, cleanup
    ):
        port = osc(
            'port create {} --network {} --security-group default'.format(
                unique('p'), network['id']
            )
        )
        cleanup('port delete ' + port['id'])
        default = osc('security group show default')
        assert port['security_group_ids'] == [default['id']]

        group = osc('security group create ' + unique('sg'))
        cleanup('security group delete ' + group['id'])
        rule = osc(
            'security group rule create --protocol tcp --dst-port 22 '
            '--remote-group default ' + group['id']
        )
        assert rule['remote_group_id'] == default['id']

    @pytest.mark.parametrize('name', ['default', 'DEFAULT', 'de_fault'])
    def test_default_name_is_reserved(self, name, cleanup):
        error = osc_fails('security group create ' + name)
        assert 'reserved' in error
        group = osc('security group create ' + unique('sg'))
        cleanup('security group delete ' + group['id'])
        error = osc_fails(
            'security group set --name {} {}'.format(name, group['id'])
        )
        assert 'reserved' in error


class TestRouters(object):
    def test_lifecycle(self, subnet, external_subnet, cleanup):
        router = osc('router create ' + unique('router'))
        rid = router['id']
        cleanup('router delete ' + rid)
        assert router['admin_state_up'] is True
        assert router['status'] == 'ACTIVE'

        osc('router add subnet {} {}'.format(rid, subnet['id']), output=False)
        cleanup('router remove subnet {} {}'.format(rid, subnet['id']))
        osc(
            'router set --external-gateway {} '
            '--fixed-ip subnet={},ip-address=172.31.0.10 {}'.format(
                external_subnet['network_id'], external_subnet['id'], rid
            ),
            output=False,
        )
        cleanup('router unset --external-gateway ' + rid)
        gateway = osc('router show ' + rid)['external_gateway_info']
        assert gateway['network_id'] == external_subnet['network_id']
        assert gateway['enable_snat'] is True
        assert gateway['external_fixed_ips'] == [
            {'subnet_id': external_subnet['id'], 'ip_address': '172.31.0.10'}
        ]

        osc(
            'router set --external-gateway {} --disable-snat {}'.format(
                external_subnet['network_id'], rid
            ),
            output=False,
        )
        gateway = osc('router show ' + rid)['external_gateway_info']
        assert gateway['enable_snat'] is False

        route = 'destination=192.168.60.0/24,gateway=10.40.0.100'
        osc('router set --route {} {}'.format(route, rid), output=False)
        assert osc('router show ' + rid)['routes'] == [
            {'destination': '192.168.60.0/24', 'nexthop': '10.40.0.100'}
        ]
        osc('router unset --route {} {}'.format(route, rid), output=False)
        assert osc('router show ' + rid)['routes'] == []

        osc(
            'router set --name renamed --disable --description gw ' + rid,
            output=False,
        )
        shown = osc('router show ' + rid)
        assert (shown['name'], shown['admin_state_up']) == ('renamed', False)
        assert shown['description'] == 'gw'

    def test_unset_external_gateway(self, external_subnet, cleanup):
        router = osc('router create ' + unique('router'))
        rid = router['id']
        cleanup('router delete ' + rid)
        gateway = 'router set --external-gateway {} {}'.format(
            external_subnet['network_id'], rid
        )
        osc(gateway, output=False)
        osc('router unset --external-gateway ' + rid, output=False)
        assert not osc('router show ' + rid).get('external_gateway_info')
        osc(gateway, output=False)
        assert osc('router show ' + rid)['external_gateway_info']

    def test_gateway_address_outside_the_subnet_is_refused(
        self, external_subnet, cleanup
    ):
        router = osc('router create ' + unique('router'))
        cleanup('router delete ' + router['id'])
        error = osc_fails(
            'router set --external-gateway {} '
            '--fixed-ip subnet={},ip-address=10.99.0.5 {}'.format(
                external_subnet['network_id'],
                external_subnet['id'],
                router['id'],
            )
        )
        assert 'not a valid IP address for subnet' in error
        assert not osc('router show ' + router['id']).get(
            'external_gateway_info'
        )

    def test_interface_by_port(self, network, subnet, cleanup):
        router = osc('router create ' + unique('router'))
        cleanup('router delete ' + router['id'])
        port = osc(
            'port create {} --network {} '
            '--fixed-ip ip-address=10.40.0.1'.format(
                unique('rp'), network['id']
            )
        )
        cleanup('port delete ' + port['id'])
        osc(
            'router add port {} {}'.format(router['id'], port['id']),
            output=False,
        )
        cleanup('router remove port {} {}'.format(router['id'], port['id']))
        shown = osc('port show ' + port['id'])
        assert shown['device_owner'] == 'network:router_interface'
        assert shown['device_id'] == router['id']

    def test_two_routers_through_a_transit_network(self, subnet, cleanup):
        """
        Two routers linked as in neutron: a transit network whose gateway
        address is the interface of the first router, a port of it the
        interface of the second, and routes to the other side on both,
        added and removed with router add/remove route (extraroute-atomic).
        """
        r1, r2 = (osc('router create ' + unique(n))['id'] for n in 'ab')
        cleanup('router delete ' + r1)
        cleanup('router delete ' + r2)
        net2 = osc('network create ' + unique('net2'))['id']
        cleanup('network delete ' + net2)
        sub2 = osc(
            'subnet create {} --network {} --subnet-range 10.41.0.0/24 '
            '--gateway 10.41.0.1'.format(unique('sub2'), net2)
        )['id']
        cleanup('subnet delete ' + sub2)
        transit = osc('network create ' + unique('transit'))['id']
        cleanup('network delete ' + transit)
        transit_sub = osc(
            'subnet create {} --network {} --subnet-range 10.99.0.0/29 '
            '--gateway 10.99.0.1'.format(unique('transit'), transit)
        )['id']
        cleanup('subnet delete ' + transit_sub)

        for router, sub in ((r1, subnet['id']), (r1, transit_sub), (r2, sub2)):
            osc('router add subnet {} {}'.format(router, sub), output=False)
            cleanup('router remove subnet {} {}'.format(router, sub))
        error = osc_fails('router add subnet {} {}'.format(r2, transit_sub))
        assert 'already connected to router' in error
        port = osc(
            'port create {} --network {} --fixed-ip '
            'subnet={},ip-address=10.99.0.2'.format(
                unique('r2-transit'), transit, transit_sub
            )
        )['id']
        cleanup('port delete ' + port)
        osc('router add port {} {}'.format(r2, port), output=False)
        cleanup('router remove port {} {}'.format(r2, port))

        to_r2 = {'destination': '10.41.0.0/24', 'nexthop': '10.99.0.2'}
        to_r1 = {'destination': '10.40.0.0/24', 'nexthop': '10.99.0.1'}
        second = {'destination': '10.41.0.0/24', 'nexthop': '10.99.0.3'}

        def add_route(router, route):
            return osc(
                'router add route --route destination={},gateway={} '
                '{}'.format(route['destination'], route['nexthop'], router)
            )['routes']

        def remove_route(router, route):
            return osc(
                'router remove route --route destination={},gateway={} '
                '{}'.format(route['destination'], route['nexthop'], router)
            )['routes']

        cleanup('router set --no-route ' + r1)
        cleanup('router set --no-route ' + r2)
        assert add_route(r1, to_r2) == [to_r2]
        assert add_route(r2, to_r1) == [to_r1]
        assert add_route(r1, to_r2) == [to_r2]
        ecmp = add_route(r1, second)
        assert sorted(ecmp, key=lambda r: r['nexthop']) == [to_r2, second]
        assert remove_route(r1, second) == [to_r2]
        assert remove_route(r1, second) == [to_r2]
        assert osc('router show ' + r1)['routes'] == [to_r2]
        assert osc('router show ' + r2)['routes'] == [to_r1]


class TestFloatingIps(object):
    @pytest.fixture
    def routed_port(self, network, subnet, external_subnet, cleanup):
        router = osc('router create ' + unique('router'))
        rid = router['id']
        cleanup('router delete ' + rid)
        osc('router add subnet {} {}'.format(rid, subnet['id']), output=False)
        cleanup('router remove subnet {} {}'.format(rid, subnet['id']))
        osc(
            'router set --external-gateway {} {}'.format(
                external_subnet['network_id'], rid
            ),
            output=False,
        )
        cleanup('router unset --external-gateway ' + rid)
        port = osc(
            'port create {} --network {} '
            '--fixed-ip ip-address=10.40.0.90'.format(
                unique('fp'), network['id']
            )
        )
        cleanup('port delete ' + port['id'])
        return port

    def test_lifecycle(self, routed_port, external_subnet, cleanup):
        fip = osc(
            'floating ip create {} --floating-ip-address 172.31.0.77'.format(
                external_subnet['network_id']
            )
        )
        cleanup('floating ip delete ' + fip['id'])
        assert fip['floating_ip_address'] == '172.31.0.77'
        assert fip['port_id'] is None

        osc(
            'floating ip set --port {} {}'.format(
                routed_port['id'], fip['id']
            ),
            output=False,
        )
        shown = osc('floating ip show ' + fip['id'])
        assert shown['port_id'] == routed_port['id']
        assert shown['fixed_ip_address'] == '10.40.0.90'
        listed = osc('floating ip list --port ' + routed_port['id'])
        assert ids(listed) == [fip['id']]

        osc('floating ip unset --port ' + fip['id'], output=False)
        assert osc('floating ip show ' + fip['id'])['port_id'] is None

    def test_fixed_ip_address(self, routed_port, external_subnet, cleanup):
        port = routed_port['id']
        osc('port set --fixed-ip ip-address=10.40.0.91 ' + port, output=False)
        ext = external_subnet['network_id']
        error = osc_fails('floating ip create {} --port {}'.format(ext, port))
        assert 'multiple fixed IPv4 addresses' in error

        fip = osc(
            'floating ip create {} --port {} --fixed-ip-address '
            '10.40.0.91'.format(ext, port)
        )
        cleanup('floating ip delete ' + fip['id'])
        assert fip['fixed_ip_address'] == '10.40.0.91'
        other = osc('floating ip create ' + ext)
        cleanup('floating ip delete ' + other['id'])
        osc(
            'floating ip set --port {} --fixed-ip-address 10.40.0.90 '
            '{}'.format(port, other['id']),
            output=False,
        )
        listed = osc('floating ip list --port ' + port)
        assert sorted(ids(listed)) == sorted([fip['id'], other['id']])

        subnet_id = routed_port['fixed_ips'][0]['subnet_id']
        unset = 'port unset --fixed-ip subnet={},ip-address={} {}'.format(
            subnet_id, '10.40.0.91', port
        )
        assert 'associated to a floating ip' in osc_fails(unset)
        osc('floating ip unset --port ' + fip['id'], output=False)
        osc(unset, output=False)
        shown = osc('port show ' + port)
        assert ids(shown['fixed_ips'], 'ip_address') == ['10.40.0.90']

    def test_create_with_port(self, routed_port, external_subnet, cleanup):
        fip = osc(
            'floating ip create {} --port {}'.format(
                external_subnet['network_id'], routed_port['id']
            )
        )
        cleanup('floating ip delete ' + fip['id'])
        assert fip['port_id'] == routed_port['id']
        assert fip['floating_ip_address'].startswith('172.31.0.')


class TestLoadBalancers(object):
    @pytest.fixture
    def load_balancer(self, subnet, cleanup):
        lb = osc(
            'loadbalancer create --name {} --vip-subnet-id {} --wait'.format(
                unique('lb'), subnet['id']
            )
        )
        cleanup('loadbalancer delete --cascade {} --wait'.format(lb['id']))
        return lb

    def test_lifecycle(self, load_balancer, subnet):
        lb = load_balancer
        assert lb['vip_subnet_id'] == subnet['id']
        assert lb['provisioning_status'] == 'ACTIVE'
        assert lb['provider'] == 'ovn'

        listener = osc(
            'loadbalancer listener create --name {} --protocol TCP '
            '--protocol-port 80 {} --wait'.format(unique('lsn'), lb['id'])
        )
        pool = osc(
            'loadbalancer pool create --name {} --listener {} '
            '--protocol TCP --lb-algorithm SOURCE_IP_PORT --wait'.format(
                unique('pool'), listener['id']
            )
        )
        member = osc(
            'loadbalancer member create --name m1 --address 10.40.0.80 '
            '--protocol-port 8080 --subnet-id {} {} --wait'.format(
                subnet['id'], pool['id']
            )
        )
        monitor = osc(
            'loadbalancer healthmonitor create --name hm --delay 5 '
            '--timeout 3 --max-retries 2 --type TCP {} --wait'.format(
                pool['id']
            )
        )
        assert monitor['pools'][0]['id'] == pool['id']

        members = osc('loadbalancer member list ' + pool['id'])
        assert ids(members, 'id') == [member['id']]
        status = osc('loadbalancer status show ' + lb['id'], output=False)
        assert pool['id'] in status
        osc('loadbalancer stats show ' + lb['id'])

        osc(
            'loadbalancer set --name renamed {} --wait'.format(lb['id']),
            output=False,
        )
        assert osc('loadbalancer show ' + lb['id'])['name'] == 'renamed'
        listed = osc('loadbalancer list --name renamed')
        assert lb['id'] in ids(listed, 'id')

        osc(
            'loadbalancer delete --cascade {} --wait'.format(lb['id']),
            output=False,
        )
        assert lb['id'] not in ids(osc('loadbalancer list'), 'id')

    def test_unsupported_algorithm_is_refused_with_a_reason(
        self, load_balancer
    ):
        error = osc_fails(
            'loadbalancer pool create --loadbalancer {} --protocol TCP '
            '--lb-algorithm ROUND_ROBIN'.format(load_balancer['id'])
        )
        assert 'ROUND_ROBIN is not supported' in error
