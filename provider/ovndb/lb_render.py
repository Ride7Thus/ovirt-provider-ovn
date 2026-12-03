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
Derive the OVN northbound state of a load balancer from its model.

render() is a pure function of the model (see
neutron.mappers.load_balancers) and of a topology object that answers
questions about networks, subnets, routers and ports. The same function
validates a request before it is committed and computes the rows inside
the transaction (ovndb.lb_commands).
"""
from __future__ import absolute_import

from collections import namedtuple

from netaddr import IPAddress
from netaddr import IPNetwork

from neutron.mappers.load_balancers import LoadBalancerConfigError

OVN_LB_ID = 'ovirt_lb_id'
OVN_LB_PROTOCOL = 'ovirt_lb_protocol'
OVN_LB_HM_ID = 'ovirt_lb_hm_id'
OVN_LB_ROW_PREFIX = 'ovirt-lb-'

SubnetInfo = namedtuple(
    'SubnetInfo', ['id', 'cidr', 'network_id', 'router_id']
)

RowSpec = namedtuple(
    'RowSpec',
    [
        'name',
        'protocol',
        'vips',
        'health_checks',
        'ip_port_mappings',
        'options',
        'external_ids',
    ],
)

DesiredState = namedtuple('DesiredState', ['rows', 'switches', 'routers'])

EMPTY_STATE = DesiredState(rows={}, switches=frozenset(), routers=frozenset())


class Topology(object):
    """What render() needs to know about the network, see IdlTopology."""

    def subnet(self, subnet_id):
        """SubnetInfo of the subnet, None if it does not exist."""
        raise NotImplementedError()

    def router_networks(self, router_id):
        """Ids of the networks attached to the router by an interface."""
        raise NotImplementedError()

    def vip_floating_ips(self, vip_port_id):
        """[(floating ip address, router id)] associated with the port."""
        raise NotImplementedError()

    def port_by_address(self, network_id, address):
        """Name of the logical switch port holding the address, or None."""
        raise NotImplementedError()

    def health_check_port(self, subnet_id):
        """(port name, address) of the subnet's health check port or None."""
        raise NotImplementedError()

    def supports_health_checks(self):
        raise NotImplementedError()


def row_name(lb_id, protocol):
    return f'{OVN_LB_ROW_PREFIX}{lb_id}-{protocol}'


def format_endpoint(address, port):
    if IPAddress(address).version == 6:
        return f'[{address}]:{port}'
    return f'{address}:{port}'


def health_check_options(health_monitor):
    return {
        'interval': str(health_monitor['delay']),
        'timeout': str(health_monitor['timeout']),
        'success_count': str(health_monitor['max_retries']),
        'failure_count': str(health_monitor['max_retries_down']),
    }


def validate(model, topology):
    """Raise LoadBalancerConfigError if the model can not be rendered."""
    vip_subnet = topology.subnet(model['vip_subnet_id'])
    if vip_subnet is None:
        raise LoadBalancerConfigError(
            f'VIP subnet {model["vip_subnet_id"]} does not exist'
        )
    vip_version = IPAddress(model['vip_address']).version
    for pool in model['pools'].values():
        for member in pool['members'].values():
            _validate_member(member, vip_subnet, vip_version, topology)
        if pool.get('healthmonitor_id'):
            _validate_monitored_pool(pool, vip_version, topology)
    return vip_subnet


def _validate_member(member, vip_subnet, vip_version, topology):
    address = IPAddress(member['address'])
    if address.version != vip_version:
        raise LoadBalancerConfigError(
            f'Member {member["address"]} and VIP must use the same IP version'
        )
    subnet = topology.subnet(member['subnet_id'])
    if subnet is None:
        raise LoadBalancerConfigError(
            f'Member subnet {member["subnet_id"]} does not exist'
        )
    if address not in IPNetwork(subnet.cidr):
        raise LoadBalancerConfigError(
            f'Member address {member["address"]} is not in subnet '
            f'{subnet.id} ({subnet.cidr})'
        )
    if subnet.id != vip_subnet.id and (
        not subnet.router_id or subnet.router_id != vip_subnet.router_id
    ):
        raise LoadBalancerConfigError(
            f'Member subnet {subnet.id} is not reachable from VIP subnet '
            f'{vip_subnet.id}: attach both subnets to the same router'
        )


def _validate_monitored_pool(pool, vip_version, topology):
    if not topology.supports_health_checks():
        raise LoadBalancerConfigError(
            'The OVN northbound database does not support health checks'
        )
    if vip_version != 4:
        raise LoadBalancerConfigError(
            'Health monitors are supported for IPv4 load balancers only'
        )


def health_check_subnets(model):
    """Subnets that need a health check source port for this model."""
    subnets = set()
    for pool in model['pools'].values():
        if not pool.get('healthmonitor_id'):
            continue
        for member in pool['members'].values():
            subnets.add(member['subnet_id'])
    return subnets


def render(model, topology):
    """
    Compute the OVN rows (one per protocol), and the switches and routers
    they have to be attached to. A disabled or deleted (None) load balancer
    has no rows.
    """
    if not model or not model['admin_state_up']:
        return EMPTY_STATE
    vip_subnet = validate(model, topology)
    lb_id = model['id']
    vip = model['vip_address']
    floating_ips = topology.vip_floating_ips(model['vip_port_id'])

    rows = {}
    member_subnets = set()
    for _, listener in sorted(model['listeners'].items()):
        if not listener['admin_state_up']:
            continue
        protocol = listener['protocol'].lower()
        row = rows.get(protocol)
        if row is None:
            row = RowSpec(
                name=row_name(lb_id, protocol),
                protocol=protocol,
                vips={},
                health_checks={},
                ip_port_mappings={},
                # without backends, reject instead of silently dropping
                options={'reject': 'true'},
                external_ids={OVN_LB_ID: lb_id, OVN_LB_PROTOCOL: protocol},
            )
            rows[protocol] = row

        port = listener['protocol_port']
        keys = [format_endpoint(vip, port)] + [
            format_endpoint(address, port) for address, _ in floating_ips
        ]
        pool = model['pools'].get(listener.get('default_pool_id'))
        members = _active_members(pool)
        backends = ','.join(
            format_endpoint(member['address'], member['protocol_port'])
            for member in members
        )
        member_subnets.update(member['subnet_id'] for member in members)
        health_monitor = _active_health_monitor(model, pool)
        for key in keys:
            row.vips[key] = backends
            if health_monitor:
                row.health_checks[key] = health_check_options(health_monitor)
        if health_monitor:
            _add_ip_port_mappings(row, members, topology)

    if not rows:
        return EMPTY_STATE

    switches = {vip_subnet.network_id}
    routers = set()
    for subnet_id in member_subnets:
        switches.add(topology.subnet(subnet_id).network_id)
    if vip_subnet.router_id:
        # Clients on any network of the router reach the VIP through the
        # load balancer of their own switch, which OVN applies in a
        # distributed way, so it is attached to all of them.
        routers.add(vip_subnet.router_id)
        switches.update(topology.router_networks(vip_subnet.router_id))
    for _, router_id in floating_ips:
        routers.add(router_id)
    return DesiredState(
        rows=rows, switches=frozenset(switches), routers=frozenset(routers)
    )


def _active_members(pool):
    if not pool or not pool['admin_state_up']:
        return []
    return [
        member
        for _, member in sorted(pool['members'].items())
        if member['admin_state_up'] and member['weight']
    ]


def _active_health_monitor(model, pool):
    if not pool:
        return None
    health_monitor = model['healthmonitors'].get(pool.get('healthmonitor_id'))
    if health_monitor and health_monitor['admin_state_up']:
        return health_monitor
    return None


def _add_ip_port_mappings(row, members, topology):
    for member in members:
        subnet = topology.subnet(member['subnet_id'])
        port_name = topology.port_by_address(
            subnet.network_id, member['address']
        )
        source = topology.health_check_port(member['subnet_id'])
        if port_name and source:
            row.ip_port_mappings[member['address']] = (
                f'{port_name}:{source[1]}'
            )
