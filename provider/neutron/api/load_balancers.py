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
Load balancers (Octavia v2 API with the semantics of the ovn provider).

A load balancer is stored as a JSON model in the external_ids of its VIP
port, see neutron.mappers.load_balancers. Every request reads the model,
changes it in memory, validates it against the network topology and then,
in one transaction, writes it back and lets LbSyncCommand bring the OVN
Load_Balancer rows in line with it.

The VIP port is never bound, but its 'MAC address' entry keeps the VIP
out of the dynamic addresses ovn-northd hands out and gives routers the
MAC of a floating IP's VIP. It also gets the 'unknown' address: northd
then adds no ARP responder for the port, so a client on the VIP's subnet
is answered by the router of the subnet, to whose MAC the switch can
deliver the packet after the load balancer translated its destination.
With the VIP's MAC the switch would deliver it to the unbound VIP port
(docs/specs/nlb.md, "The VIP port").

A load balancer has no DNS name of its own: its VIP is named by the
dns_name of the VIP port (docs/specs/dns.md, "Names of load balancers"),
so deleting a load balancer with its named VIP port removes the records
of that name (sync_dns after the commit).
"""
from __future__ import absolute_import

from netaddr import IPAddress
from netaddr import IPNetwork

import constants as ovnconst
import neutron.dns as dns
import neutron.ip as ip_utils
import neutron.mappers.load_balancers as lbm
import neutron.service_proxy as service_proxy
import ovn_connection
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.api.base import NeutronApiBase
from neutron.api.base import address_allocation_lock
from neutron.mappers.base import RestDataError
from neutron.mappers.floating_ips import FloatingipMapper
from neutron.mappers.ports import PortMapper
from neutron.mappers.subnets import SubnetMapper
from ovndb import lb_render
from ovndb.lb_commands import LbSyncCommand
from ovndb.lb_commands import LbValidateCommand
from ovndb.lb_commands import OVN_LB_HM_PORT
from ovndb.lb_commands import OVN_LB_MODEL
from ovndb.lb_commands import dump_model
from ovndb.lb_commands import load_model

# The resource APIs are mixins of NeutronApi and call each other through
# it, which pylint can not see.
# pylint: disable=no-member

OVN_LB_ID = lb_render.OVN_LB_ID


def _not_found(kind, obj_id):
    return ElementNotFoundError(f'{kind} {obj_id} not found')


class LoadBalancersApi(NeutronApiBase):
    """Load balancers, listeners, pools, members and health monitors."""

    # Reading

    def _list_lb_vip_lsps(self):
        return [
            lsp
            for lsp in self.ovn_north.list_lsp()
            if OVN_LB_ID in lsp.external_ids
            and OVN_LB_MODEL in lsp.external_ids
        ]

    def _list_lb_models(self):
        return [(lsp, load_model(lsp)) for lsp in self._list_lb_vip_lsps()]

    def _get_lb_model(self, lb_id):
        for lsp, model in self._list_lb_models():
            if model['id'] == lb_id:
                return lsp, model
        raise _not_found('Load balancer', lb_id)

    def _find_listener(self, listener_id):
        for lsp, model in self._list_lb_models():
            if listener_id in model['listeners']:
                return lsp, model, model['listeners'][listener_id]
        raise _not_found('Listener', listener_id)

    def _find_pool(self, pool_id):
        for lsp, model in self._list_lb_models():
            if pool_id in model['pools']:
                return lsp, model, model['pools'][pool_id]
        raise _not_found('Pool', pool_id)

    def _find_member(self, pool_id, member_id):
        lsp, model, pool = self._find_pool(pool_id)
        if member_id not in pool['members']:
            raise _not_found('Member', member_id)
        return lsp, model, pool, pool['members'][member_id]

    def _find_health_monitor(self, health_monitor_id):
        for lsp, model in self._list_lb_models():
            if health_monitor_id in model['healthmonitors']:
                return (
                    lsp,
                    model,
                    model['healthmonitors'][health_monitor_id],
                )
        raise _not_found('Health monitor', health_monitor_id)

    def _is_lb_vip_port(self, lsp):
        return OVN_LB_ID in lsp.external_ids

    def _is_lb_health_check_port(self, lsp):
        return OVN_LB_HM_PORT in lsp.external_ids

    # Statuses

    def _member_monitor_status(self, model):
        if not any(
            pool.get('healthmonitor_id') for pool in model['pools'].values()
        ):
            return None
        monitors = ovn_connection.list_service_monitors()
        if monitors is None:
            return None
        index = {
            (str(monitor.ip), int(monitor.port), str(monitor.protocol[0])): (
                str(monitor.status[0]) if monitor.status else None
            )
            for monitor in monitors
            if monitor.protocol
        }

        def status(pool, member):
            return index.get(
                (
                    member['address'],
                    member['protocol_port'],
                    pool['protocol'].lower(),
                )
            )

        return status

    def _statuses(self, model):
        return lbm.compute_operating_statuses(
            model, self._member_monitor_status(model)
        )

    # Writing

    def _validate_model(self, model):
        ovn_connection.execute(LbValidateCommand(self.idl, model))

    def _health_check_port_plan(self, models, reserved):
        """
        Health check source ports to create and to delete so that every
        subnet with monitored members of the given models has one.

        models -- {lb id: model or None (deleted)} overriding the stored
            models
        """
        all_models = {
            model['id']: model for _, model in self._list_lb_models()
        }
        all_models.update(models)
        needed = set()
        for model in all_models.values():
            if model:
                needed |= lb_render.health_check_subnets(model)
        existing = {
            lsp.external_ids[OVN_LB_HM_PORT]: lsp
            for lsp in self.ovn_north.list_lsp()
            if self._is_lb_health_check_port(lsp)
        }
        to_create = []
        for subnet_id in sorted(needed - set(existing)):
            subnet = self.ovn_north.get_dhcp(dhcp_id=subnet_id)
            network_id = subnet.external_ids[SubnetMapper.OVN_NETWORK_ID]
            network = self.ovn_north.get_ls(ls_id=network_id)
            address = self._allocate_ip_address(
                network, subnet, None, reserved=reserved
            )
            reserved.add(address)
            to_create.append((subnet_id, network_id, address))
        to_delete = [
            str(existing[subnet_id].name)
            for subnet_id in sorted(set(existing) - needed)
        ]
        return to_create, to_delete

    def _apply_health_check_ports(self, plan, tx):
        to_create, to_delete = plan
        for subnet_id, network_id, address in to_create:
            port_id = lbm.new_id()
            mac = ip_utils.random_unique_mac(
                self.ovn_north.list_lsp(), self.ovn_north.list_lrp()
            )
            self.ovn_north.add_floatingip(
                port_id,
                network_id,
                addresses=[f'{mac} {address}'],
                external_ids={
                    PortMapper.OVN_NIC_NAME: lbm.HM_PORT_NAME_PREFIX
                    + subnet_id,
                    PortMapper.OVN_DEVICE_OWNER: lbm.HM_PORT_DEVICE_OWNER,
                    PortMapper.OVN_DEVICE_ID: lbm.HM_PORT_NAME_PREFIX
                    + subnet_id,
                    OVN_LB_HM_PORT: subnet_id,
                },
                transaction=tx,
            )
        for port_name in to_delete:
            self.ovn_north.remove_lsp(port_name, transaction=tx)

    def _model_external_ids(self, model):
        return {OVN_LB_ID: model['id'], OVN_LB_MODEL: dump_model(model)}

    def _save(self, vip_lsp, model):
        """Store a changed model of an existing load balancer."""
        self._validate_model(model)
        with address_allocation_lock:
            plan = self._health_check_port_plan({model['id']: model}, set())
            with self.tx_manager.transaction() as tx:
                tx.add(
                    self.idl.db_set(
                        ovnconst.TABLE_LSP,
                        vip_lsp.uuid,
                        (
                            ovnconst.ROW_LSP_EXTERNAL_IDS,
                            self._model_external_ids(model),
                        ),
                    )
                )
                self._apply_health_check_ports(plan, tx)
                tx.add(LbSyncCommand(self.idl, model['id']))

    def _sync_load_balancers_of_ports(self, port_ids, tx):
        """Re-render the load balancers whose VIP port is in port_ids."""
        port_ids = {str(port_id) for port_id in port_ids if port_id}
        for lsp in self._list_lb_vip_lsps():
            if str(lsp.name) in port_ids:
                tx.add(LbSyncCommand(self.idl, lsp.external_ids[OVN_LB_ID]))

    def _resync_load_balancers(self):
        """Re-render all load balancers, after a topology change."""
        lsps = self._list_lb_vip_lsps()
        if not lsps:
            return
        with self.tx_manager.transaction() as tx:
            for lsp in lsps:
                tx.add(LbSyncCommand(self.idl, lsp.external_ids[OVN_LB_ID]))

    # Building the model from REST input

    def _resolve_member_subnet(self, model, address, subnet_id):
        if subnet_id:
            return subnet_id
        address = IPAddress(address)
        vip_subnet = self.ovn_north.get_dhcp(dhcp_id=model['vip_subnet_id'])
        if address in IPNetwork(vip_subnet.cidr):
            return str(vip_subnet.uuid)
        for subnet in self.ovn_north.list_dhcp():
            if address in IPNetwork(subnet.cidr):
                return str(subnet.uuid)
        raise RestDataError(
            f'No subnet contains member address {address}, set subnet_id'
        )

    def _model_add_listener(self, model, body, now):
        values = lbm.validate_body(
            'listener',
            lbm.LISTENER_FIELDS,
            body,
            create=True,
            nested=('default_pool',),
        )
        lbm.validate_tags(values)
        for other in model['listeners'].values():
            if (
                other['protocol_port'] == values['protocol_port']
                and other['protocol'] == values['protocol']
            ):
                raise ConflictError(
                    f'Load balancer {model["id"]} already has a '
                    f'{values["protocol"]} listener on port '
                    f'{values["protocol_port"]}'
                )
        listener = dict(
            values, id=lbm.new_id(), created_at=now, updated_at=None
        )
        if listener.get('default_pool_id'):
            self._check_default_pool(
                model, listener, listener['default_pool_id']
            )
        model['listeners'][listener['id']] = listener
        default_pool = body.get('default_pool')
        if default_pool is not None:
            if listener.get('default_pool_id'):
                raise RestDataError(
                    'default_pool and default_pool_id are exclusive'
                )
            self._model_add_pool(model, default_pool, now, listener)
        return listener

    @staticmethod
    def _check_default_pool(model, listener, pool_id):
        pool = model['pools'].get(pool_id)
        if pool is None:
            raise RestDataError(
                f'Pool {pool_id} does not belong to load balancer '
                f'{model["id"]}'
            )
        if pool['protocol'] != listener['protocol']:
            raise RestDataError(
                f'Pool protocol {pool["protocol"]} does not match listener '
                f'protocol {listener["protocol"]}'
            )

    def _model_add_pool(self, model, body, now, listener=None):
        values = lbm.validate_body(
            'pool',
            lbm.POOL_FIELDS,
            body,
            create=True,
            nested=('members', 'healthmonitor'),
        )
        lbm.validate_tags(values)
        pool = dict(
            values,
            id=lbm.new_id(),
            created_at=now,
            updated_at=None,
            healthmonitor_id=None,
            members={},
        )
        if listener is not None:
            if listener.get('default_pool_id'):
                raise ConflictError(
                    f'Listener {listener["id"]} already has default pool '
                    f'{listener["default_pool_id"]}'
                )
            if pool['protocol'] != listener['protocol']:
                raise RestDataError(
                    f'Pool protocol {pool["protocol"]} does not match '
                    f'listener protocol {listener["protocol"]}'
                )
        model['pools'][pool['id']] = pool
        if listener is not None:
            listener['default_pool_id'] = pool['id']
        members = body.get('members')
        if members is not None:
            if not isinstance(members, list):
                raise RestDataError('members must be a list')
            for member in members:
                self._model_add_member(model, pool, member, now)
        health_monitor = body.get('healthmonitor')
        if health_monitor is not None:
            self._model_add_health_monitor(model, pool, health_monitor, now)
        return pool

    def _model_add_member(self, model, pool, body, now):
        values = lbm.validate_body(
            'member', lbm.MEMBER_FIELDS, body, create=True
        )
        lbm.validate_tags(values)
        for other in pool['members'].values():
            if (
                IPAddress(other['address']) == IPAddress(values['address'])
                and other['protocol_port'] == values['protocol_port']
            ):
                raise ConflictError(
                    f'Pool {pool["id"]} already has member '
                    f'{values["address"]}:{values["protocol_port"]}'
                )
        values['address'] = str(IPAddress(values['address']))
        values['subnet_id'] = self._resolve_member_subnet(
            model, values['address'], values.get('subnet_id')
        )
        member = dict(values, id=lbm.new_id(), created_at=now, updated_at=None)
        pool['members'][member['id']] = member
        return member

    def _model_add_health_monitor(self, model, pool, body, now):
        values = lbm.validate_body(
            'healthmonitor', lbm.HEALTH_MONITOR_FIELDS, body, create=True
        )
        lbm.validate_tags(values)
        lbm.validate_health_monitor_timing(values)
        if pool.get('healthmonitor_id'):
            raise ConflictError(
                f'Pool {pool["id"]} already has health monitor '
                f'{pool["healthmonitor_id"]}'
            )
        expected = lbm.HM_TYPE_FOR_PROTOCOL.get(pool['protocol'])
        if expected is None:
            raise lbm.LoadBalancerConfigError(
                f'Health monitors are not supported for {pool["protocol"]} '
                f'pools by the {lbm.PROVIDER_NAME} provider'
            )
        if values['type'] != expected:
            raise RestDataError(
                f'A {pool["protocol"]} pool needs a {expected} health '
                'monitor'
            )
        health_monitor = dict(
            values,
            id=lbm.new_id(),
            pool_id=pool['id'],
            created_at=now,
            updated_at=None,
        )
        model['healthmonitors'][health_monitor['id']] = health_monitor
        pool['healthmonitor_id'] = health_monitor['id']
        return health_monitor

    @staticmethod
    def _model_remove_pool(model, pool_id):
        pool = model['pools'].pop(pool_id)
        model['healthmonitors'].pop(pool.get('healthmonitor_id'), None)
        for listener in model['listeners'].values():
            if listener.get('default_pool_id') == pool_id:
                listener['default_pool_id'] = None

    # Load balancers

    def _lb_to_rest(self, model):
        return lbm.load_balancer_to_rest(model, self._statuses(model))

    def list_load_balancers(self):
        return [self._lb_to_rest(model) for _, model in self._list_lb_models()]

    def get_load_balancer(self, lb_id):
        return self._lb_to_rest(self._get_lb_model(lb_id)[1])

    def _resolve_vip(self, values):
        port_id = values.get('vip_port_id')
        subnet_id = values.get('vip_subnet_id')
        network_id = values.get('vip_network_id')
        address = values.get('vip_address')
        port = None
        try:
            if port_id:
                port = self.ovn_north.get_lsp(lsp_id=port_id)
                if service_proxy.is_provider_localport(port):
                    raise ElementNotFoundError(
                        f'Port {port_id} does not exist'
                    )
                ls = self._get_port_network(port)
                subnet = self._get_dhcp(port, ls)
            elif subnet_id:
                subnet = self.ovn_north.get_dhcp(dhcp_id=subnet_id)
                ls = self.ovn_north.get_ls(
                    ls_id=subnet.external_ids[SubnetMapper.OVN_NETWORK_ID]
                )
            elif network_id:
                ls = self.ovn_north.get_ls(ls_id=network_id)
                subnet = self.ovn_north.get_dhcp(ls_id=network_id)
            else:
                raise RestDataError(
                    'One of vip_port_id, vip_subnet_id or vip_network_id '
                    'is required'
                )
        except (ElementNotFoundError, StopIteration) as e:
            raise BadRequestError(f'Invalid VIP: {e}')
        if subnet is None:
            raise BadRequestError(f'Network {ls.uuid} has no subnet')
        if network_id and network_id != str(ls.uuid):
            raise RestDataError(
                f'vip_network_id {network_id} does not match the VIP subnet'
            )
        if subnet_id and subnet_id != str(subnet.uuid):
            raise RestDataError(
                f'vip_subnet_id {subnet_id} does not match the VIP port'
            )
        if port is not None:
            self._validate_vip_port(port)
            port_address = ip_utils.get_port_ip(port)
            if not port_address:
                raise BadRequestError(f'Port {port_id} has no IP address')
            if address and IPAddress(address) != IPAddress(port_address):
                raise RestDataError(
                    f'vip_address {address} is not the address of port '
                    f'{port_id}'
                )
            address = port_address
        elif address and IPAddress(address) not in IPNetwork(subnet.cidr):
            raise RestDataError(
                f'vip_address {address} is not in subnet {subnet.uuid}'
            )
        return port, ls, subnet, address

    def _validate_vip_port(self, port):
        if (
            not self._is_port_ovirt_controlled(port)
            or self._is_floating_ip_port(port)
            or self._is_lb_vip_port(port)
            or self._is_lb_health_check_port(port)
            or port.type == ovnconst.LSP_TYPE_ROUTER
        ):
            raise BadRequestError(
                f'Port {port.name} can not be used as a load balancer VIP'
            )
        if len(ip_utils.get_port_ips(port)) > 1:
            raise BadRequestError(
                f'Port {port.name} has several fixed IPs, a load balancer '
                'VIP port must have one'
            )

    def add_load_balancer(self, body):
        values = lbm.validate_body(
            'loadbalancer',
            lbm.LOAD_BALANCER_FIELDS,
            body,
            create=True,
            nested=('listeners', 'pools'),
        )
        lbm.validate_tags(values)
        port, ls, subnet, address = self._resolve_vip(values)
        now = lbm.utc_timestamp()
        lb_id = lbm.new_id()
        model = {
            'id': lb_id,
            'name': values['name'],
            'description': values['description'],
            'admin_state_up': values['admin_state_up'],
            'tags': values['tags'],
            'created_at': now,
            'updated_at': None,
            'vip_network_id': str(ls.uuid),
            'vip_subnet_id': str(subnet.uuid),
            'vip_address': None,
            'vip_port_id': str(port.name) if port is not None else None,
            'vip_port_owned': port is None,
            'listeners': {},
            'pools': {},
            'healthmonitors': {},
        }
        for name in ('listeners', 'pools'):
            if body.get(name) is not None and not isinstance(body[name], list):
                raise RestDataError(f'{name} must be a list')
        for pool in body.get('pools') or []:
            self._model_add_pool(model, pool, now)
        for listener in body.get('listeners') or []:
            self._model_add_listener(model, listener, now)

        with address_allocation_lock:
            reserved = set()
            if port is None:
                address = self._allocate_ip_address(ls, subnet, address)
                reserved.add(address)
                model['vip_port_id'] = lbm.new_id()
            model['vip_address'] = str(IPAddress(address))
            self._validate_model(model)
            plan = self._health_check_port_plan({lb_id: model}, reserved)
            with self.tx_manager.transaction() as tx:
                if port is None:
                    self._add_vip_port(model, tx)
                else:
                    self._take_over_vip_port(port, model, tx)
                self._apply_health_check_ports(plan, tx)
                tx.add(LbSyncCommand(self.idl, lb_id))
        return self.get_load_balancer(lb_id)

    def _add_vip_port(self, model, tx):
        mac = ip_utils.random_unique_mac(
            self.ovn_north.list_lsp(), self.ovn_north.list_lrp()
        )
        external_ids = {
            PortMapper.OVN_NIC_NAME: lbm.VIP_PORT_NAME_PREFIX + model['id'],
            PortMapper.OVN_DEVICE_OWNER: lbm.VIP_PORT_DEVICE_OWNER,
            PortMapper.OVN_DEVICE_ID: lbm.VIP_PORT_DEVICE_ID_PREFIX
            + model['id'],
        }
        external_ids.update(self._model_external_ids(model))
        self.ovn_north.add_floatingip(
            model['vip_port_id'],
            model['vip_network_id'],
            addresses=[
                f'{mac} {model["vip_address"]}',
                ovnconst.LSP_ADDRESS_TYPE_UNKNOWN,
            ],
            external_ids=external_ids,
            transaction=tx,
        )

    def _set_vip_port_unknown_address(self, port, present, tx):
        """Add or remove the 'unknown' address of a VIP port."""
        command = self.idl.db_add if present else self.idl.db_remove
        tx.add(
            command(
                ovnconst.TABLE_LSP,
                port.uuid,
                ovnconst.ROW_LSP_ADDRESSES,
                ovnconst.LSP_ADDRESS_TYPE_UNKNOWN,
            )
        )

    def sync_load_balancer_vip_ports(self):
        """
        Give the VIP ports created before 'unknown' was set it; run once
        at startup. Returns the names of the changed ports.
        """
        missing = [
            lsp
            for lsp in self._list_lb_vip_lsps()
            if ovnconst.LSP_ADDRESS_TYPE_UNKNOWN not in lsp.addresses
        ]
        if not missing:
            return []
        with self.tx_manager.transaction() as tx:
            for lsp in missing:
                self._set_vip_port_unknown_address(lsp, True, tx)
        return sorted(str(lsp.name) for lsp in missing)

    def _vip_port_floatingips(self, port_name):
        return [
            fip
            for fip in self._list_floatingip_lsps()
            if fip.external_ids.get(FloatingipMapper.OVN_FLOATINGIP_PORT_ID)
            == str(port_name)
        ]

    def _take_over_vip_port(self, port, model, tx):
        """
        Use an existing port as VIP. Its floating IPs stop being NAT
        entries and become VIPs of the load balancer instead.
        """
        for fip in self._vip_port_floatingips(port.name):
            self._remove_floatingip_nat(fip, tx)
        self._set_vip_port_unknown_address(port, True, tx)
        tx.add(
            self.idl.db_set(
                ovnconst.TABLE_LSP,
                port.uuid,
                (
                    ovnconst.ROW_LSP_EXTERNAL_IDS,
                    self._model_external_ids(model),
                ),
            )
        )

    def _release_vip_port(self, port, tx):
        """Give a VIP port that the user created back to the user."""
        for key in (OVN_LB_ID, OVN_LB_MODEL):
            tx.add(
                self.idl.db_remove(
                    ovnconst.TABLE_LSP,
                    port.uuid,
                    ovnconst.ROW_LSP_EXTERNAL_IDS,
                    key,
                    if_exists=True,
                )
            )
        self._set_vip_port_unknown_address(port, False, tx)
        port_ip = ip_utils.get_port_ip(port)
        for fip in self._vip_port_floatingips(port.name):
            router_id = fip.external_ids.get(
                FloatingipMapper.OVN_FLOATINGIP_ROUTER_ID
            )
            if router_id and port_ip:
                self.ovn_north.add_nat(
                    lr_id=router_id,
                    nat_type=ovnconst.NAT_BOTH,
                    external_ip=ip_utils.get_port_ip(fip),
                    logical_ip=port_ip,
                    transaction=tx,
                )

    def update_load_balancer(self, lb_id, body):
        lsp, model = self._get_lb_model(lb_id)
        values = lbm.validate_body(
            'loadbalancer', lbm.LOAD_BALANCER_FIELDS, body, create=False
        )
        lbm.validate_tags(values)
        model.update(values)
        model['updated_at'] = lbm.utc_timestamp()
        self._save(lsp, model)
        return self.get_load_balancer(lb_id)

    def delete_load_balancer(self, lb_id, cascade=False):
        lsp, model = self._get_lb_model(lb_id)
        if not cascade and (model['listeners'] or model['pools']):
            raise BadRequestError(
                f'Load balancer {lb_id} still has listeners or pools, '
                'delete them first or use cascade=true'
            )
        owned = model.get('vip_port_owned', True)
        named_network_id = (
            model['vip_network_id']
            if owned and dns.LSP_NAME in lsp.external_ids
            else None
        )
        with address_allocation_lock:
            plan = self._health_check_port_plan({lb_id: None}, set())
            with self.tx_manager.transaction() as tx:
                if owned:
                    self._disassociate_port_floatingips(str(lsp.name), tx)
                    self.ovn_north.remove_lsp(str(lsp.name), transaction=tx)
                else:
                    self._release_vip_port(lsp, tx)
                self._apply_health_check_ports(plan, tx)
                tx.add(LbSyncCommand(self.idl, lb_id))
        if named_network_id:
            self.sync_dns(named_network_id)

    def get_load_balancer_status(self, lb_id):
        model = self._get_lb_model(lb_id)[1]
        return lbm.status_tree(model, self._statuses(model))

    def get_load_balancer_stats(self, lb_id):
        self._get_lb_model(lb_id)
        return lbm.empty_stats()

    def failover_load_balancer(self, lb_id):
        # OVN load balancers are distributed, there is nothing to fail over
        self._get_lb_model(lb_id)

    # Listeners

    def _listener_to_rest(self, model, listener, statuses=None):
        return lbm.listener_to_rest(
            model, listener, statuses or self._statuses(model)
        )

    def list_listeners(self):
        result = []
        for _, model in self._list_lb_models():
            statuses = self._statuses(model)
            result.extend(
                lbm.listener_to_rest(model, listener, statuses)
                for _, listener in sorted(model['listeners'].items())
            )
        return result

    def get_listener(self, listener_id):
        _, model, listener = self._find_listener(listener_id)
        return self._listener_to_rest(model, listener)

    def add_listener(self, body):
        if not isinstance(body, dict) or not body.get('loadbalancer_id'):
            raise RestDataError('listener loadbalancer_id is mandatory')
        try:
            lsp, model = self._get_lb_model(body['loadbalancer_id'])
        except ElementNotFoundError as e:
            raise BadRequestError(str(e))
        listener = self._model_add_listener(model, body, lbm.utc_timestamp())
        self._save(lsp, model)
        return self.get_listener(listener['id'])

    def update_listener(self, listener_id, body):
        lsp, model, listener = self._find_listener(listener_id)
        values = lbm.validate_body(
            'listener', lbm.LISTENER_FIELDS, body, create=False
        )
        lbm.validate_tags(values)
        if values.get('default_pool_id'):
            self._check_default_pool(
                model, listener, values['default_pool_id']
            )
        listener.update(values)
        listener['updated_at'] = lbm.utc_timestamp()
        self._save(lsp, model)
        return self.get_listener(listener_id)

    def delete_listener(self, listener_id):
        lsp, model, _ = self._find_listener(listener_id)
        del model['listeners'][listener_id]
        self._save(lsp, model)

    def get_listener_stats(self, listener_id):
        self._find_listener(listener_id)
        return lbm.empty_stats()

    # Pools

    def list_pools(self):
        result = []
        for _, model in self._list_lb_models():
            statuses = self._statuses(model)
            result.extend(
                lbm.pool_to_rest(model, pool, statuses)
                for _, pool in sorted(model['pools'].items())
            )
        return result

    def get_pool(self, pool_id):
        _, model, pool = self._find_pool(pool_id)
        return lbm.pool_to_rest(model, pool, self._statuses(model))

    def add_pool(self, body):
        if not isinstance(body, dict):
            raise RestDataError('pool must be an object')
        listener_id = body.get('listener_id')
        lb_id = body.get('loadbalancer_id')
        listener = None
        try:
            if listener_id:
                lsp, model, listener = self._find_listener(listener_id)
                if lb_id and lb_id != model['id']:
                    raise RestDataError(
                        f'Listener {listener_id} does not belong to load '
                        f'balancer {lb_id}'
                    )
            elif lb_id:
                lsp, model = self._get_lb_model(lb_id)
            else:
                raise RestDataError(
                    'pool listener_id or loadbalancer_id is mandatory'
                )
        except ElementNotFoundError as e:
            raise BadRequestError(str(e))
        pool = self._model_add_pool(model, body, lbm.utc_timestamp(), listener)
        self._save(lsp, model)
        return self.get_pool(pool['id'])

    def update_pool(self, pool_id, body):
        lsp, model, pool = self._find_pool(pool_id)
        values = lbm.validate_body('pool', lbm.POOL_FIELDS, body, create=False)
        lbm.validate_tags(values)
        pool.update(values)
        pool['updated_at'] = lbm.utc_timestamp()
        self._save(lsp, model)
        return self.get_pool(pool_id)

    def delete_pool(self, pool_id):
        lsp, model, _ = self._find_pool(pool_id)
        self._model_remove_pool(model, pool_id)
        self._save(lsp, model)

    # Members

    def list_members(self, pool_id):
        _, model, pool = self._find_pool(pool_id)
        statuses = self._statuses(model)
        return [
            lbm.member_to_rest(member, statuses)
            for _, member in sorted(pool['members'].items())
        ]

    def get_member(self, pool_id, member_id):
        _, model, _, member = self._find_member(pool_id, member_id)
        return lbm.member_to_rest(member, self._statuses(model))

    def add_member(self, pool_id, body):
        lsp, model, pool = self._find_pool(pool_id)
        member = self._model_add_member(model, pool, body, lbm.utc_timestamp())
        self._save(lsp, model)
        return self.get_member(pool_id, member['id'])

    def update_member(self, pool_id, member_id, body):
        lsp, model, _, member = self._find_member(pool_id, member_id)
        values = lbm.validate_body(
            'member', lbm.MEMBER_FIELDS, body, create=False
        )
        lbm.validate_tags(values)
        member.update(values)
        member['updated_at'] = lbm.utc_timestamp()
        self._save(lsp, model)
        return self.get_member(pool_id, member_id)

    def delete_member(self, pool_id, member_id):
        lsp, model, pool, _ = self._find_member(pool_id, member_id)
        del pool['members'][member_id]
        self._save(lsp, model)

    def replace_members(self, pool_id, members):
        """Batch update: the pool gets exactly the given members."""
        lsp, model, pool = self._find_pool(pool_id)
        if not isinstance(members, list):
            raise RestDataError('members must be a list')
        now = lbm.utc_timestamp()
        existing = {
            (IPAddress(member['address']), member['protocol_port']): member
            for member in pool['members'].values()
        }
        new_members = {}
        for body in members:
            values = lbm.validate_body(
                'member', lbm.MEMBER_FIELDS, body, create=True
            )
            key = (IPAddress(values['address']), values['protocol_port'])
            if key in new_members:
                raise ConflictError(
                    f'Duplicate member {values["address"]}:'
                    f'{values["protocol_port"]}'
                )
            member = existing.get(key)
            if member is None:
                member = self._model_add_member(model, pool, body, now)
            else:
                updates = lbm.validate_body(
                    'member',
                    lbm.MEMBER_FIELDS,
                    {
                        name: value
                        for name, value in body.items()
                        if lbm.MEMBER_FIELDS[name].updatable
                    },
                    create=False,
                )
                if updates:
                    member.update(updates)
                    member['updated_at'] = now
            new_members[key] = member
        pool['members'] = {
            member['id']: member for member in new_members.values()
        }
        self._save(lsp, model)

    # Health monitors

    def list_health_monitors(self):
        result = []
        for _, model in self._list_lb_models():
            statuses = self._statuses(model)
            result.extend(
                lbm.health_monitor_to_rest(health_monitor, statuses)
                for _, health_monitor in sorted(
                    model['healthmonitors'].items()
                )
            )
        return result

    def get_health_monitor(self, health_monitor_id):
        _, model, health_monitor = self._find_health_monitor(health_monitor_id)
        return lbm.health_monitor_to_rest(
            health_monitor, self._statuses(model)
        )

    def add_health_monitor(self, body):
        if not isinstance(body, dict) or not body.get('pool_id'):
            raise RestDataError('healthmonitor pool_id is mandatory')
        try:
            lsp, model, pool = self._find_pool(body['pool_id'])
        except ElementNotFoundError as e:
            raise BadRequestError(str(e))
        health_monitor = self._model_add_health_monitor(
            model, pool, body, lbm.utc_timestamp()
        )
        self._save(lsp, model)
        return self.get_health_monitor(health_monitor['id'])

    def update_health_monitor(self, health_monitor_id, body):
        lsp, model, health_monitor = self._find_health_monitor(
            health_monitor_id
        )
        values = lbm.validate_body(
            'healthmonitor', lbm.HEALTH_MONITOR_FIELDS, body, create=False
        )
        lbm.validate_tags(values)
        updated = dict(health_monitor, **values)
        lbm.validate_health_monitor_timing(updated)
        health_monitor.update(values)
        health_monitor['updated_at'] = lbm.utc_timestamp()
        self._save(lsp, model)
        return self.get_health_monitor(health_monitor_id)

    def delete_health_monitor(self, health_monitor_id):
        lsp, model, health_monitor = self._find_health_monitor(
            health_monitor_id
        )
        del model['healthmonitors'][health_monitor_id]
        pool = model['pools'].get(health_monitor['pool_id'])
        if pool is not None:
            pool['healthmonitor_id'] = None
        self._save(lsp, model)

    # Checks for the other resources

    def _models_using_subnet(self, subnet_id):
        result = []
        for _, model in self._list_lb_models():
            subnets = {model['vip_subnet_id']}
            for pool in model['pools'].values():
                subnets.update(
                    member['subnet_id'] for member in pool['members'].values()
                )
            if subnet_id in subnets:
                result.append((model, subnets))
        return result

    def _validate_port_not_used_by_load_balancers(self, lsp):
        if self._is_lb_vip_port(lsp):
            raise ConflictError(
                f'Port {lsp.name} is the VIP port of load balancer '
                f'{lsp.external_ids[OVN_LB_ID]}, delete the load balancer '
                'instead'
            )
        if self._is_lb_health_check_port(lsp):
            raise ConflictError(
                f'Port {lsp.name} is used for load balancer health checks'
            )

    def _validate_subnet_not_used_by_load_balancers(self, subnet_id):
        models = self._models_using_subnet(str(subnet_id))
        if models:
            raise ConflictError(
                f'Subnet {subnet_id} is used by load balancers '
                f'{", ".join(sorted(model["id"] for model, _ in models))}'
            )

    def _validate_network_not_used_by_load_balancers(self, network_id):
        for subnet in self.ovn_north.list_dhcp():
            if subnet.external_ids.get(SubnetMapper.OVN_NETWORK_ID) == str(
                network_id
            ):
                self._validate_subnet_not_used_by_load_balancers(subnet.uuid)

    def _validate_interface_not_used_by_load_balancers(self, router_id, lsp):
        """
        A router interface may not be removed while a load balancer has
        members on another subnet than its VIP, reached through it.
        """
        subnet = self.ovn_north.get_dhcp(lsp_id=lsp.uuid)
        if subnet is None:
            return
        if subnet.external_ids.get(SubnetMapper.OVN_GATEWAY_ROUTER_ID) != str(
            router_id
        ):
            return
        users = [
            model['id']
            for model, subnets in self._models_using_subnet(str(subnet.uuid))
            if len(subnets) > 1
        ]
        if users:
            raise ConflictError(
                f'Router interface {lsp.name} is required by load balancers '
                f'{", ".join(sorted(users))}'
            )
