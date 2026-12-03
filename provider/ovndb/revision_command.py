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

from ovsdbapp.backend.ovs_idl.command import BaseCommand

import constants as ovnconst

from neutron.mappers.security_groups import SecurityGroupMapper


class BumpSecurityGroupRevisionCommand(BaseCommand):
    """Increment a security group's revision number inside a transaction.

    The new revision is computed in run_idl from the row that the
    transaction sees, and external_ids is verified. If another client
    changed the group in the meantime, OVSDB answers TRY_AGAIN and ovsdbapp
    re-runs the transaction on fresh data, so concurrent bumps are never
    lost (optimistic locking, as Neutron does with its revision numbers).

    Extra external_ids (name, description, update timestamp) can be written
    together with the bump.
    """

    def __init__(self, api, security_group_id, external_ids=None):
        super(BumpSecurityGroupRevisionCommand, self).__init__(api)
        self.security_group_id = security_group_id
        self.external_ids = external_ids or {}

    def __str__(self):
        return '{name}({group})'.format(
            name=type(self).__name__, group=self.security_group_id
        )

    def run_idl(self, txn):
        security_group = self.api.lookup(
            ovnconst.TABLE_PORT_GROUP, self.security_group_id
        )
        security_group.verify(ovnconst.ROW_PG_EXTERNAL_IDS)
        external_ids = dict(security_group.external_ids)
        revision = (
            int(
                external_ids.get(
                    SecurityGroupMapper.OVN_SECURITY_GROUP_REV_NUMBER, 0
                )
            )
            + 1
        )
        external_ids.update(self.external_ids)
        external_ids[SecurityGroupMapper.OVN_SECURITY_GROUP_REV_NUMBER] = str(
            revision
        )
        security_group.external_ids = external_ids
        self.result = str(revision)
