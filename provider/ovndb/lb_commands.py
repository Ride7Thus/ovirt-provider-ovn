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
OVSDB commands that bring the OVN load balancer rows in line with the
model stored on the VIP port.

LbSyncCommand runs inside the transaction of the request, after the
commands that change the model, floating IPs or health check ports. It
reads the IDL, which already shows the pending changes of the earlier
commands of the same transaction, so the rows always follow the state that
is committed. Only the generic IDL row API is used, so the code works with
every ovsdbapp version the provider supports (1.15 has no health check
commands).
"""
from __future__ import absolute_import

import json
import uuid

from ovsdbapp.backend.ovs_idl.command import BaseCommand

import constants as ovnconst
import neutron.ip as ip_utils
from neutron.mappers.floating_ips import FloatingipMapper
from neutron.mappers.subnets import SubnetMapper
from ovndb import lb_render

TABLE_LB = 'Load_Balancer'
TABLE_LB_HEALTH_CHECK = 'Load_Balancer_Health_Check'
ROW_LS_LOAD_BALANCER = 'load_balancer'

# external_ids of the VIP port
OVN_LB_MODEL = 'ovirt_lb'
# external_ids of a health check source port: the id of its subnet
OVN_LB_HM_PORT = 'ovirt_lb_hm_port'


def load_model(lsp):
    """The load balancer model stored on a VIP port, None if there is none."""
    data = _external_ids(lsp).get(OVN_LB_MODEL)
    return json.loads(data) if data else None


def dump_model(model):
    return json.dumps(model, sort_keys=True, separators=(',', ':'))


def _col(row, column, default=None):
    """
    A column of a row. Rows inserted earlier in the same transaction
    have no value for the columns that were not set.
    """
    try:
        return getattr(row, column)
    except AttributeError:
        return default


def _external_ids(row):
    """
    The external_ids of a row as they will be committed.

    When a transaction both rewrites the column (db_set) and removes keys
    from it (db_remove), as the floating IP code does, the python IDL
    still shows the removed keys, although the commit removes them. They
    are dropped here.
    """
    external_ids = dict(_col(row, 'external_ids', {}) or {})
    # only IDL rows inside a transaction have pending mutations
    mutations = getattr(row, '__dict__', {}).get('_mutations') or {}
    removes = (mutations.get('_removes') or {}).get('external_ids')
    inserts = (mutations.get('_inserts') or {}).get('external_ids') or {}
    for key in removes or ():
        if key not in inserts:
            external_ids.pop(key, None)
    return external_ids


def _port_addresses(lsp):
    """Every IP address of a switch port, none of a router type port."""
    if not _col(lsp, 'addresses'):
        return []
    if 'dynamic' in lsp.addresses[0]:
        dynamic = _col(lsp, 'dynamic_addresses')
        ip = ip_utils.get_port_dynamic_ip(lsp) if dynamic else None
        return [ip] if ip else []
    if 'router' in lsp.addresses[0]:
        return []
    return ip_utils.get_port_static_ips(lsp)


def _row(table, row_id):
    try:
        return table.rows.get(uuid.UUID(str(row_id)))
    except ValueError:
        return None


class IdlTopology(lb_render.Topology):
    """lb_render.Topology answered from the IDL tables."""

    def __init__(self, api):
        self._tables = api.tables

    def _lsps(self):
        return self._tables[ovnconst.TABLE_LSP].rows.values()

    def subnet(self, subnet_id):
        dhcp = _row(self._tables[ovnconst.TABLE_DHCP_Options], subnet_id)
        if dhcp is None:
            return None
        network_id = dhcp.external_ids.get(SubnetMapper.OVN_NETWORK_ID)
        if not network_id:
            return None
        return lb_render.SubnetInfo(
            id=str(dhcp.uuid),
            cidr=dhcp.cidr,
            network_id=network_id,
            router_id=dhcp.external_ids.get(
                SubnetMapper.OVN_GATEWAY_ROUTER_ID
            ),
        )

    def router_networks(self, router_id):
        return {
            dhcp.external_ids[SubnetMapper.OVN_NETWORK_ID]
            for dhcp in self._tables[ovnconst.TABLE_DHCP_Options].rows.values()
            if dhcp.external_ids.get(SubnetMapper.OVN_GATEWAY_ROUTER_ID)
            == router_id
            and SubnetMapper.OVN_NETWORK_ID in dhcp.external_ids
        }

    def vip_floating_ips(self, vip_port_id):
        result = []
        for lsp in self._lsps():
            external_ids = _external_ids(lsp)
            if (
                external_ids.get(FloatingipMapper.OVN_FLOATINGIP_MARKER)
                == 'true'
                and external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
                == vip_port_id
                and external_ids.get(FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID)
            ):
                address = ip_utils.get_port_static_ip(lsp)
                if address:
                    result.append(
                        (
                            address,
                            external_ids[
                                FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID
                            ],
                        )
                    )
        return sorted(result)

    def port_by_address(self, network_id, address):
        ls = _row(self._tables[ovnconst.TABLE_LS], network_id)
        if ls is None:
            return None
        for lsp in ls.ports:
            if _col(lsp, 'type', '') in (
                ovnconst.LSP_TYPE_ROUTER,
                ovnconst.LSP_TYPE_LOCALNET,
                ovnconst.LSP_TYPE_LOCALPORT,
            ):
                continue
            if OVN_LB_HM_PORT in _external_ids(lsp):
                continue
            if address in _port_addresses(lsp):
                return lsp.name
        return None

    def health_check_port(self, subnet_id):
        for lsp in self._lsps():
            if _external_ids(lsp).get(OVN_LB_HM_PORT) == subnet_id:
                address = ip_utils.get_port_static_ip(lsp)
                if address:
                    return lsp.name, address
        return None

    def supports_health_checks(self):
        lb_columns = self._tables[TABLE_LB].columns
        return (
            TABLE_LB_HEALTH_CHECK in self._tables
            and 'health_check' in lb_columns
            and 'ip_port_mappings' in lb_columns
        )

    def vip_port(self, lb_id):
        for lsp in self._lsps():
            if _external_ids(lsp).get(lb_render.OVN_LB_ID) == lb_id:
                return lsp
        return None


class LbValidateCommand(BaseCommand):
    """Check that a model can be rendered, without changing anything."""

    READ_ONLY = True

    def __init__(self, api, model):
        super(LbValidateCommand, self).__init__(api)
        self.model = model

    def run_idl(self, txn):
        lb_render.validate(self.model, IdlTopology(self.api))
        self.result = True


class LbSyncCommand(BaseCommand):
    """Make the OVN rows of a load balancer match its model."""

    def __init__(self, api, lb_id):
        super(LbSyncCommand, self).__init__(api)
        self.lb_id = lb_id

    def run_idl(self, txn):
        topology = IdlTopology(self.api)
        vip_port = topology.vip_port(self.lb_id)
        model = load_model(vip_port) if vip_port is not None else None
        desired = lb_render.render(model, topology)

        lb_table = self.api.tables[TABLE_LB]
        existing = [
            row
            for row in lb_table.rows.values()
            if _external_ids(row).get(lb_render.OVN_LB_ID) == self.lb_id
        ]
        by_protocol = {}
        stale = []
        for row in existing:
            protocol = _external_ids(row).get(lb_render.OVN_LB_PROTOCOL)
            if protocol in by_protocol or protocol not in desired.rows:
                stale.append(row)
            else:
                by_protocol[protocol] = row

        kept = []
        for protocol, spec in sorted(desired.rows.items()):
            row = by_protocol.get(protocol)
            if row is None:
                row = txn.insert(lb_table)
            self._update_row(txn, row, spec)
            kept.append(row)

        ours = {row.uuid for row in existing} | {row.uuid for row in kept}
        self._attach(
            self.api.tables[ovnconst.TABLE_LS], desired.switches, kept, ours
        )
        self._attach(
            self.api.tables[ovnconst.TABLE_LR], desired.routers, kept, ours
        )
        for row in stale:
            row.delete()
        self.result = [str(row.uuid) for row in kept]

    @staticmethod
    def _set_if_changed(row, column, value):
        if _col(row, column) != value:
            setattr(row, column, value)

    def _update_row(self, txn, row, spec):
        columns = self.api.tables[TABLE_LB].columns
        self._set_if_changed(row, 'name', spec.name)
        self._set_if_changed(row, 'protocol', [spec.protocol])
        self._set_if_changed(row, 'vips', dict(spec.vips))
        self._set_if_changed(row, 'external_ids', dict(spec.external_ids))
        if 'options' in columns:
            options = dict(_col(row, 'options', {}) or {})
            options.update(spec.options)
            self._set_if_changed(row, 'options', options)
        if 'ip_port_mappings' in columns:
            self._set_if_changed(
                row, 'ip_port_mappings', dict(spec.ip_port_mappings)
            )
        if 'health_check' in columns:
            self._update_health_checks(txn, row, spec.health_checks)

    def _update_health_checks(self, txn, row, health_checks):
        current = {hc.vip: hc for hc in _col(row, 'health_check', [])}
        rows = []
        for vip, options in sorted(health_checks.items()):
            hc = current.get(vip)
            if hc is None:
                hc = txn.insert(self.api.tables[TABLE_LB_HEALTH_CHECK])
                hc.vip = vip
            self._set_if_changed(hc, 'options', dict(options))
            self._set_if_changed(
                hc, 'external_ids', {lb_render.OVN_LB_ID: self.lb_id}
            )
            rows.append(hc)
        if {hc.uuid for hc in rows} != {hc.uuid for hc in current.values()}:
            # unreferenced health check rows are garbage collected by OVSDB
            row.health_check = rows

    @staticmethod
    def _attach(table, wanted_ids, kept, ours):
        for parent in table.rows.values():
            attached = [
                lb
                for lb in _col(parent, ROW_LS_LOAD_BALANCER, [])
                if lb.uuid in ours
            ]
            wanted = kept if str(parent.uuid) in wanted_ids else []
            wanted_uuids = {lb.uuid for lb in wanted}
            attached_uuids = {lb.uuid for lb in attached}
            for lb in attached:
                if lb.uuid not in wanted_uuids:
                    parent.delvalue(ROW_LS_LOAD_BALANCER, lb)
            for lb in wanted:
                if lb.uuid not in attached_uuids:
                    parent.addvalue(ROW_LS_LOAD_BALANCER, lb)
