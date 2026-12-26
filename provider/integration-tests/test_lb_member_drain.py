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
Taking a load balancer member out of service (draining it), as external
services such as ovirt-autoscaling do: admin_state_up false or weight 0,
a delay, then DELETE (docs/specs/nlb.md, "Member").

The traffic goes through the data plane of the controller container: two
backends in IP namespaces on the VIP's subnet, and a client on another
subnet of the same router. A backend answers every line it receives with
its name. The client keeps one TCP connection open and logs every answer;
short connections show where new connections go.

A second client on the VIP's own subnet, and a backend itself, reach both
backends through the VIP: the VIP port has the 'unknown' address, so the
router answers ARP for the VIP (docs/specs/nlb.md, "The VIP port").

Also checks what such services rely on: the provider never sets
options:ct_flush on the Load_Balancer rows, which would make OVN flush the
connections of removed backends; members keep their tags and are filtered
by all of them; ports are found by device_id.

Requires CONTROLLER_CONTAINER_ID and PROVIDER_CONTAINER_ID (the container
with the NB DB), as set by automation/create_it_env.sh. NEUTRON_ENDPOINT
and OCTAVIA_ENDPOINT replace the default endpoints on localhost.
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
OCTAVIA = os.environ.get('OCTAVIA_ENDPOINT', 'http://localhost:9876/v2/')

pytestmark = pytest.mark.skipif(
    not CONTROLLER, reason='CONTROLLER_CONTAINER_ID is not set'
)

CIDR = '10.70.0.0/24'
GATEWAY = '10.70.0.1'
CLIENT_CIDR = '10.71.0.0/24'
CLIENT_GATEWAY = '10.71.0.1'
VIP = '10.70.0.100'
SERVICE_PORT = 8080
BACKENDS = {'drb1': '10.70.0.11', 'drb2': '10.70.0.12'}
CLIENT = ('drcl', '10.71.0.20')
LOCAL_CLIENT = ('drsc', '10.70.0.30')
NEW_CONNECTIONS = 20
SETTLE_SECONDS = 3

SERVER = '/tmp/drain_server.py'
CLIENT_SCRIPT = '/tmp/drain_client.py'
PROBE = '/tmp/drain_probe.py'
CLIENT_LOG = '/tmp/drain_client.log'

SERVER_CODE = '''
import socket, sys, threading
name, port = sys.argv[1], int(sys.argv[2])
def serve(conn):
    with conn:
        for _ in conn.makefile('rb'):
            conn.sendall((name + '\\n').encode())
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(('0.0.0.0', port))
listener.listen(64)
while True:
    conn, _ = listener.accept()
    threading.Thread(target=serve, args=(conn,), daemon=True).start()
'''

CLIENT_CODE = '''
import socket, sys, time
host, port, log = sys.argv[1], int(sys.argv[2]), sys.argv[3]
with open(log, 'w', buffering=1) as out:
    try:
        conn = socket.create_connection((host, port), timeout=5)
        answers = conn.makefile('rb')
        while True:
            conn.sendall(b'ping\\n')
            answer = answers.readline().decode().strip()
            if not answer:
                raise EOFError('closed by the peer')
            out.write('ok ' + answer + '\\n')
            time.sleep(0.2)
    except Exception as e:
        out.write('error ' + type(e).__name__ + '\\n')
'''

PROBE_CODE = '''
import socket, sys
host, port, count = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
for _ in range(count):
    try:
        with socket.create_connection((host, port), timeout=2) as conn:
            conn.sendall(b'ping\\n')
            print(conn.makefile('rb').readline().decode().strip() or 'empty')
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


def _octavia(method, path, payload=None, *codes):
    return _check(
        requests.request(method, OCTAVIA + path, json=payload), *codes
    )


def _controller(script, stdin=None):
    return run_in_container(CONTROLLER, script, stdin=stdin)


def _wait_for(predicate, timeout=60, interval=1):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result or time.monotonic() > deadline:
            return result
        time.sleep(interval)


def _plug(name, port, ip, cidr, gateway):
    """A namespace with an OVS internal port bound to the provider port."""
    _controller(
        f'ip netns add {name} && '
        f'ovs-vsctl add-port br-int {name} -- set Interface {name} '
        f'type=internal external_ids:iface-id={port["id"]} && '
        f'for i in $(seq 50); do ip link show {name} && break; sleep 0.1; '
        f'done && '
        f'ip link set {name} netns {name} && '
        f'ip -n {name} link set {name} address {port["mac_address"]} && '
        f'ip -n {name} addr add {ip}/{cidr.split("/")[1]} dev {name} && '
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


def _interface(router_id, action, subnet_id):
    _neutron(
        'PUT', f'routers/{router_id}/{action}', {'subnet_id': subnet_id}, 200
    )


@pytest.fixture(scope='module')
def subnet():
    """The subnet of the VIP and the backends."""
    with _subnet('drain-net', CIDR, GATEWAY) as created:
        yield created


@pytest.fixture(scope='module')
def client_subnet(subnet):
    """The client's subnet, routed to the VIP's subnet."""
    with _subnet(
        'drain-client', CLIENT_CIDR, CLIENT_GATEWAY
    ) as created, _neutron_resource(
        'router', {'name': 'drain-router'}
    ) as router:
        for routed in (subnet, created):
            _interface(router['id'], 'add_router_interface', routed['id'])
        try:
            yield created
        finally:
            url = NEUTRON + f'routers/{router["id"]}/remove_router_interface'
            for routed in (subnet, created):
                requests.put(url, json={'subnet_id': routed['id']})


@pytest.fixture(scope='module')
def ports(subnet, client_subnet):
    """The backend and client ports, plugged into namespaces."""
    with contextlib.ExitStack() as stack:
        plugged = {}
        points = [
            (name, ip, subnet, CIDR, GATEWAY)
            for name, ip in list(BACKENDS.items()) + [LOCAL_CLIENT]
        ] + [CLIENT + (client_subnet, CLIENT_CIDR, CLIENT_GATEWAY)]
        for name, ip, on_subnet, cidr, gateway in points:
            port = stack.enter_context(
                _neutron_resource(
                    'port',
                    {
                        'name': name,
                        'network_id': on_subnet['network_id'],
                        'device_id': f'{name}-nic',
                        'device_owner': 'oVirt',
                        'port_security_enabled': False,
                        'fixed_ips': [
                            {'subnet_id': on_subnet['id'], 'ip_address': ip}
                        ],
                    },
                )
            )
            stack.callback(_unplug, name)
            _plug(name, port, ip, cidr, gateway)
            plugged[name] = port
        for path, code in (
            (SERVER, SERVER_CODE),
            (CLIENT_SCRIPT, CLIENT_CODE),
            (PROBE, PROBE_CODE),
        ):
            _controller(f'cat > {path}', stdin=code)
        for name in BACKENDS:
            _controller(
                f'setsid ip netns exec {name} python3 {SERVER} {name} '
                f'{SERVICE_PORT} > /tmp/{name}.log 2>&1 < /dev/null &'
            )
        yield plugged


@pytest.fixture(scope='module')
def pool(subnet, ports):
    """A TCP listener on the VIP with a monitored pool, no members yet."""
    lb = _octavia(
        'POST',
        'lbaas/loadbalancers',
        {
            'loadbalancer': {
                'name': 'drain-lb',
                'vip_subnet_id': subnet['id'],
                'vip_address': VIP,
            }
        },
        201,
    )['loadbalancer']
    try:
        listener = _octavia(
            'POST',
            'lbaas/listeners',
            {
                'listener': {
                    'loadbalancer_id': lb['id'],
                    'protocol': 'TCP',
                    'protocol_port': SERVICE_PORT,
                }
            },
            201,
        )['listener']
        created = _octavia(
            'POST',
            'lbaas/pools',
            {
                'pool': {
                    'listener_id': listener['id'],
                    'protocol': 'TCP',
                    'lb_algorithm': 'SOURCE_IP_PORT',
                }
            },
            201,
        )['pool']
        _octavia(
            'POST',
            'lbaas/healthmonitors',
            {
                'healthmonitor': {
                    'pool_id': created['id'],
                    'type': 'TCP',
                    'delay': 2,
                    'timeout': 1,
                    'max_retries': 2,
                }
            },
            201,
        )
        yield dict(created, loadbalancer_id=lb['id'], subnet_id=subnet['id'])
    finally:
        requests.delete(
            OCTAVIA + f'lbaas/loadbalancers/{lb["id"]}', params={'cascade': 1}
        )


@pytest.fixture
def members(pool):
    """One member per backend, tagged as ovirt-autoscaling tags them."""
    created = {}
    for index, (name, ip) in enumerate(sorted(BACKENDS.items())):
        created[name] = _octavia(
            'POST',
            f'lbaas/pools/{pool["id"]}/members',
            {
                'member': {
                    'name': name,
                    'address': ip,
                    'protocol_port': SERVICE_PORT,
                    'subnet_id': pool['subnet_id'],
                    'admin_state_up': True,
                    'tags': [
                        'ovirt-autoscaling',
                        f'asg:group-{index % 2}',
                        f'instance:{name}',
                    ],
                }
            },
            201,
        )['member']
    yield created
    for member in created.values():
        requests.delete(
            OCTAVIA + f'lbaas/pools/{pool["id"]}/members/{member["id"]}'
        )


@pytest.fixture
def long_connection(members):
    """A client connection to the VIP kept open; yields its answers."""
    _controller(
        f'setsid ip netns exec {CLIENT[0]} python3 {CLIENT_SCRIPT} {VIP} '
        f'{SERVICE_PORT} {CLIENT_LOG} > /dev/null 2>&1 < /dev/null &'
    )
    try:
        assert _wait_for(lambda: len(_answers()) >= 3), _answers()
        yield _answers
    finally:
        _controller(f'ip netns pids {CLIENT[0]} | xargs -r kill ; true')


def _answers():
    return _controller(f'cat {CLIENT_LOG} 2>/dev/null ; true').splitlines()


def _new_connections(client=CLIENT[0]):
    return set(
        _controller(
            f'ip netns exec {client} python3 {PROBE} {VIP} '
            f'{SERVICE_PORT} {NEW_CONNECTIONS}'
        ).split()
    )


def _answers_after(answers, count):
    """The answers the long connection gave after the first count ones."""
    time.sleep(SETTLE_SECONDS)
    later = answers()[count:]
    assert later, 'the long connection stopped answering'
    return set(later)


@pytest.mark.parametrize(
    'drain',
    [{'admin_state_up': False}, {'weight': 0}],
    ids=['admin_state_up', 'weight'],
)
def test_drain_then_delete(pool, members, long_connection, drain):
    assert _wait_for(lambda: _new_connections() == set(BACKENDS))
    served = long_connection()[-1].split()[1]
    other = (set(BACKENDS) - {served}).pop()
    member = members[served]

    _octavia(
        'PUT',
        f'lbaas/pools/{pool["id"]}/members/{member["id"]}',
        {'member': drain},
        200,
    )

    drained = _wait_for(lambda: _new_connections() == {other})
    assert drained, 'new connections still reach the drained member'
    count = len(long_connection())
    assert _answers_after(long_connection, count) == {f'ok {served}'}

    _octavia(
        'DELETE', f'lbaas/pools/{pool["id"]}/members/{member["id"]}', None, 204
    )

    count = len(long_connection())
    assert _answers_after(long_connection, count) == {f'ok {served}'}
    assert _new_connections() == {other}


@pytest.mark.parametrize(
    'client', [LOCAL_CLIENT[0], 'drb1'], ids=['vip_subnet', 'backend']
)
def test_vip_reached_from_its_subnet(members, client):
    reached = _wait_for(lambda: _new_connections(client) == set(BACKENDS))
    assert reached, _new_connections(client)


def test_provider_never_flushes_connections(pool, members):
    rows = ovn_nbctl(
        '--bare',
        '--columns=_uuid,options',
        'find',
        'Load_Balancer',
        f'external_ids:ovirt_lb_id={pool["loadbalancer_id"]}',
    )
    assert rows
    assert 'ct_flush' not in rows


def test_members_filtered_by_all_tags(pool, members):
    found = _octavia(
        'GET',
        f'lbaas/pools/{pool["id"]}/members'
        '?tags=ovirt-autoscaling,asg:group-0',
        None,
        200,
    )['members']
    assert [member['id'] for member in found] == [members['drb1']['id']]
    assert found[0]['tags'] == [
        'ovirt-autoscaling',
        'asg:group-0',
        'instance:drb1',
    ]
    both = _octavia(
        'GET',
        f'lbaas/pools/{pool["id"]}/members?tags=ovirt-autoscaling',
        None,
        200,
    )['members']
    assert len(both) == 2


def test_port_found_by_device_id(ports, subnet):
    found = _neutron('GET', 'ports?device_id=drb2-nic', None, 200)['ports']
    assert [port['id'] for port in found] == [ports['drb2']['id']]
    assert found[0]['fixed_ips'] == [
        {'subnet_id': subnet['id'], 'ip_address': BACKENDS['drb2']}
    ]
