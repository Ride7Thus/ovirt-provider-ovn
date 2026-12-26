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
Setting the gateway chassis of a router port to exactly a given list.

ovsdbapp's lrp_set_gateway_chassis() adds one chassis and can not set
external_ids, which carry the marker of the scheduler that chose the chassis
(docs/specs/gateway_scheduler.md, "Ownership"). This command removes the
chassis not in the list, updates the priorities of the others and adds the
missing ones, naming new rows `<port>_<chassis>` as ovsdbapp does (ovn-nbctl
uses `<port>-<chassis>`; rows are matched by chassis, not by name).
Gateway_Chassis is not a root table: rows no longer referenced are
deleted by OVSDB. The port's gateway_chassis column is verified, so a
concurrent change by another client makes the transaction try again. A
HA_Chassis_Group the port references is unreferenced: ovn-northd uses only
the group when both are set. The group itself is a root table and is
deleted by the caller (ovn_north.delete_ha_chassis_group()).

The port may have been inserted by the same transaction (a new router
gateway): python-ovs then raises AttributeError for the columns not set
yet, so the column is read with a default.
"""

from __future__ import absolute_import

from ovsdbapp.backend.ovs_idl.command import BaseCommand

import constants as ovnconst


class SetGatewayChassisCommand(BaseCommand):
    """Bind a router port to the chassis, highest priority first."""

    def __init__(self, api, lrp_name, chassis_names, external_ids):
        super(SetGatewayChassisCommand, self).__init__(api)
        self.lrp_name = lrp_name
        self.chassis_names = list(chassis_names)
        self.external_ids = dict(external_ids)

    def __str__(self):
        return '{name}({lrp}, {chassis}, {external_ids})'.format(
            name=type(self).__name__,
            lrp=self.lrp_name,
            chassis=self.chassis_names,
            external_ids=self.external_ids,
        )

    def run_idl(self, txn):
        lrp = self.api.lookup(ovnconst.TABLE_LRP, self.lrp_name)
        lrp.verify(ovnconst.ROW_LRP_GATEWAY_CHASSIS)
        priorities = {
            name: len(self.chassis_names) - index
            for index, name in enumerate(self.chassis_names)
        }
        existing = {}
        for row in list(getattr(lrp, ovnconst.ROW_LRP_GATEWAY_CHASSIS, [])):
            if row.chassis_name in priorities:
                existing[row.chassis_name] = row
            else:
                lrp.delvalue(ovnconst.ROW_LRP_GATEWAY_CHASSIS, row)
        for name, priority in priorities.items():
            row = existing.get(name)
            if row is None:
                row = txn.insert(
                    self.api.tables[ovnconst.TABLE_GATEWAY_CHASSIS]
                )
                row.name = f'{lrp.name}_{name}'
                row.chassis_name = name
                lrp.addvalue(ovnconst.ROW_LRP_GATEWAY_CHASSIS, row)
            row.priority = priority
            external_ids = dict(getattr(row, 'external_ids', None) or {})
            external_ids.update(self.external_ids)
            row.external_ids = external_ids
        if getattr(lrp, ovnconst.ROW_LRP_HA_CHASSIS_GROUP, None):
            setattr(lrp, ovnconst.ROW_LRP_HA_CHASSIS_GROUP, [])
