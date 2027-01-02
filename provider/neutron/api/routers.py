# Copyright 2017-2021 Red Hat, Inc.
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

import uuid
from ovsdbapp.backend.ovs_idl.idlutils import RowNotFound
import constants as ovnconst
import neutron.ip as ip_utils
import neutron.validation as validate
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.mappers.routers import ExtraRoutesMapper
from neutron.mappers.routers import Router
from neutron.mappers.routers import RouterMapper
from neutron.api.base import NeutronApiBase


# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member


class RoutersApi(NeutronApiBase):
    """Routers."""

    @RouterMapper.map_to_rest
    def get_router(self, router_id):
        return self._get_router_from_lr(self.ovn_north.get_lr(lr_id=router_id))

    def _get_router_from_lr(self, lr):
        gw_port_id = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        if not gw_port_id:
            return Router(
                lr=lr,
                ext_gw_ls_id=None,
                ext_gw_dhcp_options_id=None,
                gw_ip=None,
            )
        gw_port = self.ovn_north.get_lsp(lsp_id=gw_port_id)
        ls = self._get_port_network(gw_port)
        ls_id = str(ls.uuid)

        dhcp_options = self.ovn_north.get_dhcp(ls_id=ls_id)
        lrp = self.ovn_north.get_lrp(lsp_id=gw_port_id)
        gw_ip = ip_utils.get_ip_from_cidr(lrp.networks[0])

        return Router(
            lr=lr,
            ext_gw_ls_id=ls_id,
            ext_gw_dhcp_options_id=str(dhcp_options.uuid),
            gw_ip=gw_ip,
        )

    @RouterMapper.map_to_rest
    def list_routers(self):
        return [
            self._get_router_from_lr(lr) for lr in self.ovn_north.list_lr()
        ]

    def _add_router(
        self,
        name,
        enabled,
        network_id=None,
        gateway_subnet_id=None,
        gateway_ip=None,
        routes=None,
        enable_snat=None,
        description=None,
    ):
        gateway_subnet_id, gateway_ip = self._resolve_external_gateway(
            network_id, gateway_subnet_id, gateway_ip
        )
        self._validate_external_gateway(
            gateway_ip, gateway_subnet_id, network_id
        )
        validate.no_default_gateway_in_routes(network_id is not None, routes)

        external_ids = self._snat_flag_external_ids(enable_snat)
        if description:
            external_ids[RouterMapper.OVN_DESCRIPTION] = description
        router = self.ovn_north.add_lr(
            name, enabled, external_ids=external_ids
        )
        router_id = str(router.uuid)
        try:
            with self.tx_manager.transaction() as tx:
                self._reserve_network_ip(network_id, gateway_ip, tx)
                self._add_external_gateway_to_router(
                    gateway_ip, gateway_subnet_id, network_id, router_id, tx
                )
                self._add_routes_to_router(router_id, routes, tx)
        except Exception:
            self.ovn_north.remove_router(router_id)
            raise
        self._sync_router_snat(router_id)
        router = self.ovn_north.get_lr(lr_id=router_id)
        return Router(
            lr=router,
            ext_gw_ls_id=network_id,
            ext_gw_dhcp_options_id=gateway_subnet_id,
            gw_ip=gateway_ip,
        )

    @staticmethod
    def _route_pairs(routes):
        return [
            (
                route[RouterMapper.REST_ROUTER_DESTINATION],
                route[RouterMapper.REST_ROUTER_NEXTHOP],
            )
            for route in routes or []
        ]

    def _add_routes_to_router(self, router_id, routes, transaction):
        self.ovn_north.add_extra_routes(
            router_id, self._route_pairs(routes), transaction=transaction
        )

    def _client_routes(self, lr):
        """
        The router's routes without the default route of its external
        gateway, which is not one of the routes the client sets.
        """
        if lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT):
            return ip_utils.without_gateway_routes(lr.static_routes)
        return lr.static_routes

    @ExtraRoutesMapper.validate_update
    @ExtraRoutesMapper.map_from_rest
    def add_extraroutes(self, router_id, routes):
        """
        Add routes to the router's routes (extraroute-atomic): a route it
        has already is accepted, and a route to a destination it has via
        another nexthop is added beside it. The routes are added in one
        transaction, each only if missing when it commits, so concurrent
        requests do not lose each other's routes.
        """
        lr = self.ovn_north.get_lr(lr_id=router_id)
        validate.no_default_gateway_in_routes(
            bool(lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)),
            routes,
        )
        if routes:
            with self.tx_manager.transaction() as tx:
                self._add_routes_to_router(router_id, routes, tx)
        return self.get_router(router_id)

    @ExtraRoutesMapper.validate_update
    @ExtraRoutesMapper.map_from_rest
    def remove_extraroutes(self, router_id, routes):
        """
        Remove the routes that match a route sent exactly, destination and
        nexthop (extraroute-atomic); a route the router does not have is
        accepted. The default route of the external gateway is not one of
        the client's routes and stays.
        """
        lr = self.ovn_north.get_lr(lr_id=router_id)
        client_routes = {
            (route.ip_prefix, route.nexthop)
            for route in self._client_routes(lr)
        }
        removed = [
            pair
            for pair in dict.fromkeys(self._route_pairs(routes))
            if pair in client_routes
        ]
        if removed:
            with self.tx_manager.transaction() as tx:
                self.ovn_north.remove_extra_routes(
                    router_id, removed, transaction=tx
                )
        return self.get_router(router_id)

    @RouterMapper.validate_add
    @RouterMapper.map_from_rest
    @RouterMapper.map_to_rest
    def add_router(
        self,
        name,
        enabled,
        network_id=None,
        gateway_subnet=None,
        gateway_ip=None,
        routes=None,
        enable_snat=None,
        description=None,
    ):
        return self._add_router(
            name,
            enabled,
            network_id,
            gateway_subnet,
            gateway_ip,
            routes,
            enable_snat=enable_snat,
            description=description,
        )

    @RouterMapper.validate_update
    @RouterMapper.map_from_rest
    def update_router(
        self,
        router_id,
        name,
        enabled,
        network_id=None,
        gateway_subnet=None,
        gateway_ip=None,
        routes=None,
        enable_snat=None,
        description=None,
        remove_gateway=False,
    ):
        lr = self.ovn_north.get_lr(lr_id=router_id)
        gateway_subnet, gateway_ip = self._resolve_external_gateway(
            network_id, gateway_subnet, gateway_ip, lr=lr
        )
        if not self._is_gateway_unchanged(lr, gateway_subnet, gateway_ip):
            # Re-sending the current gateway (e.g. to toggle enable_snat)
            # must not fail on the gateway ip being in use by this router.
            self._validate_external_gateway(
                gateway_ip, gateway_subnet, network_id
            )

        with self.tx_manager.transaction() as tx:
            self._update_router(
                lr,
                router_id,
                name,
                enabled,
                network_id,
                gateway_subnet,
                gateway_ip,
                routes,
                enable_snat,
                description,
                tx,
            )
            existing_gw_lsp_id = lr.external_ids.get(
                RouterMapper.OVN_ROUTER_GATEWAY_PORT
            )
            if remove_gateway and existing_gw_lsp_id:
                self._delete_router_interface_by_port(
                    router_id, existing_gw_lsp_id, tx
                )
        self._sync_router_snat(router_id)
        return self.get_router(router_id)

    def _update_router(
        self,
        lr,
        router_id,
        name,
        enabled,
        network_id,
        gateway_subnet,
        gateway_ip,
        routes,
        enable_snat,
        description,
        tx,
    ):
        """
        The writes of update_router, all in its transaction: routes, the
        replaced gateway, the router's columns and the new gateway.
        """
        has_gateway = bool(
            network_id
            or lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        )
        if routes is not None:
            # The default route of the gateway is not one of the routes the
            # client sets: it is not listed, a PUT does not remove it, and
            # a router with a gateway can not get another default route.
            validate.no_default_gateway_in_routes(has_gateway, routes)

            added_routes, removed_routes = ip_utils.diff_routes(
                routes, self._client_routes(lr)
            )
            self.ovn_north.remove_extra_routes(
                router_id, removed_routes, transaction=tx
            )
            self.ovn_north.add_extra_routes(
                router_id, added_routes, transaction=tx
            )

        existing_gw_lsp_id = lr.external_ids.get(
            RouterMapper.OVN_ROUTER_GATEWAY_PORT
        )
        is_updated_gw_different_than_existing = (
            self._is_updated_gw_different_than_existing(
                lr,
                gateway_subnet,
                gateway_ip,
                uuid.UUID(existing_gw_lsp_id) if existing_gw_lsp_id else None,
            )
        )
        if is_updated_gw_different_than_existing:
            self._validate_gateway_change_keeps_floatingips(
                router_id, existing_gw_lsp_id, network_id
            )
            self._delete_router_interface_by_port(
                router_id, existing_gw_lsp_id, tx, replaced=True
            )
        should_external_gw_be_added = (
            is_updated_gw_different_than_existing
            or (gateway_subnet and not existing_gw_lsp_id)
        )
        # Re-sending the current gateway must not reserve its address again:
        # removing the gateway releases it once only.
        if should_external_gw_be_added:
            self._reserve_network_ip(network_id, gateway_ip, tx)

        tx.add(
            self.ovn_north.create_ovn_update_command(
                ovnconst.TABLE_LR, router_id
            )
            .add(ovnconst.ROW_LR_NAME, name, name)
            .add(ovnconst.ROW_LR_ENABLED, enabled)
            .add(
                ovnconst.ROW_LR_EXTERNAL_IDS,
                {RouterMapper.OVN_DESCRIPTION: description},
                description is not None,
            )
            .build_command()
        )

        if should_external_gw_be_added:
            self._add_external_gateway_to_router(
                gateway_ip, gateway_subnet, network_id, router_id, tx
            )
        self._set_router_snat_flag(router_id, enable_snat, tx)

    def delete_router(self, router_id):
        lr = self.ovn_north.get_lr(lr_id=router_id)
        existing_gw_lsp_id = lr.external_ids.get(
            RouterMapper.OVN_ROUTER_GATEWAY_PORT
        )
        # Validate everything before touching the router, so a refused
        # request does not leave it half deleted.
        self._validate_router_has_no_floatingips(router_id)
        gw_lrp = (
            self.ovn_north.get_lrp(lsp_id=existing_gw_lsp_id)
            if existing_gw_lsp_id
            else None
        )
        interfaces = [
            lrp
            for lrp in lr.ports
            if gw_lrp is None or lrp.uuid != gw_lrp.uuid
        ]
        if interfaces:
            raise ConflictError(
                f'Router {router_id} still has interfaces attached, '
                'remove them first'
            )
        with self.tx_manager.transaction() as tx:
            if existing_gw_lsp_id:
                self._delete_router_interface_by_port(
                    router_id, existing_gw_lsp_id, tx
                )
            self.ovn_north.remove_router(router_id, transaction=tx)

    def _validate_router_exists(self, router_id):
        try:
            self.idl.lookup(ovnconst.TABLE_LR, router_id)
        except RowNotFound:
            raise ElementNotFoundError(
                'Router {router} does not exist'.format(router=router_id)
            )
