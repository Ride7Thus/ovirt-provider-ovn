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

from types import SimpleNamespace
import threading
import time

import pytest

from auth import Timeout
from handlers.base_handler import BadRequestError
from handlers.base_handler import ElementNotFoundError
from neutron.sg_rule_batcher import AddRuleChange
from neutron.sg_rule_batcher import DeleteRuleChange
from neutron.sg_rule_batcher import SecurityGroupRuleBatcher

GROUP_A = 'group-a'
GROUP_B = 'group-b'


def acl_command(match, direction='to-lport', priority=1001):
    return SimpleNamespace(direction=direction, priority=priority, match=match)


class FakeOvnNorth(object):
    """Records the commits instead of talking to OVSDB."""

    def __init__(
        self,
        existing_acls=(),
        fail_batches=False,
        failing_commands=(),
        commit_delay=0,
        missing_groups=(),
    ):
        self.existing_acls = list(existing_acls)
        self.fail_batches = fail_batches
        self.failing_commands = list(failing_commands)
        self.commit_delay = commit_delay
        self.missing_groups = missing_groups
        self.commits = []
        self.active_commits = {}
        self.max_active_commits = {}
        self._lock = threading.Lock()

    def get_security_group(self, security_group_id):
        if security_group_id in self.missing_groups:
            raise ElementNotFoundError('no such group')
        return SimpleNamespace(uuid=security_group_id, acls=self.existing_acls)

    def commit_security_group_changes(self, security_group_id, commands):
        with self._lock:
            self.commits.append((security_group_id, list(commands)))
            active = self.active_commits.get(security_group_id, 0) + 1
            self.active_commits[security_group_id] = active
            self.max_active_commits[security_group_id] = max(
                active, self.max_active_commits.get(security_group_id, 0)
            )
        try:
            time.sleep(self.commit_delay)
            if self.fail_batches and len(commands) > 1:
                raise RuntimeError('transaction failed')
            for command in commands:
                if any(command is c for c in self.failing_commands):
                    raise RuntimeError('ACL already exists')
            return ['row:' + str(command.match) for command in commands]
        finally:
            with self._lock:
                self.active_commits[security_group_id] -= 1

    def commits_of(self, security_group_id):
        return [cmds for key, cmds in self.commits if key == security_group_id]


def submit_in_parallel(batcher, ovn_north, requests):
    """Submit (group, change) pairs from parallel threads.

    Returns, per request, ('ok', result) or ('error', exception).
    """
    outcomes = [None] * len(requests)
    start = threading.Barrier(len(requests))

    def run(index, group, change):
        start.wait()
        try:
            outcomes[index] = (
                'ok',
                batcher.submit(ovn_north, group, change),
            )
        except Exception as e:
            outcomes[index] = ('error', e)

    threads = [
        threading.Thread(target=run, args=(i, group, change))
        for i, (group, change) in enumerate(requests)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    return outcomes


def batcher(window=0.3, max_wait=5, max_size=100, **kwargs):
    return SecurityGroupRuleBatcher(
        window=window, max_wait=max_wait, max_size=max_size, **kwargs
    )


class TestSecurityGroupRuleBatcher(object):
    def test_parallel_changes_of_a_group_are_committed_once(self):
        ovn_north = FakeOvnNorth()
        changes = [AddRuleChange(acl_command('m%d' % i)) for i in range(10)]

        outcomes = submit_in_parallel(
            batcher(), ovn_north, [(GROUP_A, c) for c in changes]
        )

        assert len(ovn_north.commits) == 1
        assert len(ovn_north.commits[0][1]) == 10
        assert outcomes == [('ok', 'row:m%d' % i) for i in range(10)]

    def test_groups_are_committed_independently(self):
        ovn_north = FakeOvnNorth()
        requests = [
            (group, AddRuleChange(acl_command('%s-%d' % (group, i))))
            for group in (GROUP_A, GROUP_B)
            for i in range(5)
        ]

        outcomes = submit_in_parallel(batcher(), ovn_north, requests)

        assert len(ovn_north.commits_of(GROUP_A)) == 1
        assert len(ovn_north.commits_of(GROUP_B)) == 1
        assert all(kind == 'ok' for kind, _ in outcomes)

    def test_duplicate_in_batch_fails_only_the_duplicate(self):
        ovn_north = FakeOvnNorth()
        changes = [
            AddRuleChange(acl_command('same')),
            AddRuleChange(acl_command('same')),
            AddRuleChange(acl_command('other')),
        ]

        outcomes = submit_in_parallel(
            batcher(), ovn_north, [(GROUP_A, c) for c in changes]
        )

        assert len(ovn_north.commits) == 1
        assert len(ovn_north.commits[0][1]) == 2
        same_outcomes = sorted(kind for kind, _ in outcomes[:2])
        assert same_outcomes == ['error', 'ok']
        error = next(e for kind, e in outcomes[:2] if kind == 'error')
        assert isinstance(error, BadRequestError)
        assert outcomes[2] == ('ok', 'row:other')

    def test_existing_rule_is_rejected_before_the_transaction(self):
        ovn_north = FakeOvnNorth(existing_acls=[acl_command('exists')])
        changes = [
            AddRuleChange(acl_command('exists')),
            AddRuleChange(acl_command('new')),
        ]

        outcomes = submit_in_parallel(
            batcher(), ovn_north, [(GROUP_A, c) for c in changes]
        )

        assert outcomes[0][0] == 'error'
        assert isinstance(outcomes[0][1], BadRequestError)
        assert outcomes[1] == ('ok', 'row:new')
        assert [len(cmds) for _, cmds in ovn_north.commits] == [1]

    def test_failed_batch_is_applied_one_by_one(self):
        changes = [AddRuleChange(acl_command('m%d' % i)) for i in range(4)]
        ovn_north = FakeOvnNorth(
            fail_batches=True, failing_commands=[changes[2].command]
        )

        outcomes = submit_in_parallel(
            batcher(), ovn_north, [(GROUP_A, c) for c in changes]
        )

        # one failed batch, then one transaction per change
        assert [len(cmds) for _, cmds in ovn_north.commits] == [4, 1, 1, 1, 1]
        assert outcomes[0] == ('ok', 'row:m0')
        assert outcomes[1] == ('ok', 'row:m1')
        assert outcomes[2][0] == 'error'
        assert isinstance(outcomes[2][1], BadRequestError)
        assert outcomes[3] == ('ok', 'row:m3')

    def test_single_change_error_is_returned_to_its_request(self):
        change = AddRuleChange(acl_command('m'))
        ovn_north = FakeOvnNorth(failing_commands=[change.command])

        with pytest.raises(BadRequestError):
            batcher(window=0).submit(ovn_north, GROUP_A, change)
        assert len(ovn_north.commits) == 1

    def test_missing_group_fails_every_change(self):
        ovn_north = FakeOvnNorth(missing_groups=(GROUP_A,))
        changes = [AddRuleChange(acl_command('m%d' % i)) for i in range(3)]

        outcomes = submit_in_parallel(
            batcher(), ovn_north, [(GROUP_A, c) for c in changes]
        )

        assert all(kind == 'error' for kind, _ in outcomes)
        assert all(isinstance(e, ElementNotFoundError) for _, e in outcomes)
        assert ovn_north.commits == []

    def test_deleting_a_rule_twice_deletes_it_once(self):
        ovn_north = FakeOvnNorth()
        command = acl_command('m')
        changes = [
            DeleteRuleChange(command, 'rule-1'),
            DeleteRuleChange(command, 'rule-1'),
        ]

        outcomes = submit_in_parallel(
            batcher(), ovn_north, [(GROUP_A, c) for c in changes]
        )

        assert [len(cmds) for _, cmds in ovn_north.commits] == [1]
        assert all(kind == 'ok' for kind, _ in outcomes)

    def test_full_batch_is_committed_without_waiting_for_the_window(self):
        ovn_north = FakeOvnNorth()
        changes = [AddRuleChange(acl_command('m%d' % i)) for i in range(3)]

        started = time.monotonic()
        submit_in_parallel(
            batcher(window=5, max_wait=10, max_size=3),
            ovn_north,
            [(GROUP_A, c) for c in changes],
        )

        assert time.monotonic() - started < 2
        assert [len(cmds) for _, cmds in ovn_north.commits] == [3]

    def test_max_wait_limits_a_steady_stream(self):
        ovn_north = FakeOvnNorth()
        rules_batcher = batcher(window=0.2, max_wait=0.5)
        outcomes = []

        def submit(i):
            outcomes.append(
                rules_batcher.submit(
                    ovn_north, GROUP_A, AddRuleChange(acl_command('m%d' % i))
                )
            )

        threads = []
        for i in range(12):
            thread = threading.Thread(target=submit, args=(i,))
            thread.start()
            threads.append(thread)
            time.sleep(0.1)  # always within the window
        for thread in threads:
            thread.join(10)

        assert len(outcomes) == 12
        assert len(ovn_north.commits) > 1

    def test_batches_of_a_group_never_commit_concurrently(self):
        ovn_north = FakeOvnNorth(commit_delay=0.2)
        changes = [AddRuleChange(acl_command('m%d' % i)) for i in range(6)]

        outcomes = submit_in_parallel(
            batcher(window=0, max_size=2),
            ovn_north,
            [(GROUP_A, c) for c in changes],
        )

        assert all(kind == 'ok' for kind, _ in outcomes)
        assert len(ovn_north.commits) >= 3
        assert ovn_north.max_active_commits[GROUP_A] == 1

    def test_follower_times_out_when_no_result_arrives(self):
        release = threading.Event()

        class BlockingOvnNorth(FakeOvnNorth):
            def commit_security_group_changes(self, key, commands):
                release.wait(10)
                return [None] * len(commands)

        ovn_north = BlockingOvnNorth()
        rules_batcher = batcher(window=0.2, wait_timeout=0.5)
        leader = threading.Thread(
            target=rules_batcher.submit,
            args=(ovn_north, GROUP_A, AddRuleChange(acl_command('a'))),
        )
        leader.start()
        time.sleep(0.05)
        try:
            with pytest.raises(Timeout):
                rules_batcher.submit(
                    ovn_north, GROUP_A, AddRuleChange(acl_command('b'))
                )
        finally:
            release.set()
            leader.join(10)
