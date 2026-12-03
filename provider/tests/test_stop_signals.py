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
The provider stops at once on SIGTERM and SIGINT: serve() runs in a child
process with a real HTTP server, the test signals it and expects a clean exit
within seconds (podman waits 10 s before SIGKILL).
"""

from __future__ import absolute_import

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

CHILD = textwrap.dedent(
    """
    import logging
    import sys
    import time
    import types
    from http.server import BaseHTTPRequestHandler
    from http.server import HTTPServer

    try:
        import version
    except ImportError:
        sys.modules['version'] = types.ModuleType('version')

    import ovirt_provider_ovn

    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    ovirt_provider_ovn.block_stop_signals()
    servers = [HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)]
    print('ready', flush=True)
    if sys.argv[1] == 'late':
        time.sleep(1)
    ovirt_provider_ovn.serve(servers)
    print('stopped', flush=True)
    """
)


def run_child(mode, signum, delay):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    child = subprocess.Popen(
        [sys.executable, '-c', CHILD, mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        text=True,
    )
    first = child.stdout.readline()
    if first.strip() != 'ready':
        child.kill()
        pytest.fail('the child did not start:\n' + first + child.stdout.read())
    time.sleep(delay)
    started = time.monotonic()
    child.send_signal(signum)
    try:
        output, _ = child.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        raise
    return child.returncode, output, time.monotonic() - started


@pytest.mark.parametrize('signum', [signal.SIGTERM, signal.SIGINT])
def test_serve_stops_on_signal(signum):
    returncode, output, elapsed = run_child('now', signum, 0.5)
    assert returncode == 0, output
    assert 'shutting down http' in output
    assert 'Http shut down successfully' in output
    assert output.rstrip().endswith('stopped')
    assert elapsed < 3


def test_signal_before_serve_waits_is_not_lost():
    returncode, output, _ = run_child('late', signal.SIGTERM, 0)
    assert returncode == 0, output
    assert output.rstrip().endswith('stopped')
