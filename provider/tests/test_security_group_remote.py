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
Rules whose remote group is deleted.

Group "nodes" has a rule with the group "alb" as remote group. Deleting
"alb" deletes that rule in the same transaction, as Neutron does. A rule
left behind by an earlier version (a dangling rule) is not shown and does
not break the reads of its group, and the startup sync deletes it.
"""

from __future__ import absolute_import

from types import SimpleNamespace
from uuid import UUID
import unittest.mock as mock

import pytest

from handlers.base_handler import ElementNotFoundError
from neutron.mappers.security_groups import SecurityGroupMapper
from neutron.mappers.security_groups import SecurityGroupRuleMapper
from neutron.neutron_api import NeutronApi
from ovndb.ovn_north import OvnNorth
from ovndb.ovn_security_groups import OvnSecurityGroupApi
from ovndb.revision_command import BumpSecurityGroupRevisionCommand


def group(uuid, name):
    """A port group of a security group."""
    return SimpleNamespace(
        uuid=UUID(int=uuid),
        name=f'ovirt_{name}',
        ports=[],
        external_ids={
            SecurityGroupMapper.OVN_SECURITY_GROUP_NAME: name,
            SecurityGroupMapper.OVN_SECURITY_GROUP_REV_NUMBER: '1',
        },
    )


NODES = group(1, 'nodes')
ALB = group(2, 'alb')


def rule(uuid, group, remote_group=None, match='ip4'):
    """An ACL of the group, with remote_group as remote group."""
    external_ids = {
        SecurityGroupRuleMapper.OVN_SEC_GROUP_RULE_SEC_GROUP_ID: group.name
    }
    if remote_group is not None:
        external_ids[
            SecurityGroupRuleMapper.OVN_SEC_GROUP_RULE_REMOTE_GROUP_ID
        ] = remote_group.name
    return SimpleNamespace(
        uuid=UUID(int=uuid),
        direction='to-lport',
        priority=1001,
        match=match,
        action='allow-related',
        external_ids=external_ids,
    )


FROM_ALB = rule(10, NODES, ALB, match='ip4.src == $ovirt_alb_ip4')
PLAIN = rule(11, NODES)
ALB_SELF = rule(12, ALB, ALB, match='ip4.src == $ovirt_alb_ip4')


def make_north(groups, rules):
    """An OvnNorth on an NB with these port groups and ACLs."""
    north = object.__new__(OvnNorth)
    north.idl = mock.MagicMock()
    north._ovn_sec_group_api = OvnSecurityGroupApi(north.idl)
    by_id = {}
    for group in groups:
        by_id[group.name] = group
        by_id[str(group.uuid)] = group

    def lookup(group_id):
        if group_id not in by_id:
            raise ElementNotFoundError(f'Security Group {group_id}')
        return by_id[group_id]

    north.get_security_group = mock.Mock(side_effect=lookup)
    north.list_security_group_rules = mock.Mock(
        side_effect=lambda sec_group=None: [
            r
            for r in rules
            if sec_group is None
            or r.external_ids[
                SecurityGroupRuleMapper.OVN_SEC_GROUP_RULE_SEC_GROUP_ID
            ]
            == sec_group.name
        ]
    )
    return north


def committed(execute_in_transaction):
    """The commands of the only transaction."""
    execute_in_transaction.assert_called_once()
    return execute_in_transaction.call_args[0][1]


class TestDeleteGroup(object):
    def test_deletes_the_rules_of_other_groups_that_refer_to_it(self):
        north = make_north([NODES, ALB], [FROM_ALB, PLAIN, ALB_SELF])
        with mock.patch(
            'ovn_connection.execute_in_transaction'
        ) as execute_in_transaction:
            north.remove_security_group(str(ALB.uuid))

        commands = committed(execute_in_transaction)
        assert commands[0] is north.idl.pg_del.return_value
        north.idl.pg_del.assert_called_once_with(str(ALB.uuid))
        north.idl.pg_acl_del.assert_called_once_with(
            NODES.name,
            FROM_ALB.direction,
            FROM_ALB.priority,
            FROM_ALB.match,
        )
        assert commands[1] is north.idl.pg_acl_del.return_value
        assert isinstance(commands[2], BumpSecurityGroupRevisionCommand)
        assert commands[2].security_group_id == NODES.name
        assert len(commands) == 3

    def test_without_referring_rules_deletes_only_the_group(self):
        north = make_north([NODES, ALB], [PLAIN, ALB_SELF])
        with mock.patch(
            'ovn_connection.execute_in_transaction'
        ) as execute_in_transaction:
            north.remove_security_group(str(ALB.uuid))

        assert committed(execute_in_transaction) == [
            north.idl.pg_del.return_value
        ]
        north.idl.pg_acl_del.assert_not_called()


class TestDanglingRules(object):
    def test_are_the_rules_whose_remote_group_is_gone(self):
        north = make_north([NODES], [FROM_ALB, PLAIN])
        assert north.list_dangling_security_group_rules() == [FROM_ALB]

    def test_are_deleted_in_one_transaction(self):
        north = make_north([NODES], [FROM_ALB, PLAIN])
        with mock.patch(
            'ovn_connection.execute_in_transaction'
        ) as execute_in_transaction:
            assert north.remove_dangling_security_group_rules() == [FROM_ALB]

        commands = committed(execute_in_transaction)
        north.idl.pg_acl_del.assert_called_once_with(
            NODES.name,
            FROM_ALB.direction,
            FROM_ALB.priority,
            FROM_ALB.match,
        )
        assert commands[0] is north.idl.pg_acl_del.return_value
        assert commands[1].security_group_id == NODES.name

    def test_nothing_to_delete_commits_nothing(self):
        north = make_north([NODES, ALB], [FROM_ALB, PLAIN])
        with mock.patch(
            'ovn_connection.execute_in_transaction'
        ) as execute_in_transaction:
            assert north.remove_dangling_security_group_rules() == []
        execute_in_transaction.assert_not_called()


def make_api(groups, rules):
    """A NeutronApi on make_north(), with security groups supported."""
    api = object.__new__(NeutronApi)
    api.ovn_north = make_north(groups, rules)
    api.idl = mock.MagicMock()
    api.idl.tables = {'Port_Group': None}
    api.security_group_support = True
    api.assure_default_security_group = mock.Mock(return_value=None)
    return api


class TestReadsWithADanglingRule(object):
    def test_the_group_is_shown_without_the_rule(self):
        api = make_api([NODES], [FROM_ALB, PLAIN])
        group = api.get_security_group(str(NODES.uuid))
        assert [r['id'] for r in group['security_group_rules']] == [
            str(PLAIN.uuid)
        ]

    def test_the_list_of_groups_is_served(self):
        api = make_api([NODES], [FROM_ALB, PLAIN])
        api.ovn_north.list_security_groups = mock.Mock(return_value=[NODES])
        groups = api.list_security_groups()
        assert [g['id'] for g in groups] == [str(NODES.uuid)]

    def test_the_list_of_rules_leaves_it_out(self):
        api = make_api([NODES], [FROM_ALB, PLAIN])
        api.ovn_north.list_security_groups = mock.Mock(return_value=[NODES])
        assert [r['id'] for r in api.list_security_group_rules()] == [
            str(PLAIN.uuid)
        ]

    def test_reading_the_rule_is_not_found(self):
        api = make_api([NODES], [FROM_ALB, PLAIN])
        api.ovn_north.get_security_group_rule = mock.Mock(
            return_value=FROM_ALB
        )
        with pytest.raises(ElementNotFoundError) as e:
            api.get_security_group_rule(str(FROM_ALB.uuid))
        assert str(FROM_ALB.uuid) in str(e.value)

    def test_a_rule_with_an_existing_remote_group_is_shown(self):
        api = make_api([NODES, ALB], [FROM_ALB, PLAIN])
        group = api.get_security_group(str(NODES.uuid))
        rules = {r['id']: r for r in group['security_group_rules']}
        assert rules[str(FROM_ALB.uuid)]['remote_group_id'] == str(ALB.uuid)

    def test_startup_sync_returns_the_deleted_rule_ids(self):
        api = make_api([NODES], [FROM_ALB, PLAIN])
        with mock.patch('ovn_connection.execute_in_transaction'):
            assert api.remove_dangling_security_group_rules() == [
                str(FROM_ALB.uuid)
            ]

    def test_startup_sync_without_security_groups_does_nothing(self):
        api = make_api([NODES], [FROM_ALB, PLAIN])
        api.security_group_support = False
        with mock.patch(
            'ovn_connection.execute_in_transaction'
        ) as execute_in_transaction:
            assert api.remove_dangling_security_group_rules() == []
        execute_in_transaction.assert_not_called()
