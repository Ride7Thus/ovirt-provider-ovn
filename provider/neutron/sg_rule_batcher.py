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

"""Group commit of security group rule changes.

Clients such as the Terraform openstack provider create and delete the rules
of one security group with many parallel requests. Instead of one OVSDB
transaction (and one revision bump) per request, the requests that arrive
for the same group within a short window are applied in a single
transaction:

- every request thread puts its change into the open batch of its group
  and waits, keeping its HTTP connection open;
- the thread that opened the batch (the leader) waits until no new change
  arrived for `window` seconds, at most `max_wait` seconds after the batch
  was opened, or until the batch holds `max_size` changes;
- the leader commits all changes plus one revision bump in one transaction,
  then wakes every waiting thread with its own result or error.

Batches of one group are committed strictly one after the other, batches of
different groups in parallel. If the batch transaction fails, its changes
are applied one by one, so that only the faulty request gets an error.
"""

from __future__ import absolute_import

import logging
import threading
import time

from auth import Timeout
from handlers.base_handler import BadRequestError
from ovirt_provider_config_common import sg_rule_batch_max_size
from ovirt_provider_config_common import sg_rule_batch_max_wait_ms
from ovirt_provider_config_common import sg_rule_batch_window_ms

# A leader always wakes its followers, since every OVSDB commit times out
# on its own. This is only a safety net against a lost wake-up.
DEFAULT_WAIT_TIMEOUT = 600


class RuleChange(object):
    """One request's change, waiting to be committed."""

    def __init__(self, command, key):
        self.command = command
        self.key = key
        self.result = None
        self.error = None
        self.completed = False
        self.followers = []
        self.done = threading.Event()

    def complete(self, result=None, error=None):
        self.result = result
        self.error = error
        self.completed = True

    def translate_error(self, error):
        return error

    def duplicate_of(self, change):
        """Called when an equal change is already part of the batch."""
        raise NotImplementedError

    def already_exists_error(self):
        raise NotImplementedError


class AddRuleChange(RuleChange):
    def __init__(self, command):
        super(AddRuleChange, self).__init__(
            command,
            ('add', command.direction, command.priority, command.match),
        )

    def translate_error(self, error):
        # pg_acl_add raises RuntimeError when the ACL already exists
        if isinstance(error, RuntimeError):
            return BadRequestError(error)
        return error

    def duplicate_of(self, change):
        self.complete(error=self.already_exists_error())

    def already_exists_error(self):
        return BadRequestError(
            'ACL ({direction}, {priority}, {match}) already exists'.format(
                direction=self.command.direction,
                priority=self.command.priority,
                match=self.command.match,
            )
        )


class DeleteRuleChange(RuleChange):
    def __init__(self, command, rule_id):
        super(DeleteRuleChange, self).__init__(command, ('del', str(rule_id)))

    def duplicate_of(self, change):
        # Deleting the same rule twice in a batch is deleting it once.
        change.followers.append(self)


class _Batch(object):
    def __init__(self, now):
        self.changes = []
        self.opened = now
        self.last_change = now


class SecurityGroupRuleBatcher(object):
    def __init__(
        self,
        window,
        max_wait,
        max_size,
        wait_timeout=DEFAULT_WAIT_TIMEOUT,
        clock=time.monotonic,
    ):
        self._window = window
        self._max_wait = max(max_wait, window)
        self._max_size = max(max_size, 1)
        self._wait_timeout = wait_timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._batch_closed = threading.Condition(self._lock)
        self._open_batches = {}
        self._commit_locks = {}

    def submit(self, ovn_north, security_group_id, change):
        """Queue the change and return its result once it is committed."""
        key = str(security_group_id)
        with self._lock:
            batch = self._open_batches.get(key)
            leader = batch is None
            if leader:
                batch = self._open_batches[key] = _Batch(self._clock())
                self._commit_locks.setdefault(key, threading.Lock())
            batch.changes.append(change)
            batch.last_change = self._clock()
            if len(batch.changes) >= self._max_size:
                self._close(key, batch)

        if leader:
            self._collect(key, batch)
            self._flush(ovn_north, key, batch)

        if not change.done.wait(self._wait_timeout):
            logging.error(
                'Security group %s: no result for a rule change after %s s',
                key,
                self._wait_timeout,
            )
            raise Timeout('Security group rule change timed out')
        if change.error:
            raise change.error
        return change.result

    def _close(self, key, batch):
        """Stop accepting changes into the batch. Holds self._lock."""
        if self._open_batches.get(key) is batch:
            del self._open_batches[key]
            self._batch_closed.notify_all()

    def _collect(self, key, batch):
        with self._lock:
            while self._open_batches.get(key) is batch:
                now = self._clock()
                deadline = min(
                    batch.last_change + self._window,
                    batch.opened + self._max_wait,
                )
                if now >= deadline:
                    self._close(key, batch)
                    break
                self._batch_closed.wait(deadline - now)

    def _flush(self, ovn_north, key, batch):
        with self._commit_locks[key]:
            try:
                pending = self._prevalidate(ovn_north, key, batch.changes)
                if pending:
                    self._commit(ovn_north, key, pending)
            except Exception as e:
                for change in batch.changes:
                    if not change.completed:
                        change.complete(error=change.translate_error(e))
            finally:
                for change in batch.changes:
                    change.done.set()

    @staticmethod
    def _prevalidate(ovn_north, key, changes):
        """Return the changes to commit, failing the ones that would fail.

        A duplicate rule fails the whole OVSDB transaction, so duplicates of
        existing rules and of other rules in the batch are caught here.
        """
        security_group = ovn_north.get_security_group(key)
        existing = {
            ('add', acl.direction, acl.priority, acl.match)
            for acl in getattr(security_group, 'acls', None) or []
        }
        pending = {}
        for change in changes:
            if change.key in existing:
                change.complete(error=change.already_exists_error())
            elif change.key in pending:
                change.duplicate_of(pending[change.key])
            else:
                pending[change.key] = change
        return list(pending.values())

    def _commit(self, ovn_north, key, changes):
        try:
            results = ovn_north.commit_security_group_changes(
                key, [change.command for change in changes]
            )
            logging.debug(
                'Security group %s: committed %d rule changes in one'
                ' transaction',
                key,
                len(changes),
            )
            for change, result in zip(changes, results):
                self._set_result(change, result)
        except Exception as e:
            if len(changes) == 1:
                self._set_error(changes[0], e)
                return
            logging.warning(
                'Security group %s: batch of %d rule changes failed (%s),'
                ' applying them one by one',
                key,
                len(changes),
                e,
            )
            self._commit_one_by_one(ovn_north, key, changes)

    def _commit_one_by_one(self, ovn_north, key, changes):
        for change in changes:
            try:
                (result,) = ovn_north.commit_security_group_changes(
                    key, [change.command]
                )
                self._set_result(change, result)
            except Exception as e:
                self._set_error(change, e)

    @staticmethod
    def _set_result(change, result):
        for each in [change] + change.followers:
            each.complete(result=result)

    @staticmethod
    def _set_error(change, error):
        error = change.translate_error(error)
        for each in [change] + change.followers:
            each.complete(error=error)


_batcher = None
_batcher_lock = threading.Lock()


def get_batcher():
    global _batcher
    with _batcher_lock:
        if _batcher is None:
            _batcher = SecurityGroupRuleBatcher(
                window=sg_rule_batch_window_ms() / 1000.0,
                max_wait=sg_rule_batch_max_wait_ms() / 1000.0,
                max_size=sg_rule_batch_max_size(),
            )
        return _batcher
