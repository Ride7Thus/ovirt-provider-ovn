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

from collections import namedtuple
import constants as ovnconst
from ovirt_provider_config_common import dhcp_mtu
from ovirt_provider_config_common import tenant_id
from ovirt_provider_config_common import max_allowed_mtu
from ovirt_provider_config_common import dns_enabled
import neutron.dns as dns
import neutron.metadata as metadata
import neutron.service_proxy as service_proxy
from neutron.mappers.base import Mapper
from neutron.mappers.base import RestDataError


Network = namedtuple('Network', ['ls', 'localnet_lsp'])


class NetworkMapper(Mapper):
    # The names of properties received/sent in a REST request
    REST_MTU = 'mtu'
    REST_NETWORK_ID = 'id'
    REST_NETWORK_NAME = 'name'
    REST_STATUS = 'status'
    REST_PROVIDER_NETWORK_TYPE = 'provider:network_type'
    REST_PROVIDER_PHYSICAL_NETWORK = 'provider:physical_network'
    REST_PROVIDER_SEGMENTATION_ID = 'provider:segmentation_id'
    REST_PORT_SECURITY_ENABLED = 'port_security_enabled'
    REST_OVN_METADATA_ENABLED = 'ovn_metadata_enabled'
    REST_OVN_SERVICE_PROXY_ENABLED = 'ovn_service_proxy_enabled'
    REST_OVN_SERVICE_PROXY_IP = 'ovn_service_proxy_ip'
    REST_OVN_SERVICE_PROXY_PORT = 'ovn_service_proxy_port'
    REST_SEGMENTS = 'segments'
    REST_ROUTER_EXTERNAL = 'router:external'
    REST_ADMIN_STATE_UP = 'admin_state_up'
    PROVIDER_ATTRIBUTES = (
        REST_PROVIDER_NETWORK_TYPE,
        REST_PROVIDER_PHYSICAL_NETWORK,
        REST_PROVIDER_SEGMENTATION_ID,
    )

    OVN_MTU = 'mtu'
    OVN_NETWORK_NAME = 'ovirt_network_name'
    OVN_NETWORK_PORT_SECURITY = 'ovirt_port_security'
    OVN_ROUTER_EXTERNAL = 'ovirt_router_external'
    NETWORK_TYPE_FLAT = 'flat'
    NETWORK_TYPE_VLAN = 'vlan'

    OVN_SUBNET = 'subnet'
    OVN_IPV6_PREFIX = 'ipv6_prefix'

    NETWORK_STATUS_ACTIVE = 'ACTIVE'

    @staticmethod
    def with_segments_flattened(rest_data):
        """
        The request with a single segment of the multiprovider extension
        (segments: [{provider:...}], as Terraform sends it) turned into the
        provider:* attributes. A segmentation id of 0 or null means none.
        """
        segments = rest_data.get(NetworkMapper.REST_SEGMENTS)
        if segments is None:
            return rest_data
        if not isinstance(segments, list) or len(segments) != 1:
            raise PhysicalNetworkProviderDataError(
                'segments must list exactly one segment, the provider '
                'supports one physical network per network'
            )
        [segment] = segments
        if not isinstance(segment, dict):
            raise PhysicalNetworkProviderDataError('a segment is an object')
        if any(key in rest_data for key in NetworkMapper.PROVIDER_ATTRIBUTES):
            raise PhysicalNetworkProviderDataError(
                'segments can not be used together with provider:* '
                'attributes'
            )
        flattened = {
            key: value
            for key, value in rest_data.items()
            if key != NetworkMapper.REST_SEGMENTS
        }
        for key in NetworkMapper.PROVIDER_ATTRIBUTES:
            value = segment.get(key)
            if value is None or (
                key == NetworkMapper.REST_PROVIDER_SEGMENTATION_ID
                and value == 0
            ):
                continue
            flattened[key] = value
        return flattened

    @staticmethod
    def rest2row(wrapped_self, func, rest_network_data, network_id):
        rest_network_data = NetworkMapper.with_segments_flattened(
            rest_network_data
        )
        network_name = rest_network_data.get(NetworkMapper.REST_NETWORK_NAME)
        provider_physical_network = rest_network_data.get(
            NetworkMapper.REST_PROVIDER_PHYSICAL_NETWORK
        )
        provider_segmentation_id = rest_network_data.get(
            NetworkMapper.REST_PROVIDER_SEGMENTATION_ID
        )
        if provider_segmentation_id is not None:
            provider_segmentation_id = int(provider_segmentation_id)
        mtu = rest_network_data.get(NetworkMapper.REST_MTU)
        port_security = rest_network_data.get(
            NetworkMapper.REST_PORT_SECURITY_ENABLED
        )
        ovn_metadata = rest_network_data.get(
            NetworkMapper.REST_OVN_METADATA_ENABLED
        )
        ovn_service_proxy = rest_network_data.get(
            NetworkMapper.REST_OVN_SERVICE_PROXY_ENABLED
        )
        dns_domain = NetworkMapper.dns_domain_from_rest(rest_network_data)
        description = Mapper.description_from_rest(rest_network_data)
        external = rest_network_data.get(NetworkMapper.REST_ROUTER_EXTERNAL)
        if network_id:
            return func(
                wrapped_self,
                network_id,
                name=network_name,
                localnet=provider_physical_network,
                vlan=provider_segmentation_id,
                mtu=mtu,
                port_security_enabled=port_security,
                ovn_metadata_enabled=ovn_metadata,
                ovn_service_proxy_enabled=ovn_service_proxy,
                description=description,
                external=external,
                dns_domain=dns_domain,
            )
        return func(
            wrapped_self,
            name=network_name,
            localnet=provider_physical_network,
            vlan=provider_segmentation_id,
            mtu=mtu,
            port_security_enabled=port_security,
            ovn_metadata_enabled=ovn_metadata,
            ovn_service_proxy_enabled=ovn_service_proxy,
            description=description,
            external=external,
            dns_domain=dns_domain,
        )

    @staticmethod
    def dns_domain_from_rest(rest_data):
        """
        The dns_domain of the request in lower case, None when it has none or
        the dns-integration option is off: the provider then ignores it, as
        it did before the option existed.
        """
        if not dns_enabled() or dns.REST_DNS_DOMAIN not in rest_data:
            return None
        value = rest_data[dns.REST_DNS_DOMAIN]
        try:
            return dns.validate_dns_domain('' if value is None else value)
        except dns.DnsValueError as e:
            raise RestDataError(
                'Invalid input for dns_domain. Reason: {}.'.format(e)
            )

    @staticmethod
    def row2rest(network):
        if not network:
            return {}
        ls, localnet_lsp = network.ls, network.localnet_lsp
        network_name = ls.external_ids.get(NetworkMapper.OVN_NETWORK_NAME)
        result = {
            NetworkMapper.REST_NETWORK_ID: str(ls.uuid),
            NetworkMapper.REST_NETWORK_NAME: network_name or ls.name,
            NetworkMapper.REST_TENANT_ID: tenant_id(),
            NetworkMapper.REST_STATUS: NetworkMapper.NETWORK_STATUS_ACTIVE,
            NetworkMapper.REST_ADMIN_STATE_UP: True,
            NetworkMapper.REST_ROUTER_EXTERNAL: Mapper._str2bool(
                str(
                    ls.external_ids.get(
                        NetworkMapper.OVN_ROUTER_EXTERNAL, False
                    )
                )
            ),
            NetworkMapper.REST_PORT_SECURITY_ENABLED: Mapper._str2bool(
                str(
                    ls.external_ids.get(
                        NetworkMapper.OVN_NETWORK_PORT_SECURITY, False
                    )
                )
            ),
            NetworkMapper.REST_OVN_METADATA_ENABLED: Mapper._str2bool(
                str(ls.external_ids.get(metadata.OVN_METADATA_ENABLED, False))
            ),
            Mapper.REST_DESCRIPTION: Mapper.description_to_rest(
                ls.external_ids
            ),
        }
        result[NetworkMapper.REST_MTU] = int(
            ls.external_ids.get(NetworkMapper.OVN_MTU, dhcp_mtu())
        )
        result.update(NetworkMapper._row2rest_service_proxy(ls))
        if dns_enabled():
            result[dns.REST_DNS_DOMAIN] = ls.external_ids.get(
                dns.LS_DOMAIN, ''
            )
        result.update(NetworkMapper._row2rest_localnet(localnet_lsp))
        return result

    @staticmethod
    def _row2rest_service_proxy(ls):
        """
        The flag, and the address and TCP port of the service proxy port,
        both None while the network has no such port.
        """
        port = service_proxy.find_service_proxy_port(ls)
        return {
            NetworkMapper.REST_OVN_SERVICE_PROXY_ENABLED: Mapper._str2bool(
                str(
                    ls.external_ids.get(
                        service_proxy.OVN_SERVICE_PROXY_ENABLED, False
                    )
                )
            ),
            NetworkMapper.REST_OVN_SERVICE_PROXY_IP: (
                service_proxy.service_proxy_ip(port)
            ),
            NetworkMapper.REST_OVN_SERVICE_PROXY_PORT: (
                service_proxy.service_proxy_tcp_port(port)
            ),
        }

    @staticmethod
    def _row2rest_localnet(localnet_lsp):
        if not localnet_lsp:
            return {}
        result = {
            NetworkMapper.REST_PROVIDER_PHYSICAL_NETWORK: localnet_lsp.options.get(  # noqa: E501
                ovnconst.LSP_OPTION_NETWORK_NAME
            )
        }
        ovn_vlan = localnet_lsp.tag
        if ovn_vlan:
            result[NetworkMapper.REST_PROVIDER_SEGMENTATION_ID] = int(
                ovn_vlan[0]
            )
            result[NetworkMapper.REST_PROVIDER_NETWORK_TYPE] = (
                NetworkMapper.NETWORK_TYPE_VLAN
            )
        else:
            result[NetworkMapper.REST_PROVIDER_NETWORK_TYPE] = (
                NetworkMapper.NETWORK_TYPE_FLAT
            )
        return result

    @staticmethod
    def validate_add_rest_input(rest_data):
        NetworkMapper._validate_rest_input(rest_data)

    @staticmethod
    def validate_update_rest_input(rest_data):
        NetworkMapper._validate_rest_input(rest_data, check_name=False)

    @staticmethod
    def _validate_rest_input(rest_data, check_name=True):
        rest_data = NetworkMapper.with_segments_flattened(rest_data)
        if check_name and NetworkMapper.REST_NETWORK_NAME not in rest_data:
            raise NetworkNameRequiredDataError()
        Mapper._boolean_or_exception(
            NetworkMapper.REST_PORT_SECURITY_ENABLED,
            rest_data.get(NetworkMapper.REST_PORT_SECURITY_ENABLED, False),
        )
        Mapper._boolean_or_exception(
            NetworkMapper.REST_ROUTER_EXTERNAL,
            rest_data.get(NetworkMapper.REST_ROUTER_EXTERNAL, False),
        )
        admin_state_up = rest_data.get(NetworkMapper.REST_ADMIN_STATE_UP, True)
        Mapper._boolean_or_exception(
            NetworkMapper.REST_ADMIN_STATE_UP, admin_state_up
        )
        if not admin_state_up:
            raise RestDataError(
                'admin_state_up false is not supported for networks: an '
                'OVN logical switch can not be disabled'
            )
        Mapper._boolean_or_exception(
            NetworkMapper.REST_OVN_METADATA_ENABLED,
            rest_data.get(NetworkMapper.REST_OVN_METADATA_ENABLED, False),
        )
        Mapper._boolean_or_exception(
            NetworkMapper.REST_OVN_SERVICE_PROXY_ENABLED,
            rest_data.get(NetworkMapper.REST_OVN_SERVICE_PROXY_ENABLED, False),
        )
        NetworkMapper._validate_rest_input_provider_network(rest_data)
        NetworkMapper._validate_rest_input_max_mtu(
            rest_data.get(NetworkMapper.REST_MTU)
        )

    @staticmethod
    def _validate_rest_input_provider_network(rest_data):
        network_type = rest_data.get(NetworkMapper.REST_PROVIDER_NETWORK_TYPE)
        if not network_type:
            if NetworkMapper.REST_PROVIDER_PHYSICAL_NETWORK in rest_data:
                raise PhysicalNetworkProviderDataError(
                    'provider:physical_network cannot be used without a '
                    'specified provider:network_type'
                )
            elif NetworkMapper.REST_PROVIDER_SEGMENTATION_ID in rest_data:
                raise PhysicalNetworkProviderDataError(
                    'provider:segmentation_id cannot be used without a '
                    'specified provider:network_type'
                )
        elif network_type == NetworkMapper.NETWORK_TYPE_FLAT:
            if NetworkMapper.REST_PROVIDER_PHYSICAL_NETWORK not in rest_data:
                raise PhysicalNetworkProviderDataError(
                    'provider:physical_network is mandatory for network type '
                    'flat'
                )
            elif NetworkMapper.REST_PROVIDER_SEGMENTATION_ID in rest_data:
                raise PhysicalNetworkProviderDataError(
                    'provider:segmentation_id can only be used with network '
                    'type vlan'
                )
        elif network_type == NetworkMapper.NETWORK_TYPE_VLAN:
            if NetworkMapper.REST_PROVIDER_SEGMENTATION_ID not in rest_data:
                raise PhysicalNetworkProviderDataError(
                    'provider:segmentation_id is mandatory for network type '
                    'vlan'
                )
            elif NetworkMapper.REST_PROVIDER_PHYSICAL_NETWORK not in rest_data:
                raise PhysicalNetworkProviderDataError(
                    'provider:physical_network is mandatory for network type '
                    'vlan'
                )
            NetworkMapper._validate_vlan_id(
                rest_data[NetworkMapper.REST_PROVIDER_SEGMENTATION_ID]
            )
        else:
            raise PhysicalNetworkProviderDataError(
                'provider:network_type [{}] is not supported'.format(
                    network_type
                )
            )

    @staticmethod
    def _validate_vlan_id(vlan):
        """
        A VLAN id from 1 to 4094, as an integer or, as the OpenStack CLI
        sends it, a string of one.
        """
        valid = (isinstance(vlan, int) and not isinstance(vlan, bool)) or (
            isinstance(vlan, str) and vlan.strip().isdigit()
        )
        if not valid or not 1 <= int(vlan) <= 4094:
            raise PhysicalNetworkProviderDataError(
                'provider:segmentation_id must be a VLAN id from 1 to 4094, '
                'not {!r}'.format(vlan)
            )

    @staticmethod
    def _validate_rest_input_max_mtu(mtu):
        configured_max_mtu = max_allowed_mtu()
        if configured_max_mtu != 0 and mtu > configured_max_mtu:
            raise InvalidMtuDataError(
                'Requested MTU is too big, maximum is {max_mtu}'.format(
                    max_mtu=configured_max_mtu
                )
            )


class NetworkNameRequiredDataError(RestDataError):
    message = 'Network name is a required parameter'

    def __init__(self):
        super(NetworkNameRequiredDataError, self).__init__(self.message)


class InvalidMtuDataError(RestDataError):
    pass


class PhysicalNetworkProviderDataError(RestDataError):
    pass
