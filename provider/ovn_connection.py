# Copyright 2018-2021 Red Hat, Inc.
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

import contextlib
import logging
import threading
import time

import ovs.stream
import ovsdbapp.backend.ovs_idl.connection
from ovsdbapp.backend.ovs_idl.idlutils import RowNotFound
from ovsdbapp.backend.ovs_idl.transaction import Transaction
from ovsdbapp.schema.ovn_northbound.impl_idl import OvnNbApiIdlImpl

import constants as ovnconst

from handlers.base_handler import BadRequestError
from handlers.base_handler import ElementNotFoundError

from ovirt_provider_config_common import is_ovn_remote_ssl
from ovirt_provider_config_common import ovn_remote
from ovirt_provider_config_common import ovn_sb_remote
from ovirt_provider_config_common import ssl_key_file
from ovirt_provider_config_common import ssl_cacert_file
from ovirt_provider_config_common import ssl_cert_file

_api_impl = None
_api_impl_lock = threading.Lock()

OVN_SOUTHBOUND = 'OVN_Southbound'
TABLE_SERVICE_MONITOR = 'Service_Monitor'
TABLE_CHASSIS = 'Chassis'
# After a failed attempt, the southbound db is not tried again for this long
SB_RETRY_INTERVAL = 60

_sb_api = None
_sb_failed_at = None
_sb_lock = threading.Lock()


def connect():
    global _api_impl
    with _api_impl_lock:
        if not _api_impl:
            _api_impl = _create_new_connection()
        return _api_impl


# Columns the provider changes in place that must not be indexed in the IDL.
# With python-ovs 3.x, an update of an indexed column made by a transaction
# of this IDL makes the IDL lose the row until the provider restarts: the
# server's update arrives before the transaction's reply, the row still
# reads the new value from its pending changes, so removing the old index
# entry fails (ValueError in ovs.db.custom_index) after the row was taken
# out of table.rows. Renaming a router does that. Lookups by these columns
# scan the rows instead. Load_Balancer names are derived from the load
# balancer id and protocol and never change, so they can stay indexed.
UNINDEXED_COLUMNS = ((ovnconst.TABLE_LR, ovnconst.ROW_LR_NAME),)


def drop_unsafe_indexes(idl):
    for table_name, column in UNINDEXED_COLUMNS:
        table = idl.tables.get(table_name)
        # Older python-ovs and ovsdbapp versions have no indexes
        indexes = getattr(table.rows, 'indexes', None) if table else None
        if indexes is not None:
            # ovsdbapp names a one-column index after the column
            indexes.pop(column, None)


def _create_new_connection():
    configure_ssl_connection()
    ovsidl = ovsdbapp.backend.ovs_idl.connection.OvsdbIdl.from_server(
        ovn_remote(), ovnconst.OVN_NORTHBOUND
    )
    connection = ovsdbapp.backend.ovs_idl.connection.Connection(
        idl=ovsidl, timeout=100
    )
    # The indexes are created by the api before the connection starts; drop
    # the unsafe ones before the IDL thread uses them.
    api = OvnNbApiIdlImpl(connection, start=False)
    drop_unsafe_indexes(ovsidl)
    api.start_connection(connection)
    return api


def connect_sb():
    """
    The read-only connection to the southbound db, used for the status of
    load balancer members and the chassis that can host router gateways.
    None if it is not configured or not reachable.
    """
    global _sb_api, _sb_failed_at
    remote = ovn_sb_remote()
    if not remote:
        return None
    with _sb_lock:
        if _sb_api:
            return _sb_api
        if (
            _sb_failed_at is not None
            and time.monotonic() - _sb_failed_at < SB_RETRY_INTERVAL
        ):
            return None
        try:
            # imported here: only needed when the southbound db is used
            from ovsdbapp.schema.ovn_southbound.impl_idl import (
                OvnSbApiIdlImpl,
            )

            configure_ssl_connection()
            idl = ovsdbapp.backend.ovs_idl.connection.OvsdbIdl.from_server(
                remote,
                OVN_SOUTHBOUND,
                helper_tables=[TABLE_SERVICE_MONITOR, TABLE_CHASSIS],
            )
            _sb_api = OvnSbApiIdlImpl(
                ovsdbapp.backend.ovs_idl.connection.Connection(
                    idl=idl, timeout=10
                )
            )
            _sb_failed_at = None
        except Exception:
            logging.exception('Can not connect to the OVN southbound db')
            _sb_failed_at = time.monotonic()
            return None
        return _sb_api


def list_service_monitors():
    """Rows of the southbound Service_Monitor table, None if unavailable."""
    api = connect_sb()
    if api is None:
        return None
    try:
        return api.db_list_rows(TABLE_SERVICE_MONITOR).execute(
            check_error=True
        )
    except Exception:
        logging.exception('Can not read the OVN southbound db')
        return None


def list_chassis():
    """
    Rows of the southbound Chassis table, None if the southbound db is not
    configured, not reachable or disconnected: then the rows may be stale
    or missing, and nothing must be concluded from them.
    """
    api = connect_sb()
    if api is None:
        return None
    try:
        if not _is_connected(api.idl):
            return None
        return api.db_list_rows(TABLE_CHASSIS).execute(check_error=True)
    except Exception:
        logging.exception('Can not read the OVN southbound db')
        return None


def _is_connected(idl):
    """
    Whether the IDL has its contents and is connected now. python-ovs has
    no public call for the second part, so its session is asked.
    """
    if not idl.has_ever_connected():
        return False
    session = getattr(idl, '_session', None)
    return session is None or session.is_connected()


def configure_ssl_connection():
    if is_ovn_remote_ssl():
        ovs.stream.Stream.ssl_set_private_key_file(ssl_key_file())
        ovs.stream.Stream.ssl_set_certificate_file(ssl_cert_file())
        ovs.stream.Stream.ssl_set_ca_cert_file(ssl_cacert_file())


def execute(command):
    try:
        return command.execute(check_error=True)
    except (ValueError, TypeError) as e:
        raise BadRequestError(e)
    except RowNotFound as e:
        raise ElementNotFoundError(e)


def execute_in_transaction(idl, commands):
    """Commit the commands in one OVSDB transaction.

    Errors are translated the same way as in execute(). Returns the result
    of each command, in order.
    """
    try:
        with idl.transaction(check_error=True, log_errors=False) as txn:
            for command in commands:
                txn.add(command)
    except (ValueError, TypeError) as e:
        raise BadRequestError(e)
    except RowNotFound as e:
        raise ElementNotFoundError(e)
    return [command.result for command in commands]


class OvnTransactionManager(OvnNbApiIdlImpl):
    """
    One OVN NB transaction per API request. The transaction() blocks of a
    request share it; the outermost block commits it when it finishes, and
    an exception in any block drops it, so a failed request changes nothing.
    OVSDB sees the commands only on commit, so dropping is enough.
    """

    def __init__(self, connection):
        super(OvnTransactionManager, self).__init__(connection)
        self._tx = None
        self._depth = 0

    def create_transaction(self, check_error=False, log_errors=True, **kwargs):
        tx = Transaction(
            self,
            self.ovsdb_connection,
            self.ovsdb_connection.timeout,
            check_error,
            log_errors,
        )
        self._tx = tx
        return tx

    @contextlib.contextmanager
    def transaction(self, check_error=True, log_errors=False, **kwargs):
        if self._depth == 0:
            self._tx = self.create_transaction(check_error, log_errors)
        self._depth += 1
        try:
            yield self._tx
        except BaseException:
            self._depth -= 1
            self._tx = None
            raise
        self._depth -= 1
        if self._depth:
            return
        tx, self._tx = self._tx, None
        if tx is None:
            raise RuntimeError(
                'The transaction was dropped by a failed inner block'
            )
        tx.commit()
