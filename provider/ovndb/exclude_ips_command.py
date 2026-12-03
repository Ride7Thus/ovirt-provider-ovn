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
Reserving and releasing addresses in a network's other_config:exclude_ips.

The new value is computed in run_idl from the row the transaction sees, so
a release and a reservation in one transaction (a router changing its
gateway address on the same network) both take effect, and other_config is
verified against concurrent changes, as BumpSecurityGroupRevisionCommand
does with the revision number.
"""

from __future__ import absolute_import

from ovsdbapp.backend.ovs_idl.command import BaseCommand

import constants as ovnconst


class ExcludeIpsCommand(BaseCommand):
    """Add addresses to, or remove them from, exclude_ips of a switch."""

    def __init__(self, api, ls_id, reserve=(), release=()):
        super(ExcludeIpsCommand, self).__init__(api)
        self.ls_id = ls_id
        self.reserve = list(reserve)
        self.release = list(release)

    def __str__(self):
        return '{name}({ls}, reserve={reserve}, release={release})'.format(
            name=type(self).__name__,
            ls=self.ls_id,
            reserve=self.reserve,
            release=self.release,
        )

    def run_idl(self, txn):
        ls = self.api.lookup(ovnconst.TABLE_LS, self.ls_id)
        ls.verify(ovnconst.ROW_LS_OTHER_CONFIG)
        other_config = dict(ls.other_config)
        values = other_config.get(ovnconst.LS_OPTION_EXCLUDE_IPS, '').split()
        for ip in self.release:
            if ip in values:
                values.remove(ip)
        values.extend(self.reserve)
        if values:
            other_config[ovnconst.LS_OPTION_EXCLUDE_IPS] = ' '.join(values)
        else:
            other_config.pop(ovnconst.LS_OPTION_EXCLUDE_IPS, None)
        ls.other_config = other_config
