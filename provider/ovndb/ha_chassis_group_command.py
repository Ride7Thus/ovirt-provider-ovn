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
Binding a router port to exactly a given list of chassis through a
HA_Chassis_Group (docs/specs/gateway_scheduler.md, "Binding models").

In one command, so that it works for a port and a group inserted by the
same transaction:

- the group is looked up by its name and created if it does not exist; an
  existing one is reused, e.g. when a gateway moves to another network;
- its external_ids are updated with the given ones;
- HA_Chassis of chassis not in the list are removed, the priorities of the
  others are updated and the missing ones are added (HA_Chassis is not a
  root table: rows no longer referenced are deleted by OVSDB);
- the port references the group, and its gateway_chassis are cleared:
  ovn-northd uses only the group when both are set and logs a warning.

The group's ha_chassis column and the port's gateway_chassis are verified,
so a concurrent change by another client makes the transaction try again.
Columns of rows inserted by the same transaction are read with a default,
as python-ovs raises AttributeError for columns not set yet.

A router port is deleted by DelLrpCommand instead of ovsdbapp's lrp_del,
so that its group can be deleted in the same transaction. Logical_Router_Port
is not a root table: python-ovs sends nothing for a deleted row of it, and
ovsdb-server deletes it by garbage collection, which comes after the check
of the references. The group would still be referenced by the port then,
and the transaction fail. DelLrpCommand removes the port from its router and
clears its ha_chassis_group without deleting the row in the IDL, so the
cleared reference is sent; ovsdb-server then deletes the port as before.
"""

from __future__ import absolute_import

from ovsdbapp.backend.ovs_idl import idlutils
from ovsdbapp.backend.ovs_idl.command import BaseCommand

import constants as ovnconst


class SetHaChassisGroupCommand(BaseCommand):
    """Bind a router port to the chassis, highest priority first."""

    def __init__(self, api, lrp_name, group_name, chassis_names, external_ids):
        super(SetHaChassisGroupCommand, self).__init__(api)
        self.lrp_name = lrp_name
        self.group_name = group_name
        self.chassis_names = list(chassis_names)
        self.external_ids = dict(external_ids)

    def __str__(self):
        return '{name}({lrp}, {group}, {chassis}, {external_ids})'.format(
            name=type(self).__name__,
            lrp=self.lrp_name,
            group=self.group_name,
            chassis=self.chassis_names,
            external_ids=self.external_ids,
        )

    def run_idl(self, txn):
        lrp = self.api.lookup(ovnconst.TABLE_LRP, self.lrp_name)
        group = self._group(txn)
        priorities = {
            name: len(self.chassis_names) - index
            for index, name in enumerate(self.chassis_names)
        }
        existing = {}
        for row in list(
            getattr(group, ovnconst.ROW_HA_CHASSIS_GROUP_HA_CHASSIS, [])
        ):
            if row.chassis_name in priorities:
                existing[row.chassis_name] = row
            else:
                group.delvalue(ovnconst.ROW_HA_CHASSIS_GROUP_HA_CHASSIS, row)
        for name, priority in priorities.items():
            row = existing.get(name)
            if row is None:
                row = txn.insert(self.api.tables[ovnconst.TABLE_HA_CHASSIS])
                row.chassis_name = name
                group.addvalue(ovnconst.ROW_HA_CHASSIS_GROUP_HA_CHASSIS, row)
            row.priority = priority
        lrp.verify(ovnconst.ROW_LRP_GATEWAY_CHASSIS)
        if getattr(lrp, ovnconst.ROW_LRP_GATEWAY_CHASSIS, None):
            setattr(lrp, ovnconst.ROW_LRP_GATEWAY_CHASSIS, [])
        setattr(lrp, ovnconst.ROW_LRP_HA_CHASSIS_GROUP, group)

    def _group(self, txn):
        group = idlutils.row_by_value(
            self.api.idl,
            ovnconst.TABLE_HA_CHASSIS_GROUP,
            'name',
            self.group_name,
            None,
        )
        if group is None:
            group = txn.insert(
                self.api.tables[ovnconst.TABLE_HA_CHASSIS_GROUP]
            )
            group.name = self.group_name
        else:
            group.verify(ovnconst.ROW_HA_CHASSIS_GROUP_HA_CHASSIS)
        external_ids = dict(getattr(group, 'external_ids', None) or {})
        external_ids.update(self.external_ids)
        group.external_ids = external_ids
        return group


class DelLrpCommand(BaseCommand):
    """Delete a router port, releasing its HA_Chassis_Group reference."""

    def __init__(self, api, lrp_id):
        super(DelLrpCommand, self).__init__(api)
        self.lrp_id = lrp_id

    def __str__(self):
        return '{name}({lrp})'.format(
            name=type(self).__name__, lrp=self.lrp_id
        )

    def run_idl(self, txn):
        try:
            lrp = self.api.lookup(ovnconst.TABLE_LRP, self.lrp_id)
        except idlutils.RowNotFound as e:
            raise RuntimeError(
                '{lrp} does not exist'.format(lrp=self.lrp_id)
            ) from e
        routers = [
            router
            for router in self.api.tables[ovnconst.TABLE_LR].rows.values()
            if lrp in router.ports
        ]
        if not routers:
            raise RuntimeError(
                '{lrp} does not belong to a router'.format(lrp=self.lrp_id)
            )
        for router in routers:
            router.delvalue('ports', lrp)
        if getattr(lrp, ovnconst.ROW_LRP_HA_CHASSIS_GROUP, None):
            setattr(lrp, ovnconst.ROW_LRP_HA_CHASSIS_GROUP, [])
