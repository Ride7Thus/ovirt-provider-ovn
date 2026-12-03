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

from unittest import mock

import pytest

import neutron.mappers.load_balancers as lbm
from neutron.mappers.base import RestDataError
from tests.test_lb_render import add_health_monitor
from tests.test_lb_render import make_model


def listener_body(**extra):
    body = {'loadbalancer_id': 'lb1', 'protocol': 'TCP', 'protocol_port': 80}
    body.update(extra)
    return body


class TestValidateBody(object):
    def _create(self, spec, body):
        return lbm.validate_body('x', spec, body, create=True)

    def test_defaults(self):
        values = self._create(lbm.LISTENER_FIELDS, listener_body())
        assert values['name'] == ''
        assert values['admin_state_up'] is True
        assert values['tags'] == []
        assert values['default_pool_id'] is None
        assert values['timeout_client_data'] == 50000
        # not stored: given by the URL or only accepted
        assert 'loadbalancer_id' not in values
        assert 'connection_limit' not in values
        assert 'insert_headers' not in values

    def test_default_list_is_a_copy(self):
        first = self._create(lbm.LISTENER_FIELDS, listener_body())
        first['tags'].append('x')
        second = self._create(lbm.LISTENER_FIELDS, listener_body())
        assert second['tags'] == []

    def test_mandatory(self):
        with pytest.raises(RestDataError):
            self._create(lbm.LISTENER_FIELDS, {'protocol': 'TCP'})

    def test_unknown_attribute(self):
        with pytest.raises(RestDataError):
            self._create(lbm.LISTENER_FIELDS, listener_body(foo=1))

    @pytest.mark.parametrize(
        'extra',
        [
            {'protocol': 'HTTP'},
            {'connection_limit': 100},
            {'insert_headers': {'X-Forwarded-For': 'true'}},
            {'default_tls_container_ref': 'ref'},
            {'allowed_cidrs': ['10.0.0.0/8']},
        ],
    )
    def test_unsupported_values(self, extra):
        with pytest.raises(lbm.LoadBalancerConfigError):
            self._create(lbm.LISTENER_FIELDS, listener_body(**extra))

    @pytest.mark.parametrize(
        'extra',
        [
            {'connection_limit': -1},
            {'insert_headers': {}},
            {'sni_container_refs': []},
            {'client_authentication': 'NONE'},
            {'default_tls_container_ref': None},
        ],
    )
    def test_neutral_values_accepted(self, extra):
        self._create(lbm.LISTENER_FIELDS, listener_body(**extra))

    @pytest.mark.parametrize(
        'extra',
        [
            {'protocol': 'FTP'},
            {'protocol_port': 0},
            {'protocol_port': 70000},
            {'protocol_port': '80'},
            {'admin_state_up': 'yes'},
            {'admin_state_up': None},
            {'tags': [1]},
        ],
    )
    def test_invalid_values(self, extra):
        with pytest.raises(RestDataError):
            self._create(lbm.LISTENER_FIELDS, listener_body(**extra))

    def test_update_of_create_only_field(self):
        with pytest.raises(RestDataError):
            lbm.validate_body(
                'listener',
                lbm.LISTENER_FIELDS,
                {'protocol_port': 81},
                create=False,
            )

    def test_update_keeps_missing_fields(self):
        values = lbm.validate_body(
            'listener', lbm.LISTENER_FIELDS, {'name': 'n'}, create=False
        )
        assert values == {'name': 'n'}

    def test_load_balancer_provider(self):
        self._create(lbm.LOAD_BALANCER_FIELDS, {'provider': 'ovn'})
        with pytest.raises(lbm.LoadBalancerConfigError):
            self._create(lbm.LOAD_BALANCER_FIELDS, {'provider': 'amphora'})

    def test_round_robin_not_supported(self):
        with pytest.raises(lbm.LoadBalancerConfigError):
            self._create(
                lbm.POOL_FIELDS,
                {'protocol': 'TCP', 'lb_algorithm': 'ROUND_ROBIN'},
            )

    def test_member_weight(self):
        body = {'address': '10.0.0.1', 'protocol_port': 80}
        assert self._create(lbm.MEMBER_FIELDS, body)['weight'] == 1
        self._create(lbm.MEMBER_FIELDS, dict(body, weight=0))
        with pytest.raises(RestDataError):
            self._create(lbm.MEMBER_FIELDS, dict(body, weight=10))

    def test_member_address(self):
        with pytest.raises(RestDataError):
            self._create(
                lbm.MEMBER_FIELDS, {'address': '10.0.0', 'protocol_port': 80}
            )

    def test_health_monitor_timing(self):
        with pytest.raises(RestDataError):
            lbm.validate_health_monitor_timing({'delay': 2, 'timeout': 3})
        lbm.validate_health_monitor_timing({'delay': 3, 'timeout': 3})

    def test_duplicate_tags(self):
        with pytest.raises(RestDataError):
            lbm.validate_tags({'tags': ['a', 'a']})


@mock.patch('neutron.mappers.load_balancers.tenant_id', return_value='t1')
class TestToRest(object):
    def _model(self):
        model = add_health_monitor(make_model())
        for name in ('name', 'description', 'created_at', 'updated_at'):
            model[name] = None
        return model

    def test_load_balancer(self, tenant_id):
        model = self._model()
        rest = lbm.load_balancer_to_rest(model, {'lb1': 'ONLINE'})
        assert rest['id'] == 'lb1'
        assert rest['provider'] == 'ovn'
        assert rest['provisioning_status'] == 'ACTIVE'
        assert rest['operating_status'] == 'ONLINE'
        assert rest['project_id'] == 't1'
        assert rest['listeners'] == [{'id': 'l80'}]
        assert rest['pools'] == [{'id': 'p1'}]
        assert rest['vip_port_id'] == 'vip-port'

    def test_pool_references(self, tenant_id):
        model = self._model()
        rest = lbm.pool_to_rest(model, model['pools']['p1'], {})
        assert rest['listeners'] == [{'id': 'l80'}]
        assert rest['loadbalancers'] == [{'id': 'lb1'}]
        assert rest['members'] == [{'id': 'm1'}, {'id': 'm2'}]
        assert rest['healthmonitor_id'] == 'hm1'

    def test_health_monitor(self, tenant_id):
        model = self._model()
        rest = lbm.health_monitor_to_rest(model['healthmonitors']['hm1'], {})
        assert rest['pools'] == [{'id': 'p1'}]
        assert rest['url_path'] is None

    def test_status_tree(self, tenant_id):
        model = self._model()
        statuses = lbm.compute_operating_statuses(model, None)
        tree = lbm.status_tree(model, statuses)['statuses']['loadbalancer']
        assert tree['operating_status'] == 'ONLINE'
        pool = tree['listeners'][0]['pools'][0]
        assert pool['health_monitor']['id'] == 'hm1'
        assert [m['address'] for m in pool['members']] == [
            '10.0.1.10',
            '10.0.2.10',
        ]


class TestOperatingStatus(object):
    def test_without_monitor(self):
        statuses = lbm.compute_operating_statuses(make_model(), None)
        assert statuses['m1'] == 'NO_MONITOR'
        assert statuses['p1'] == 'ONLINE'
        assert statuses['l80'] == 'ONLINE'
        assert statuses['lb1'] == 'ONLINE'

    def test_monitored_without_monitor_results(self):
        model = add_health_monitor(make_model())
        statuses = lbm.compute_operating_statuses(model, None)
        assert statuses['m1'] == 'ONLINE'
        assert statuses['hm1'] == 'ONLINE'

    def test_monitor_results(self):
        model = add_health_monitor(make_model())
        results = {'10.0.1.10': 'online', '10.0.2.10': 'offline'}
        statuses = lbm.compute_operating_statuses(
            model, lambda pool, member: results.get(member['address'])
        )
        assert statuses['m1'] == 'ONLINE'
        assert statuses['m2'] == 'ERROR'
        assert statuses['p1'] == 'DEGRADED'
        assert statuses['l80'] == 'DEGRADED'
        assert statuses['lb1'] == 'DEGRADED'

    def test_all_members_down(self):
        model = add_health_monitor(make_model())
        statuses = lbm.compute_operating_statuses(
            model, lambda pool, member: 'offline'
        )
        assert statuses['p1'] == 'ERROR'

    def test_not_yet_monitored(self):
        model = add_health_monitor(make_model())
        statuses = lbm.compute_operating_statuses(
            model, lambda pool, member: None
        )
        assert statuses['m1'] == 'NO_MONITOR'

    def test_admin_down(self):
        model = make_model(admin_state_up=False)
        model['pools']['p1']['members']['m1']['admin_state_up'] = False
        statuses = lbm.compute_operating_statuses(model, None)
        assert statuses['lb1'] == 'OFFLINE'
        assert statuses['l80'] == 'OFFLINE'
        assert statuses['p1'] == 'OFFLINE'
        assert statuses['m1'] == 'OFFLINE'


class TestFilter(object):
    ITEMS = [
        {
            'id': '1',
            'name': 'a',
            'admin_state_up': True,
            'protocol_port': 80,
            'loadbalancers': [{'id': 'lb1'}],
            'tags': ['x', 'y'],
            'default_pool_id': None,
        },
        {
            'id': '2',
            'name': 'b',
            'admin_state_up': False,
            'protocol_port': 443,
            'loadbalancers': [{'id': 'lb2'}],
            'tags': ['y'],
            'default_pool_id': 'p1',
        },
    ]

    def _ids(self, query):
        return [item['id'] for item in lbm.filter_items(self.ITEMS, query)]

    @pytest.mark.parametrize(
        'query,expected',
        [
            ({'name': ['a']}, ['1']),
            ({'admin_state_up': ['False']}, ['2']),
            ({'protocol_port': ['443']}, ['2']),
            ({'loadbalancer_id': ['lb1']}, ['1']),
            ({'tags': ['x,y']}, ['1']),
            ({'tags-any': ['y']}, ['1', '2']),
            ({'limit': ['1'], 'sort_key': ['name']}, ['1', '2']),
            ({'unknown': ['x']}, []),
        ],
    )
    def test_filter(self, query, expected):
        assert self._ids(query) == expected

    def test_exceptions(self):
        items = lbm.filter_items(self.ITEMS, {'foo': ['x']}, ['foo'])
        assert len(items) == 2
