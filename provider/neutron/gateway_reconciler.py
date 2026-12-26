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
The background reconciliation of the gateway chassis
(docs/specs/gateway_scheduler.md, "Reconciliation").

With a scheduler other than `static`, a daemon thread runs
NeutronApi.reconcile_gateway_chassis() once at startup and then every
`ovn-gateway-reschedule-interval` seconds (only at startup with 0). Each run
holds the lock of the modifying API requests, so it never interleaves with
one. A failed run is logged and the next one is tried at the next interval;
a southbound db that is not available is logged when it goes away and when
it comes back, not on every run.
"""

from __future__ import absolute_import

import logging
import threading

from ovirt_provider_config import GATEWAY_SCHEDULER_STATIC
from ovirt_provider_config_common import gateway_chassis_max
from ovirt_provider_config_common import gateway_reschedule_interval
from ovirt_provider_config_common import gateway_scheduler
from ovirt_provider_config_common import ovn_sb_remote


class GatewayReconciler(object):
    """Runs the reconciliation in a daemon thread until stopped."""

    def __init__(self, api_factory, lock, interval):
        self._api_factory = api_factory
        self._lock = lock
        self._interval = interval
        self._stop = threading.Event()
        self._sb_available = True
        self._thread = threading.Thread(
            target=self._run, name='gateway-reconciler', daemon=True
        )

    def start(self):
        self._thread.start()

    def stop(self, timeout=10):
        self._stop.set()
        self._thread.join(timeout)

    def _run(self):
        while not self._stop.is_set():
            self.run_once()
            if not self._interval or self._stop.wait(self._interval):
                return

    def run_once(self):
        """One reconciliation; never raises."""
        try:
            with self._lock:
                changed = self._api_factory().reconcile_gateway_chassis()
        except Exception:
            logging.exception('Reconciliation of the gateway chassis failed')
            return
        self._log_sb_availability(changed is not None)

    def _log_sb_availability(self, available):
        if available == self._sb_available:
            return
        self._sb_available = available
        if available:
            logging.info(
                'The OVN southbound db is available again, gateway chassis '
                'are scheduled'
            )
        else:
            logging.warning(
                'The OVN southbound db is not available, gateway chassis are '
                'not scheduled until it is'
            )


def check_config():
    """
    Validate the gateway options, raising ValueError for an invalid one,
    and log an error when a scheduler can not work.
    """
    scheduler = gateway_scheduler()
    gateway_chassis_max()
    gateway_reschedule_interval()
    if scheduler != GATEWAY_SCHEDULER_STATIC and not ovn_sb_remote():
        logging.error(
            'ovn-gateway-scheduler=%s needs [OVN REMOTE] ovn-sb-remote: '
            'without it no chassis is eligible to host router gateways',
            scheduler,
        )


def start(api_factory, lock):
    """
    Validate the gateway options and start the reconciliation if a
    scheduler is configured; returns the running GatewayReconciler or None.
    """
    check_config()
    if gateway_scheduler() == GATEWAY_SCHEDULER_STATIC:
        return None
    reconciler = GatewayReconciler(
        api_factory, lock, gateway_reschedule_interval()
    )
    reconciler.start()
    return reconciler
