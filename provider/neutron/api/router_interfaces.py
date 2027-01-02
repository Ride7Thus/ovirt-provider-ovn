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

import constants as ovnconst
import neutron.ip as ip_utils
import neutron.service_proxy as service_proxy
import neutron.validation as validate
from handlers.base_handler import BadRequestError
from handlers.base_handler import ElementNotFoundError
from neutron.mappers.routers import AddRouterInterfaceMapper
from neutron.mappers.networks import NetworkMapper
from neutron.mappers.routers import RemoveRouterInterfaceMapper
from neutron.mappers.routers import RouterInterface
from neutron.mappers.routers import RouterMapper
from neutron.mappers.subnets import SubnetMapper
from neutron.api.base import NeutronApiBase


# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member


class RouterInterfacesApi(NeutronApiBase):
    """Subnets and ports attached to routers."""

    def _create_router_port_name(self, port_id):
        # LSP will reference this LRP by name (port parameter),
        # for convinience we will set the name to the id of the matching LSP
        # with an 'lrp' prefix.
        # We need the prefix due to an ovn issue in OVN lookup (bug pending)
        return ovnconst.ROUTER_PORT_NAME_PREFIX + str(port_id)

    def _get_subnet_gateway_router_id(self, subnet):
        return subnet.external_ids.get(SubnetMapper.OVN_GATEWAY_ROUTER_ID)

    def _set_subnet_gateway_router(self, subnet_id, router_id, transaction):
        self.ovn_north.db_set(
            ovnconst.TABLE_DHCP_Options,
            subnet_id,
            (
                ovnconst.ROW_DHCP_EXTERNAL_IDS,
                {SubnetMapper.OVN_GATEWAY_ROUTER_ID: router_id},
            ),
            transaction=transaction,
        )

    def _clear_subnet_gateway_router(self, subnet_id, transaction):
        self.ovn_north.remove_key_from_column(
            ovnconst.TABLE_DHCP_Options,
            subnet_id,
            ovnconst.ROW_DHCP_EXTERNAL_IDS,
            SubnetMapper.OVN_GATEWAY_ROUTER_ID,
            transaction=transaction,
        )

    def _validate_create_routing_lsp_by_subnet(
        self, network_id, subnet_id, router_id=None, is_external_gateway=False
    ):
        existing_subnet_for_network = self.ovn_north.get_dhcp(ls_id=network_id)
        existing_router_for_subnet = self._get_subnet_gateway_router_id(
            existing_subnet_for_network
        )
        validate.create_routing_lsp_by_subnet(
            network_id,
            subnet_id,
            existing_subnet_for_network,
            existing_router_for_subnet,
            router_id,
            is_external_gateway=is_external_gateway,
        )
        if router_id:
            router = self.ovn_north.get_lr(lr_id=router_id)
            self._validate_subnet_is_not_on_router(subnet_id, router_id)
            validate.unique_gateway_per_router(
                router,
                existing_subnet_for_network,
                self._get_router_gateways(router),
            )

    def _get_router_gateways(self, router):
        router_ports = (
            self.ovn_north.list_lrp(router_id=router.uuid) if router else []
        )
        return sum(
            [lrp[ovnconst.ROW_LRP_NETWORKS] for lrp in router_ports], []
        )

    def _create_routing_lsp_by_subnet(self, subnet_id, router_id, transaction):
        subnet = self.ovn_north.get_dhcp(dhcp_id=subnet_id)
        network_id = subnet.external_ids.get(SubnetMapper.OVN_NETWORK_ID)
        self._validate_create_routing_lsp_by_subnet(
            network_id, subnet_id, router_id
        )
        lrp_ip = self._get_ip_from_subnet(subnet, network_id, router_id)
        lsp_id = self._create_port(
            ovnconst.ROUTER_SWITCH_PORT_NAME,
            network_id,
            transaction=transaction,
        )
        lrp_name = self._create_router_port_name(lsp_id)
        self._connect_port_to_router(
            lsp_id,
            lrp_name,
            router_id,
            transaction,
            name=ovnconst.ROUTER_SWITCH_PORT_NAME,
            is_enabled=True,
        )
        self._set_subnet_gateway_router(subnet_id, router_id, transaction)
        return (
            str(lsp_id),
            lrp_name,
            lrp_ip,
            network_id,
            ip_utils.random_unique_mac(
                self.ovn_north.list_lsp(), self.ovn_north.list_lrp()
            ),
        )

    def _validate_subnet_is_not_on_router(self, subnet_id, router_id):
        if self._is_subnet_on_router(router_id, subnet_id):
            raise BadRequestError(
                'Bad router request: Router already has a port on subnet'
                ' {subnet}'.format(subnet=subnet_id)
            )

    def _update_routing_lsp_by_port(self, port_id, router_id, transaction):
        port = self._wait_for_dynamic_address(
            self.ovn_north.get_lsp(lsp_id=port_id)
        )
        if service_proxy.is_provider_localport(port):
            raise ElementNotFoundError(f'Port {port_id} does not exist')
        if port.type == ovnconst.LSP_TYPE_ROUTER:
            raise BadRequestError(
                'Can not add {port} to router. Port is already connected to a'
                ' router'.format(port=port_id)
            )
        subnet = self.ovn_north.get_dhcp(lsp_id=port.uuid)
        self._validate_subnet_is_not_on_router(subnet.uuid, router_id)

        lrp_ipmask = self._get_ip_netmask_for_lrp(port, router_id, subnet.cidr)
        lrp_name = self._create_router_port_name(port.name)
        mac = ip_utils.get_port_mac(port)
        self._connect_port_to_router(
            port.uuid,
            lrp_name,
            router_id,
            transaction,
            is_enabled=True,
            existing_port=True,
        )
        return (
            port_id,
            lrp_name,
            lrp_ipmask,
            str(self._get_port_network(port).uuid),
            mac,
        )

    def _get_ip_netmask_for_lrp(self, lsp, lr_id, ls_cidr):
        lsp_ip = ip_utils.get_port_ip(lsp)
        validate.port_ip_for_router(lsp_ip, lsp, lr_id)
        if len(ip_utils.get_port_ips(lsp)) > 1:
            raise BadRequestError(
                f'Unable to attach port {lsp.name} to router {lr_id}: a '
                'router port can have only one fixed IP'
            )
        validate.port_added_to_lr_must_have_subnet(
            ls_cidr, str(lsp.uuid), lr_id
        )
        return ip_utils.get_ip_with_mask(ip=lsp_ip, cidr=ls_cidr)

    @AddRouterInterfaceMapper.validate_update
    @AddRouterInterfaceMapper.map_from_rest
    @AddRouterInterfaceMapper.map_to_rest
    def add_router_interface(self, router_id, subnet_id=None, port_id=None):
        """
        Attach a subnet or a port to a router. The switch port, its link to
        the router, the subnet's gateway router and the router port are
        written in one transaction; SNAT and the load balancers, which are
        computed from the committed topology, are synced after it.
        """
        self._validate_router_exists(router_id)
        with self.tx_manager.transaction() as tx:
            port_id, lrp_name, lrp_ip, network_id, mac = (
                self._create_routing_lsp_by_subnet(subnet_id, router_id, tx)
                if subnet_id
                else self._update_routing_lsp_by_port(port_id, router_id, tx)
            )
            subnet = (
                self.ovn_north.get_dhcp(dhcp_id=subnet_id)
                if subnet_id
                else self.ovn_north.get_dhcp(ls_id=network_id)
            )
            self.ovn_north.add_lrp(
                router_id,
                lrp_name,
                mac=mac,
                lrp_ip=lrp_ip,
                ipv6_ra_configs=self._get_ra_configs(subnet),
                transaction=tx,
            )
        self._sync_router_snat(router_id)
        self._resync_load_balancers()

        return RouterInterface(
            id=router_id,
            ls_id=network_id,
            lsp_id=port_id,
            dhcp_options_id=subnet_id or str(subnet.uuid),
        )

    def _get_ra_configs(self, subnet):
        network = self.ovn_north.get_ls(dhcp=subnet)
        return self._build_ra_config_dict(
            subnet, network.external_ids.get(NetworkMapper.OVN_MTU)
        )

    @staticmethod
    def _build_ra_config_dict(subnet, mtu=None):
        if not ip_utils.is_subnet_ipv6(subnet):
            return {}
        ra_options = {
            ovnconst.ROW_LRP_IPV6_ADDRESS_MODE: subnet.external_ids.get(
                SubnetMapper.OVN_IPV6_ADDRESS_MODE
            ),
            ovnconst.ROW_LRP_IPV6_SEND_PERIODIC: "true",
        }
        if mtu:
            ra_options[ovnconst.ROW_LRP_IPV6_MTU] = mtu
        return ra_options

    def _get_ip_from_subnet(self, subnet, network_id, router_id):
        validate.attach_network_to_router_by_subnet(
            subnet, network_id, router_id
        )
        subnet_gateway = ip_utils.get_subnet_gateway(subnet)
        subnet_netmask = ip_utils.get_mask_from_subnet(subnet)
        return f'{subnet_gateway}/{subnet_netmask}'

    def _get_ip_from_addresses(self, addresses):
        if not addresses:
            return None
        address_parts = addresses[0].split(' ')
        return address_parts[1] if len(address_parts) > 1 else None

    @RemoveRouterInterfaceMapper.validate_update
    @RemoveRouterInterfaceMapper.map_from_rest
    @RemoveRouterInterfaceMapper.map_to_rest
    def delete_router_interface(self, router_id, subnet_id=None, port_id=None):
        """
        Detach a subnet or a port from a router in one transaction; SNAT
        and the load balancers are synced after it.
        """
        with self.tx_manager.transaction() as tx:
            if subnet_id and port_id:
                result = self._delete_router_interface_by_subnet_and_port(
                    router_id, subnet_id, port_id, tx
                )
            elif subnet_id:
                result = self._delete_router_interface_by_subnet(
                    router_id, subnet_id, tx
                )
            else:
                result = self._delete_router_interface_by_port(
                    router_id, port_id, tx
                )
        self._sync_router_snat(router_id)
        self._resync_load_balancers()
        return result

    def _delete_router_interface_by_port(
        self, router_id, port_id, transaction, replaced=False
    ):
        """
        Delete the router port and its switch port; replaced is True when
        it is the gateway port and a new gateway is added in the same
        transaction.
        """
        lsp = self.ovn_north.get_lsp(lsp_name=port_id)
        validate.port_is_connected_to_router(lsp)
        self._validate_interface_not_used_by_floatingips(router_id, lsp)
        self._validate_interface_not_used_by_load_balancers(router_id, lsp)

        subnet = self.ovn_north.get_dhcp(lsp_id=lsp.uuid)
        subnet_id = str(subnet.uuid)
        lrp = self.ovn_north.get_lrp(lsp_id=port_id)
        lrp_ip = ip_utils.get_ip_from_cidr(lrp.networks[0])
        lr = self.ovn_north.get_lr(lr_id=router_id)
        ls_id = str(self.ovn_north.get_ls(dhcp=subnet).uuid)

        is_subnet_gateway = (
            subnet
            and self._is_subnet_on_router(router_id, subnet_id)
            and lrp_ip == ip_utils.get_subnet_gateway(subnet)
        )
        self._delete_router_interface(router_id, port_id, lrp, lr, transaction)
        if is_subnet_gateway:
            self._clear_subnet_gateway_router(str(subnet.uuid), transaction)

        lr_gw_port = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        if port_id == lr_gw_port:
            self._remove_lr_gw_port(
                lr, ls_id, lrp_ip, transaction, replaced=replaced
            )
        return RouterInterface(
            id=router_id,
            ls_id=ls_id,
            lsp_id=port_id,
            dhcp_options_id=subnet_id,
        )

    def _is_subnet_on_router(self, router_id, subnet_id):
        lr = self.ovn_north.get_lr(lr_id=router_id)
        for lrp in lr.ports:
            lsp_id = self.ovn_north.get_lsp(lrp=lrp).uuid
            lrp_subnet = self.ovn_north.get_dhcp(lsp_id=lsp_id)
            if str(lrp_subnet.uuid) == subnet_id:
                return True
        return False

    def _delete_router_interface(self, router_id, port_id, lrp, lr, tx):
        if lrp not in lr.ports:
            raise BadRequestError(
                'Port {port} is not connected to router {router}'.format(
                    port=port_id, router=router_id
                )
            )
        self.ovn_north.remove_lrp(lrp.uuid, transaction=tx)
        self.ovn_north.remove_lsp(port_id, transaction=tx)

    def _delete_router_interface_by_subnet_and_port(
        self, router_id, subnet_id, port_id, transaction
    ):
        subnet = self.ovn_north.get_dhcp(dhcp_id=subnet_id)
        network_id = subnet.external_ids[SubnetMapper.OVN_NETWORK_ID]
        network = self.ovn_north.get_ls(ls_id=network_id)
        lsp = self.ovn_north.get_lsp(lsp_id=port_id)
        validate.port_does_not_belong_to_subnet(lsp, network, subnet_id)
        return self._delete_router_interface_by_port(
            router_id, port_id, transaction
        )

    def _delete_router_interface_by_subnet(
        self, router_id, subnet_id, transaction
    ):
        lr = self.ovn_north.get_lr(lr_id=router_id)
        subnet = self.ovn_north.get_dhcp(dhcp_id=subnet_id)
        network_id = subnet.external_ids[SubnetMapper.OVN_NETWORK_ID]
        network = self.ovn_north.get_ls(ls_id=network_id)
        lr_gw_port = lr.external_ids.get(RouterMapper.OVN_ROUTER_GATEWAY_PORT)
        deleted_lsp_id = None
        for lrp in lr.ports:
            lsp = self.ovn_north.get_lsp(lrp=lrp)
            if lsp in network.ports:
                self._validate_interface_not_used_by_floatingips(
                    router_id, lsp
                )
                self._validate_interface_not_used_by_load_balancers(
                    router_id, lsp
                )
        for lrp in lr.ports:
            lsp = self.ovn_north.get_lsp(lrp=lrp)
            # The port id is the LSP name, as the gateway port stored in
            # the router's external_ids, not the OVSDB row uuid.
            lsp_id = lsp.name
            if lsp in network.ports:
                deleted_lsp_id = lsp_id
                self._delete_router_interface(
                    router_id, lsp_id, lrp, lr, transaction
                )
                if lsp_id == lr_gw_port:
                    self._remove_lr_gw_port(
                        lr,
                        network_id,
                        ip_utils.get_ip_from_cidr(lrp.networks[0]),
                        transaction,
                    )
        subnet_gw_router_id = self._get_subnet_gateway_router_id(subnet)
        if subnet_gw_router_id == router_id:
            self._clear_subnet_gateway_router(str(subnet.uuid), transaction)

        if not deleted_lsp_id:
            raise BadRequestError(
                'Subnet {subnet_id} is not connected to router {router_id}'.format(  # noqa: E501
                    subnet_id=subnet_id, router_id=router_id
                )
            )
        return RouterInterface(
            id=router_id,
            ls_id=network_id,
            lsp_id=deleted_lsp_id,
            dhcp_options_id=subnet_id,
        )
