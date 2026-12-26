# Copyright 2016-2021 Red Hat, Inc.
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
from __future__ import absolute_import

from threading import Thread
import logging
import logging.config
import os
import signal
import socket
import ssl
import sys
import threading
from http.server import HTTPServer
from socketserver import ThreadingMixIn

from ovsdbapp.backend.ovs_idl import vlog

import auth
import ovirt_provider_config
import version

from handlers.keystone import TokenHandler
from handlers.load_balancer import LoadBalancerHandler
from handlers.neutron import NeutronHandler
from handlers.neutron import _write_lock as neutron_write_lock
from neutron import gateway_reconciler
from neutron import startup_sync
from neutron.neutron_api import NeutronApi
from ovirt_provider_config_common import ssl_ciphers_string
from ovirt_provider_config_common import ssl_enabled
from ovirt_provider_config_common import ssl_key_file
from ovirt_provider_config_common import ssl_cert_file
from ovirt_provider_config_common import neturon_port
from ovirt_provider_config_common import keystone_port
from ovirt_provider_config_common import octavia_port

LOG_CONFIG_FILE = '/etc/ovirt-provider-ovn/logger.conf'
STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}


def setup_thread_excepthook():
    """
    Workaround for `sys.excepthook` thread bug from:
    http://bugs.python.org/issue1230540
    TODO: remove once bug is fixed
    """

    init_original = threading.Thread.__init__

    def init(self, *args, **kwargs):
        init_original(self, *args, **kwargs)
        run_original = self.run

        def run_with_except_hook(*args2, **kwargs2):
            try:
                run_original(*args2, **kwargs2)
            except Exception:
                sys.excepthook(*sys.exc_info())

        self.run = run_with_except_hook

    threading.Thread.__init__ = init


def uncaught_error_hook(exc_type, exc_value, exc_traceback):
    logging.error(
        "Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback)
    )
    logging.error("Irrecoverable error. Exiting!")
    logging.getLogger().handlers[0].flush()
    os._exit(-1)


def _init_logging():
    setup_thread_excepthook()
    logging.config.fileConfig(LOG_CONFIG_FILE)
    sys.excepthook = uncaught_error_hook
    logging.info('Starting server')
    _log_rpm_version()
    _init_ovs_logging()


def _init_ovs_logging():
    vlog.use_python_logger(max_level=vlog.DEBUG)


def _log_rpm_version():
    logging.info(
        'Version: {version}-{release}'.format(
            version=version.VERSION,
            release=version.RELEASE,
        )
    )
    logging.info(
        'Build date: {date}'.format(
            date=version.TIMESTAMP,
        )
    )
    logging.info(
        'Githash: {githash}'.format(
            githash=version.GITHASH,
        )
    )


def main():
    block_stop_signals()
    _init_logging()

    ovirt_provider_config.load()
    auth.init()
    startup_sync.start(NeutronApi, neutron_write_lock)
    reconciler = gateway_reconciler.start(NeutronApi, neutron_write_lock)

    serve(_create_servers())
    if reconciler:
        reconciler.stop()
    logging.shutdown()


def _create_servers():
    servers = [
        HTTPServerIPv6(('', keystone_port()), TokenHandler),
        HTTPServerIPv6(('', neturon_port()), NeutronHandler),
    ]
    if octavia_port():
        servers.append(
            HTTPServerIPv6(('', octavia_port()), LoadBalancerHandler)
        )
    for server in servers:
        _ssl_wrap(server)
    return servers


def block_stop_signals():
    """
    Block the stop signals in this thread and in all threads it starts later,
    so that serve() receives them with sigwait(). A blocked signal is queued
    also for PID 1 in a container, which ignores signals with the default
    action; the no-op handler covers the time before they are blocked.
    """
    for signum in STOP_SIGNALS:
        signal.signal(signum, _ignore_signal)
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)


def _ignore_signal(signum, frame):
    pass


def serve(servers):
    """
    Serve until SIGTERM or SIGINT, then stop the servers and return. Call
    block_stop_signals() first.
    """
    threads = [
        Thread(target=server.serve_forever, name='http-{}'.format(index))
        for index, server in enumerate(servers)
    ]
    for thread in threads:
        thread.start()
    signum = signal.sigwait(STOP_SIGNALS)
    logging.info(
        'Received %s, shutting down http ...', signal.Signals(signum).name
    )
    for server in servers:
        server.shutdown()
        server.server_close()
    for thread in threads:
        thread.join()
    logging.info('Http shut down successfully, exiting. Bye.')


class HTTPServerIPv6(ThreadingMixIn, HTTPServer):
    """Handles every request in its own thread.

    Parallel clients (e.g. Terraform) must not wait for each other; see
    handlers.neutron for how modifying requests are still serialized.
    """

    address_family = socket.AF_INET6
    daemon_threads = True


def _ssl_wrap(server):
    if ssl_enabled():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(
            certfile=ssl_cert_file(), keyfile=ssl_key_file()
        )
        context.set_ciphers(ssl_ciphers_string())
        server.socket = context.wrap_socket(
            server.socket,
            server_side=True,
        )


if __name__ == '__main__':
    main()
