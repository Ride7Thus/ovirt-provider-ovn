# Copyright 2027 the ovirt-provider-ovn contributors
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
Adding and removing the routes a client sets on a router, a route being a
destination and a nexthop in the main route table.

Several routes to one destination via different nexthops are ECMP routes.
ovsdbapp's lr_route_add can not add two of them in one transaction: it
reads external_ids of every route of the router, and a route inserted
earlier in the transaction has none yet. These commands add and remove a
set of routes at once instead. What the router has is read in run_idl and
static_routes is verified, so two requests adding the same route at the
same time do not both insert it: the later one is retried and finds it.
"""

from __future__ import absolute_import

from ovsdbapp.backend.ovs_idl.command import BaseCommand

import constants as ovnconst

MAIN_ROUTE_TABLE = ''
POLICY_DST_IP = 'dst-ip'


def main_table_routes(lr):
    """The routes of the router in the main route table."""
    return [
        route
        for route in lr.static_routes
        if getattr(route, 'route_table', MAIN_ROUTE_TABLE) == MAIN_ROUTE_TABLE
    ]


class _StaticRoutesCommand(BaseCommand):
    def __init__(self, api, lr_id, routes):
        super(_StaticRoutesCommand, self).__init__(api)
        self.lr_id = lr_id
        self.routes = list(dict.fromkeys(routes))

    def __str__(self):
        return '{name}({lr}, {routes})'.format(
            name=type(self).__name__, lr=self.lr_id, routes=self.routes
        )

    def _router(self):
        lr = self.api.lookup(ovnconst.TABLE_LR, self.lr_id)
        lr.verify(ovnconst.ROW_LR_STATIC_ROUTES)
        return lr


class AddStaticRoutesCommand(_StaticRoutesCommand):
    """Add the (destination, nexthop) routes the router does not have."""

    def run_idl(self, txn):
        lr = self._router()
        existing = {
            (route.ip_prefix, route.nexthop) for route in main_table_routes(lr)
        }
        for prefix, nexthop in self.routes:
            if (prefix, nexthop) in existing:
                continue
            route = txn.insert(self.api.tables[ovnconst.TABLE_ROUTES])
            route.ip_prefix = prefix
            route.nexthop = nexthop
            route.policy = POLICY_DST_IP
            lr.addvalue(ovnconst.ROW_LR_STATIC_ROUTES, route)


class RemoveStaticRoutesCommand(_StaticRoutesCommand):
    """Remove the router's routes that match a (destination, nexthop)."""

    def run_idl(self, txn):
        lr = self._router()
        removed = set(self.routes)
        for route in main_table_routes(lr):
            if (route.ip_prefix, route.nexthop) in removed:
                lr.delvalue(ovnconst.ROW_LR_STATIC_ROUTES, route)
