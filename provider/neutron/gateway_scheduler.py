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
Choice of the gateway chassis of router gateway ports
(docs/specs/gateway_scheduler.md).

Pure functions on rows, without access to the databases:

- which Southbound chassis may host the gateway of an external network
  (`ovn-cms-options` with `enable-chassis-as-gw`, `ovn-bridge-mappings`
  with the network's physical network, the configured allow list);
- the load of each chassis per rank, rank 0 being the active gateway;
- the schedulers `leastloaded` and `chance`;
- whether the provider owns the binding of a port, and the new binding
  of a port it owns, in which of the two binding models.

A binding is handled as the list of chassis names in descending priority;
it is written with the priorities `len(binding) - rank`. It is stored
either as Gateway_Chassis rows of the port or as the HA_Chassis_Group
`ovirt-gw-<router id>` the port references; both are read alike.
"""

from __future__ import absolute_import

import random
from collections import Counter
from collections import defaultdict

from ovirt_provider_config import GATEWAY_BINDING_GATEWAY_CHASSIS
from ovirt_provider_config import GATEWAY_BINDING_HA_CHASSIS_GROUP
from ovirt_provider_config import GATEWAY_SCHEDULER_CHANCE
from ovirt_provider_config import GATEWAY_SCHEDULER_LEASTLOADED
from ovirt_provider_config import GATEWAY_SCHEDULER_STATIC

CMS_OPTIONS = 'ovn-cms-options'
CMS_OPTION_GATEWAY = 'enable-chassis-as-gw'
BRIDGE_MAPPINGS = 'ovn-bridge-mappings'
SCHEDULER_MARKER = 'ovirt_gateway_scheduler'
ROUTER_ID = 'ovirt_router_id'
HA_CHASSIS_GROUP_PREFIX = 'ovirt-gw-'

OWNER_NONE = 'none'
OWNER_UNBOUND = 'unbound'
OWNER_STATIC = 'static'
OWNER_SCHEDULER = 'scheduler'

RANDOM = random.Random()


def _chassis_setting(chassis, key):
    """
    A setting ovn-controller publishes for the chassis: in other_config, or
    in external_ids for OVN versions before other_config existed.
    """
    for column in ('other_config', 'external_ids'):
        value = (getattr(chassis, column, None) or {}).get(key)
        if value is not None:
            return value
    return ''


def _items(value):
    return [item.strip() for item in value.split(',') if item.strip()]


def is_gateway_chassis(chassis):
    """Whether the chassis declares itself eligible to host gateways."""
    return CMS_OPTION_GATEWAY in _items(_chassis_setting(chassis, CMS_OPTIONS))


def physical_networks(chassis):
    """The physical networks of the chassis' bridge mappings."""
    return {
        item.split(':', 1)[0].strip()
        for item in _items(_chassis_setting(chassis, BRIDGE_MAPPINGS))
        if ':' in item
    }


def eligible_chassis(chassis_rows, physical_network, allowed=()):
    """
    The names, sorted, of the chassis that may host the gateway of an
    external network with the given physical network (None for a network
    without one). A non empty allowed limits them to these names.
    """
    return sorted(
        chassis.name
        for chassis in chassis_rows
        if is_gateway_chassis(chassis)
        and (
            not physical_network
            or physical_network in physical_networks(chassis)
        )
        and (not allowed or chassis.name in allowed)
    )


def ordered_chassis(gateway_chassis_rows):
    """
    The chassis names of Gateway_Chassis or HA_Chassis rows, highest
    priority first.
    """
    return [
        row.chassis_name
        for row in sorted(
            gateway_chassis_rows,
            key=lambda row: (-row.priority, row.chassis_name),
        )
    ]


def ha_chassis_group_name(router_id):
    """The name of the HA_Chassis_Group of a router."""
    return f'{HA_CHASSIS_GROUP_PREFIX}{router_id}'


def port_group(lrp):
    """The HA_Chassis_Group the router port references, or None."""
    group = getattr(lrp, 'ha_chassis_group', None)
    return group[0] if group else None


def port_model(lrp):
    """How the binding of the port is stored; None if it is not bound."""
    if port_group(lrp) is not None:
        return GATEWAY_BINDING_HA_CHASSIS_GROUP
    if getattr(lrp, 'gateway_chassis', None):
        return GATEWAY_BINDING_GATEWAY_CHASSIS
    return None


def port_binding(lrp):
    """The chassis of the port's binding, highest priority first."""
    group = port_group(lrp)
    if group is not None:
        return ordered_chassis(group.ha_chassis)
    return ordered_chassis(getattr(lrp, 'gateway_chassis', None) or [])


def binding_marker(lrp):
    """
    The scheduler recorded on the port's binding, kept when the binding is
    moved to the other model; static when there is none.
    """
    group = port_group(lrp)
    if group is not None:
        markers = [group.external_ids.get(SCHEDULER_MARKER)]
    else:
        markers = [
            row.external_ids.get(SCHEDULER_MARKER)
            for row in getattr(lrp, 'gateway_chassis', None) or []
        ]
    if all(markers) and GATEWAY_SCHEDULER_STATIC not in markers:
        return markers[0]
    return GATEWAY_SCHEDULER_STATIC


def compute_loads(bindings):
    """
    For each rank, how many bindings have each chassis at that rank. The
    result is a mapping rank -> Counter, ready for update_loads().
    """
    loads = defaultdict(Counter)
    for binding in bindings:
        update_loads(loads, binding, 1)
    return loads


def update_loads(loads, binding, delta):
    """Add (delta 1) or remove (delta -1) a binding from the loads."""
    for rank, name in enumerate(binding):
        loads[rank][name] += delta


def static_binding(static_chassis):
    """The (chassis, priority) pairs that static mode writes for a list."""
    return {
        (name, len(static_chassis) - index)
        for index, name in enumerate(static_chassis)
    }


def binding_owner(lrp, static_chassis, router_id=None):
    """
    Who owns the binding of the gateway port of the router router_id:

    - OWNER_UNBOUND: no binding, the provider may bind it;
    - OWNER_SCHEDULER: every Gateway_Chassis row has the marker of a
      scheduler, or the port's HA_Chassis_Group is the router's (its
      ovirt_router_id is router_id) and has one;
    - OWNER_STATIC: the rows are exactly what static mode writes for the
      configured list, e.g. bindings of an installation before a scheduler
      was enabled, or the binding is the router's and was written by static
      mode (marker `static`), e.g. after a move to the other model;
    - OWNER_NONE: anything else, e.g. bindings by an administrator or a
      group of another router, which are never changed.
    """
    group = port_group(lrp)
    if group is not None:
        if not router_id or group.external_ids.get(ROUTER_ID) != router_id:
            return OWNER_NONE
        if binding_marker(lrp) == GATEWAY_SCHEDULER_STATIC:
            return OWNER_STATIC
        return OWNER_SCHEDULER
    rows = list(getattr(lrp, 'gateway_chassis', None) or [])
    if not rows:
        return OWNER_UNBOUND
    if all(row.external_ids.get(SCHEDULER_MARKER) for row in rows):
        if binding_marker(lrp) == GATEWAY_SCHEDULER_STATIC:
            return OWNER_STATIC
        return OWNER_SCHEDULER
    if static_chassis and {
        (row.chassis_name, row.priority) for row in rows
    } == static_binding(static_chassis):
        return OWNER_STATIC
    return OWNER_NONE


def _fill_leastloaded(binding, candidates, count, loads):
    binding = list(binding)
    candidates = list(candidates)
    while len(binding) < count and candidates:
        rank = len(binding)
        chosen = min(candidates, key=lambda name: (loads[rank][name], name))
        candidates.remove(chosen)
        binding.append(chosen)
    return binding


def _fill_chance(binding, candidates, count, rng):
    wanted = min(count - len(binding), len(candidates))
    return list(binding) + rng.sample(sorted(candidates), wanted)


def schedule(scheduler, kept, eligible, count, loads, rng=None):
    """
    The binding made of the chassis kept, in their order, and eligible
    chassis added at the following ranks by the scheduler, up to count
    chassis in all.
    """
    kept = list(kept)[:count]
    candidates = [name for name in eligible if name not in kept]
    if scheduler == GATEWAY_SCHEDULER_LEASTLOADED:
        return _fill_leastloaded(kept, candidates, count, loads)
    if scheduler == GATEWAY_SCHEDULER_CHANCE:
        return _fill_chance(kept, candidates, count, rng or RANDOM)
    raise ValueError(f'Unknown gateway scheduler {scheduler}')


def plan_binding(scheduler, owner, current, eligible, count, loads, rng=None):
    """
    The new binding of a gateway port the provider owns, or None to leave
    the port as it is.

    - Without eligible chassis nothing changes: a binding is never emptied,
      so a missing or broken Chassis table can not unbind the routers.
    - A static binding is scheduled anew, as it was not chosen by the
      scheduler; it is rewritten even if the result is the same, so that
      it gets the marker.
    - Otherwise the chassis still eligible are kept in their order, so the
      active gateway moves only when it is no longer eligible, and the
      binding is filled up to count.

    current is not counted in loads.
    """
    if not eligible or owner == OWNER_NONE:
        return None
    if owner == OWNER_STATIC:
        return schedule(scheduler, [], eligible, count, loads, rng)
    kept = [name for name in current if name in eligible]
    binding = schedule(scheduler, kept, eligible, count, loads, rng)
    return None if binding == list(current) else binding


def plan_port(
    scheduler,
    model,
    owner,
    current_model,
    current,
    eligible,
    count,
    loads,
    rng=None,
):
    """
    What reconciliation writes for a gateway port: (binding, scheduled),
    or None to leave the port as it is.

    - With a scheduler and eligible not None (the southbound db is
      available), the binding of plan_binding(), scheduled is True.
    - Otherwise an owned binding stored in the other model than model is
      moved to it with the same chassis in the same order, so the active
      gateway stays; scheduled is False.

    Unbound ports are bound by scheduling only, and bindings the provider
    does not own are never changed.
    """
    if owner == OWNER_NONE:
        return None
    if scheduler != GATEWAY_SCHEDULER_STATIC and eligible is not None:
        binding = plan_binding(
            scheduler, owner, current, eligible, count, loads, rng
        )
        if binding is not None:
            return binding, True
    if owner == OWNER_UNBOUND or current_model == model:
        return None
    return list(current), False
