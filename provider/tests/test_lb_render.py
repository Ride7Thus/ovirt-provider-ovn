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
from __future__ import absolute_import

import copy

import pytest

from neutron.mappers.load_balancers import LoadBalancerConfigError
from ovndb import lb_render
from ovndb.lb_render import SubnetInfo

LB_ID = 'lb1'
VIP = '10.0.1.2'
VIP_PORT = 'vip-port'
ROUTER = 'router-1'
NET_A, NET_B, NET_C, NET_EXT = 'net-a', 'net-b', 'net-c', 'net-ext'
SUB_A, SUB_B, SUB_C, SUB_ISOLATED = 'sub-a', 'sub-b', 'sub-c', 'sub-iso'


class FakeTopology(lb_render.Topology):
    def __init__(self, floating_ips=(), health_checks=True):
        self.subnets = {
            SUB_A: SubnetInfo(SUB_A, '10.0.1.0/24', NET_A, ROUTER),
            SUB_B: SubnetInfo(SUB_B, '10.0.2.0/24', NET_B, ROUTER),
            SUB_C: SubnetInfo(SUB_C, '10.0.3.0/24', NET_C, ROUTER),
            SUB_ISOLATED: SubnetInfo(
                SUB_ISOLATED, '10.0.9.0/24', 'net-iso', None
            ),
            'sub-v6': SubnetInfo('sub-v6', 'fd00::/64', 'net-v6', None),
        }
        self.floating_ips = list(floating_ips)
        self.health_checks = health_checks
        self.ports = {
            (NET_A, '10.0.1.10'): 'port-a10',
            (NET_B, '10.0.2.10'): 'port-b10',
        }
        self.hm_ports = {SUB_A: ('hm-a', '10.0.1.3')}

    def subnet(self, subnet_id):
        return self.subnets.get(subnet_id)

    def router_networks(self, router_id):
        return {
            s.network_id
            for s in self.subnets.values()
            if s.router_id == router_id
        }

    def vip_floating_ips(self, vip_port_id):
        assert vip_port_id == VIP_PORT
        return self.floating_ips

    def port_by_address(self, network_id, address):
        return self.ports.get((network_id, address))

    def health_check_port(self, subnet_id):
        return self.hm_ports.get(subnet_id)

    def supports_health_checks(self):
        return self.health_checks


def member(member_id, address, port=8080, subnet=SUB_A, **extra):
    data = {
        'id': member_id,
        'address': address,
        'protocol_port': port,
        'subnet_id': subnet,
        'admin_state_up': True,
        'weight': 1,
    }
    data.update(extra)
    return data


def make_model(**extra):
    model = {
        'id': LB_ID,
        'admin_state_up': True,
        'vip_address': VIP,
        'vip_subnet_id': SUB_A,
        'vip_network_id': NET_A,
        'vip_port_id': VIP_PORT,
        'listeners': {
            'l80': {
                'id': 'l80',
                'protocol': 'TCP',
                'protocol_port': 80,
                'admin_state_up': True,
                'default_pool_id': 'p1',
            }
        },
        'pools': {
            'p1': {
                'id': 'p1',
                'protocol': 'TCP',
                'lb_algorithm': 'SOURCE_IP_PORT',
                'admin_state_up': True,
                'healthmonitor_id': None,
                'members': {
                    'm1': member('m1', '10.0.1.10'),
                    'm2': member('m2', '10.0.2.10', subnet=SUB_B),
                },
            }
        },
        'healthmonitors': {},
    }
    model.update(extra)
    return model


def add_health_monitor(model, admin_state_up=True):
    model['healthmonitors']['hm1'] = {
        'id': 'hm1',
        'pool_id': 'p1',
        'type': 'TCP',
        'delay': 5,
        'timeout': 3,
        'max_retries': 2,
        'max_retries_down': 3,
        'admin_state_up': admin_state_up,
    }
    model['pools']['p1']['healthmonitor_id'] = 'hm1'
    return model


class TestRender(object):
    def test_one_row_per_protocol(self):
        model = make_model()
        model['listeners']['l53'] = {
            'id': 'l53',
            'protocol': 'UDP',
            'protocol_port': 53,
            'admin_state_up': True,
            'default_pool_id': None,
        }
        state = lb_render.render(model, FakeTopology())
        assert set(state.rows) == {'tcp', 'udp'}
        tcp = state.rows['tcp']
        assert tcp.name == 'ovirt-lb-lb1-tcp'
        assert tcp.vips == {'10.0.1.2:80': '10.0.1.10:8080,10.0.2.10:8080'}
        assert tcp.external_ids == {
            'ovirt_lb_id': LB_ID,
            'ovirt_lb_protocol': 'tcp',
        }
        assert tcp.options == {'reject': 'true'}
        # a listener without pool rejects connections
        assert state.rows['udp'].vips == {'10.0.1.2:53': ''}

    def test_attachments(self):
        state = lb_render.render(make_model(), FakeTopology())
        # all networks of the VIP router, not the isolated one
        assert state.switches == {NET_A, NET_B, NET_C}
        assert state.routers == {ROUTER}

    def test_floating_ip_is_an_extra_vip(self):
        topology = FakeTopology(floating_ips=[('172.16.0.5', 'gw-router')])
        state = lb_render.render(make_model(), topology)
        assert set(state.rows['tcp'].vips) == {
            '10.0.1.2:80',
            '172.16.0.5:80',
        }
        assert 'gw-router' in state.routers

    def test_disabled_members_are_left_out(self):
        model = make_model()
        model['pools']['p1']['members']['m1']['admin_state_up'] = False
        model['pools']['p1']['members']['m2']['weight'] = 0
        state = lb_render.render(model, FakeTopology())
        assert state.rows['tcp'].vips == {'10.0.1.2:80': ''}

    def test_disabled_pool_has_no_members(self):
        model = make_model()
        model['pools']['p1']['admin_state_up'] = False
        state = lb_render.render(model, FakeTopology())
        assert state.rows['tcp'].vips == {'10.0.1.2:80': ''}

    def test_disabled_listener_has_no_key(self):
        model = make_model()
        model['listeners']['l80']['admin_state_up'] = False
        assert lb_render.render(model, FakeTopology()) == lb_render.EMPTY_STATE

    @pytest.mark.parametrize(
        'model',
        [None, make_model(admin_state_up=False), make_model(listeners={})],
    )
    def test_nothing_to_render(self, model):
        assert lb_render.render(model, FakeTopology()) == lb_render.EMPTY_STATE

    def test_health_check(self):
        model = add_health_monitor(make_model())
        topology = FakeTopology(floating_ips=[('172.16.0.5', 'gw-router')])
        row = lb_render.render(model, topology).rows['tcp']
        options = {
            'interval': '5',
            'timeout': '3',
            'success_count': '2',
            'failure_count': '3',
        }
        assert row.health_checks == {
            '10.0.1.2:80': options,
            '172.16.0.5:80': options,
        }
        # m2 has no health check port on its subnet yet
        assert row.ip_port_mappings == {'10.0.1.10': 'port-a10:10.0.1.3'}

    def test_disabled_health_monitor(self):
        model = add_health_monitor(make_model(), admin_state_up=False)
        row = lb_render.render(model, FakeTopology()).rows['tcp']
        assert row.health_checks == {}
        assert row.ip_port_mappings == {}

    def test_health_check_subnets(self):
        model = add_health_monitor(make_model())
        assert lb_render.health_check_subnets(model) == {SUB_A, SUB_B}
        assert lb_render.health_check_subnets(make_model()) == set()

    def test_ipv6_endpoints(self):
        assert lb_render.format_endpoint('fd00::5', 80) == '[fd00::5]:80'
        assert lb_render.format_endpoint('10.0.0.1', 80) == '10.0.0.1:80'


class TestValidate(object):
    def _check_rejected(self, model, topology=None):
        with pytest.raises(LoadBalancerConfigError):
            lb_render.validate(model, topology or FakeTopology())

    def test_valid(self):
        assert lb_render.validate(make_model(), FakeTopology()).id == SUB_A

    def test_unknown_vip_subnet(self):
        self._check_rejected(make_model(vip_subnet_id='nope'))

    def test_member_not_routed_to_vip(self):
        model = make_model()
        model['pools']['p1']['members']['m3'] = member(
            'm3', '10.0.9.10', subnet=SUB_ISOLATED
        )
        self._check_rejected(model)

    def test_member_outside_its_subnet(self):
        model = make_model()
        model['pools']['p1']['members']['m3'] = member(
            'm3', '10.0.2.10', subnet=SUB_A
        )
        self._check_rejected(model)

    def test_member_ip_version_differs(self):
        model = make_model()
        model['pools']['p1']['members']['m3'] = member(
            'm3', 'fd00::10', subnet='sub-v6'
        )
        self._check_rejected(model)

    def test_health_checks_not_supported_by_ovn(self):
        model = add_health_monitor(make_model())
        self._check_rejected(model, FakeTopology(health_checks=False))

    def test_health_checks_ipv4_only(self):
        model = add_health_monitor(make_model(vip_address='fd00::2'))
        model['vip_subnet_id'] = 'sub-v6'
        model['pools']['p1']['members'] = {
            'm1': member('m1', 'fd00::10', subnet='sub-v6')
        }
        self._check_rejected(model)

    def test_model_is_not_changed(self):
        model = add_health_monitor(make_model())
        before = copy.deepcopy(model)
        lb_render.render(model, FakeTopology())
        assert model == before
