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
#
"""
A port with several fixed IPs (docs/specs/multiple_fixed_ips.md), through
the API, the north DB and the data plane of the controller container.

The port gets two given addresses and one picked by the provider; all of
them are in Logical_Switch_Port.addresses, answered by the switch's ARP
responder and reachable from a neighbour. A floating IP on the second
address leads there: a server in the port's namespace listens on that
address only, and a client on the external network reaches it through the
floating IP. As in Neutron, a port update that drops the address of the
floating IP is refused, and the floating IP moves to another address of the
port with fixed_ip_address.

Requires CONTROLLER_CONTAINER_ID and PROVIDER_CONTAINER_ID (the container
with the NB DB), as set by automation/create_it_env.sh, and the provider
configured with ovn-gateway-chassis. NEUTRON_ENDPOINT replaces the default
endpoint on localhost.
"""

import contextlib
import os
import time

import pytest
import requests

from lib.containerlib import ovn_nbctl
from lib.containerlib import run_in_container

CONTROLLER = os.environ.get('CONTROLLER_CONTAINER_ID')
NEUTRON = os.environ.get('NEUTRON_ENDPOINT', 'http://localhost:9696/v2.0/')

pytestmark = pytest.mark.skipif(
    not CONTROLLER, reason='CONTROLLER_CONTAINER_ID is not set'
)

CIDR = '10.80.0.0/24'
GATEWAY = '10.80.0.1'
EXT_CIDR = '172.31.0.0/24'
EXT_GATEWAY = '172.31.0.1'
GIVEN = ('10.80.0.11', '10.80.0.13')
NEIGHBOUR = ('mfb', '10.80.0.20')
OUTSIDE = ('mfx', '172.31.0.50')
SERVICE_PORT = 8080

SERVER = '/tmp/mfip_server.py'
SERVER_CODE = '''
import socket, sys
address, port = sys.argv[1], int(sys.argv[2])
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind((address, port))
listener.listen(8)
while True:
    conn, _ = listener.accept()
    with conn:
        conn.sendall((address + '\\n').encode())
'''

CLIENT_CODE = '''
import socket, sys
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), 3) as c:
        print(c.makefile('rb').readline().decode().strip())
except Exception as e:
    print('error-' + type(e).__name__)
'''


def _check(response, *codes):
    assert response.status_code in codes, response.text
    return response.json() if response.content else None


def _neutron(method, path, payload=None, *codes):
    return _check(
        requests.request(method, NEUTRON + path, json=payload), *codes
    )


def _controller(script, stdin=None):
    return run_in_container(CONTROLLER, script, stdin=stdin)


def _wait_for(predicate, timeout=30, interval=1):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result or time.monotonic() > deadline:
            return result
        time.sleep(interval)


def _plug(name, port, ips, cidr, gateway):
    """A namespace with an OVS internal port bound to the provider port."""
    prefix = cidr.split('/')[1]
    addresses = ' && '.join(
        f'ip -n {name} addr add {ip}/{prefix} dev {name}' for ip in ips
    )
    _controller(
        f'ip netns add {name} && '
        f'ovs-vsctl add-port br-int {name} -- set Interface {name} '
        f'type=internal external_ids:iface-id={port["id"]} && '
        f'for i in $(seq 50); do ip link show {name} && break; sleep 0.1; '
        f'done && '
        f'ip link set {name} netns {name} && '
        f'ip -n {name} link set {name} address {port["mac_address"]} && '
        f'{addresses} && '
        f'ip -n {name} link set {name} up && '
        f'ip -n {name} link set lo up && '
        f'ip -n {name} route add default via {gateway}'
    )


def _unplug(name):
    _controller(
        f'ip netns pids {name} 2>/dev/null | xargs -r kill ; '
        f'ip netns del {name} 2>/dev/null ; '
        f'ovs-vsctl --if-exists del-port br-int {name} ; true'
    )


def _pings(namespace, ip):
    try:
        _controller(f'ip netns exec {namespace} ping -c 1 -W 1 {ip}')
    except Exception:
        return False
    return True


@contextlib.contextmanager
def _neutron_resource(kind, payload):
    resource = _neutron('POST', kind + 's', {kind: payload}, 201)[kind]
    try:
        yield resource
    finally:
        requests.delete(NEUTRON + f'{kind}s/{resource["id"]}')


@contextlib.contextmanager
def _subnet(name, cidr, gateway):
    with _neutron_resource('network', {'name': name}) as network:
        payload = {
            'name': name,
            'network_id': network['id'],
            'ip_version': 4,
            'cidr': cidr,
            'gateway_ip': gateway,
        }
        with _neutron_resource('subnet', payload) as created:
            yield created


def _port(subnet, name, fixed_ips):
    return _neutron_resource(
        'port',
        {
            'name': name,
            'network_id': subnet['network_id'],
            'device_id': f'{name}-nic',
            'device_owner': 'oVirt',
            'port_security_enabled': False,
            'fixed_ips': fixed_ips,
        },
    )


def _ips(port):
    return [fixed_ip['ip_address'] for fixed_ip in port['fixed_ips']]


@pytest.fixture(scope='module')
def subnet():
    with _subnet('mfip-net', CIDR, GATEWAY) as created:
        yield created


@pytest.fixture(scope='module')
def external_subnet():
    with _subnet('mfip-ext', EXT_CIDR, EXT_GATEWAY) as created:
        yield created


@pytest.fixture(scope='module')
def router(subnet, external_subnet):
    payload = {
        'name': 'mfip-router',
        'external_gateway_info': {'network_id': external_subnet['network_id']},
    }
    with _neutron_resource('router', payload) as created:
        url = NEUTRON + f'routers/{created["id"]}/'
        _check(
            requests.put(
                url + 'add_router_interface', json={'subnet_id': subnet['id']}
            ),
            200,
        )
        try:
            yield created
        finally:
            requests.put(
                url + 'remove_router_interface',
                json={'subnet_id': subnet['id']},
            )
            requests.put(
                NEUTRON + f'routers/{created["id"]}',
                json={'router': {'external_gateway_info': {}}},
            )


@pytest.fixture(scope='module')
def port(subnet, router):
    """The port with several addresses, the neighbour and the outsider."""
    fixed_ips = [
        {'subnet_id': subnet['id'], 'ip_address': GIVEN[0]},
        {'subnet_id': subnet['id']},
        {'ip_address': GIVEN[1]},
    ]
    with contextlib.ExitStack() as stack:
        port = stack.enter_context(_port(subnet, 'mfa', fixed_ips))
        stack.callback(_unplug, 'mfa')
        _plug('mfa', port, _ips(port), CIDR, GATEWAY)
        neighbour = stack.enter_context(
            _port(subnet, NEIGHBOUR[0], [{'ip_address': NEIGHBOUR[1]}])
        )
        stack.callback(_unplug, NEIGHBOUR[0])
        _plug(NEIGHBOUR[0], neighbour, [NEIGHBOUR[1]], CIDR, GATEWAY)
        yield port


@pytest.fixture(scope='module')
def outside(external_subnet):
    with _port(
        external_subnet, OUTSIDE[0], [{'ip_address': OUTSIDE[1]}]
    ) as created:
        try:
            _plug(OUTSIDE[0], created, [OUTSIDE[1]], EXT_CIDR, EXT_GATEWAY)
            yield created
        finally:
            _unplug(OUTSIDE[0])


@pytest.fixture
def floating_ip(port, external_subnet, outside):
    payload = {
        'floating_network_id': external_subnet['network_id'],
        'port_id': port['id'],
        'fixed_ip_address': GIVEN[1],
    }
    with _neutron_resource('floatingip', payload) as created:
        yield created


def _nat_logical_ip(floating_ip):
    rows = ovn_nbctl(
        '--bare',
        '--columns=external_ip,logical_ip',
        'find',
        'NAT',
        'type=dnat_and_snat',
        f'external_ip={floating_ip["floating_ip_address"]}',
    ).split()
    return rows[1] if len(rows) == 2 else None


def _serve(address):
    _controller(f'cat > {SERVER}', stdin=SERVER_CODE)
    _controller(
        f'setsid ip netns exec mfa python3 {SERVER} {address} '
        f'{SERVICE_PORT} > /dev/null 2>&1 < /dev/null &'
    )


def _to_router_gateway(floating_ip, router):
    """
    Send the outsider's packets for the floating IP to the router. The
    external network has no localnet port here, so the switch answers ARP
    for the floating IP with the MAC of the switch port that holds the
    address, which is bound nowhere; from a localnet port the switch does
    not answer and the gateway does.
    """
    gateway_lsp = ovn_nbctl(
        'get',
        'Logical_Router',
        router['id'],
        'external_ids:ovirt_gateway_port',
    ).strip('"')
    lrp = ovn_nbctl(
        'get', 'Logical_Switch_Port', gateway_lsp, 'options:router-port'
    ).strip('"')
    mac = ovn_nbctl('get', 'Logical_Router_Port', lrp, 'mac').strip('"')
    _controller(
        f'ip -n {OUTSIDE[0]} neigh replace '
        f'{floating_ip["floating_ip_address"]} lladdr {mac} '
        f'dev {OUTSIDE[0]} nud permanent'
    )


def _connect(host):
    return _controller(
        f'ip netns exec {OUTSIDE[0]} python3 - {host} {SERVICE_PORT}',
        stdin=CLIENT_CODE,
    ).strip()


def test_addresses_in_api_and_north_db(port, subnet):
    ips = _ips(port)
    assert ips[0] == GIVEN[0] and ips[2] == GIVEN[1]
    assert ips[1] not in GIVEN + (GATEWAY,)
    assert {fixed_ip['subnet_id'] for fixed_ip in port['fixed_ips']} == {
        subnet['id']
    }
    addresses = ovn_nbctl(
        'get', 'Logical_Switch_Port', port['id'], 'addresses'
    )
    assert addresses == f'["{port["mac_address"]} {" ".join(ips)}"]'
    read = _neutron('GET', f'ports/{port["id"]}', None, 200)['port']
    assert _ips(read) == ips


def test_address_of_the_port_is_taken(port, subnet):
    _neutron(
        'POST',
        'ports',
        {
            'port': {
                'network_id': subnet['network_id'],
                'fixed_ips': [{'ip_address': _ips(port)[1]}],
            }
        },
        400,
    )


def test_every_address_is_reachable(port):
    for ip in _ips(port):
        assert _wait_for(lambda: _pings(NEIGHBOUR[0], ip)), ip


def _arp_responder_flows(network_id):
    """ARP responder flows of the switch, read in the container of the SB DB.

    The controller container reaches the SB DB over TCP and has no local
    socket for ovn-sbctl, so the flows are listed where the DB runs.
    """
    return run_in_container(
        os.environ['PROVIDER_CONTAINER_ID'],
        f'ovn-sbctl lflow-list {network_id} | grep ls_in_arp_rsp || true',
    )


def _answers_arp_for(network_id, ips):
    flows = _arp_responder_flows(network_id)
    return all(f'arp.tpa == {ip} ' in flows for ip in ips)


def test_switch_answers_arp_for_every_address(port, subnet):
    ips = _ips(port)
    network_id = subnet['network_id']
    assert _wait_for(
        lambda: _answers_arp_for(network_id, ips)
    ), _arp_responder_flows(network_id)


def test_floating_ip_leads_to_its_address(port, floating_ip, router):
    assert floating_ip['fixed_ip_address'] == GIVEN[1]
    assert _nat_logical_ip(floating_ip) == GIVEN[1]
    _to_router_gateway(floating_ip, router)
    _serve(GIVEN[1])
    answer = _wait_for(
        lambda: _connect(floating_ip['floating_ip_address']) == GIVEN[1]
    )
    assert answer, _connect(floating_ip['floating_ip_address'])


def test_floating_ip_needs_an_address_of_several(port, external_subnet):
    payload = {
        'floating_network_id': external_subnet['network_id'],
        'port_id': port['id'],
    }
    _neutron('POST', 'floatingips', {'floatingip': payload}, 400)


def test_dropping_the_floating_ip_address_is_refused(port, floating_ip):
    kept = [{'ip_address': ip} for ip in _ips(port) if ip != GIVEN[1]]
    error = _neutron(
        'PUT', f'ports/{port["id"]}', {'port': {'fixed_ips': kept}}, 400
    )
    assert 'associated to a floating ip' in error['error']['message']
    addresses = ovn_nbctl(
        'get', 'Logical_Switch_Port', port['id'], 'addresses'
    )
    assert GIVEN[1] in addresses
    assert _nat_logical_ip(floating_ip) == GIVEN[1]


def test_floating_ip_moves_to_another_address(port, floating_ip):
    moved = _neutron(
        'PUT',
        f'floatingips/{floating_ip["id"]}',
        {'floatingip': {'port_id': port['id'], 'fixed_ip_address': GIVEN[0]}},
        200,
    )['floatingip']
    assert moved['fixed_ip_address'] == GIVEN[0]
    assert _nat_logical_ip(floating_ip) == GIVEN[0]
