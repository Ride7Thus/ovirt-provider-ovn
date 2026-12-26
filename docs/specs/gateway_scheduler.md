# Gateway chassis scheduling, HA chassis groups and distributed floating IPs

Status: implemented, all three parts of "Delivery".

## Motivation

A router's external gateway port (LRP) must be bound to one or more OVN
gateway chassis for SNAT and floating IPs to work: OVN turns it into a
distributed gateway port and runs the NAT on the chassis with the highest
priority, failing over to the next one by BFD.

Today the provider binds it to a static list, `[NETWORK] ovn-gateway-chassis`
(`provider/neutron/api/router_gateways.py`, `_bind_new_gateway_port()` and
`_ensure_gateway_chassis()`), with one `Gateway_Chassis` row per chassis:

- every router gets the same list in the same order, so the first chassis is
  the active gateway of all routers and carries all their north-south
  traffic, including every floating IP;
- the list is written once per port: a chassis that is removed, replaced or
  renamed stays in the bindings until an administrator fixes them with
  `ovn-nbctl`, and a changed list does not reach existing ports;
- the provider does not check that the chassis exist, nor that they are
  connected to the physical network of the router's external network;
- adding a gateway node means editing the provider configuration and
  rebinding every router by hand.

Neutron ML2/OVN solves this with:

- a gateway scheduler (`[ovn] ovn_l3_scheduler`, `leastloaded` or `chance`):
  the chassis declare themselves eligible in the Southbound DB, Neutron picks
  chassis per router and reschedules when the set of chassis changes;
- in newer releases, one `HA_Chassis_Group` per router instead of
  `Gateway_Chassis` rows on the port;
- distributed floating IPs (`[ovn] enable_distributed_floating_ip`): the NAT
  of a floating IP runs on the chassis of the VM instead of the gateway.

This spec brings all three to the provider. Each is opt-in and independent
of the others.

## Goals

1. A gateway port can be bound to chassis chosen from the Southbound DB:
   chassis that declare themselves gateways and reach the external network,
   by a least loaded or a random choice.
2. With the least loaded choice, the active gateway of the routers is spread
   over the eligible chassis.
3. Scheduled bindings follow changes of the chassis set without manual work.
4. The binding can be stored as a `HA_Chassis_Group` per router instead of
   `Gateway_Chassis` rows.
5. Floating IPs of VMs on external networks with a physical network can be
   distributed.
6. Without the new options nothing changes: the same NB writes, the same
   errors, no background writes after an update.

## Configuration

`[NETWORK]` section, documented in `README.adoc` and the sample
`provider/ovirt-provider-ovn.conf`:

| Option | Values | Default | Meaning |
|---|---|---|---|
| `ovn-gateway-scheduler` | `static`, `leastloaded`, `chance` | `static` | How the chassis of a gateway port are chosen. `static`: the list `ovn-gateway-chassis`, as today. |
| `ovn-gateway-chassis` | chassis names | empty | `static`: the list, highest priority first, as today. Other schedulers: if set, only these chassis are candidates (an allow list); their order is ignored. |
| `ovn-gateway-chassis-max` | integer >= 1 | `5` | `leastloaded`, `chance`: the maximum number of chassis per gateway port (Neutron's `MAX_GW_CHASSIS`). |
| `ovn-gateway-binding` | `gateway_chassis`, `ha_chassis_group` | `gateway_chassis` | How a binding is stored in the NB, see "Binding models". |
| `ovn-gateway-reschedule-interval` | seconds, `0` disables | `60` | The period of the reconciliation, see "Reconciliation". |
| `ovn-distributed-floating-ip` | `false`, `true` | `false` | See "Distributed floating IPs". |

An invalid value stops the provider at startup with a message naming the
option.

`leastloaded` and `chance` need `[OVN REMOTE] ovn-sb-remote`. Without it the
provider logs an error at startup and behaves as if no chassis were eligible
(floating IP association answers 400, SNAT logs a warning, as today without
`ovn-gateway-chassis`). It does not fall back to `static` silently.
`ovn-gateway-binding` and `ovn-distributed-floating-ip` do not need the
Southbound DB.

## Eligible chassis

Used by `leastloaded` and `chance`. Read from the Southbound `Chassis`
table. The SB IDL of `ovn_connection.connect_sb()` registers only
`Service_Monitor` now; it also needs `Chassis` (`name`, `hostname`,
`other_config`, `external_ids`).

A chassis is eligible for a gateway port when all of these hold:

1. `ovn-cms-options` contains `enable-chassis-as-gw`. ovn-controller copies
   the local `Open_vSwitch:external_ids:ovn-cms-options` to
   `Chassis.other_config`; older OVN versions put it in
   `Chassis.external_ids`. Read `other_config` first, then `external_ids`, as
   Neutron does. The value is a comma separated list; compare whole items.
   Other items (e.g. `availability-zones=...`) must not break the parsing.
2. If the external network has a physical network (a `localnet` LSP,
   `options:network_name`), the chassis' `ovn-bridge-mappings` (same
   columns, comma separated `physnet:bridge` items) contains it. A network
   without a physical network accepts every chassis that passes 1.
3. If `ovn-gateway-chassis` is set, the chassis name is in it.

There is no fallback to other chassis when none is eligible. The
administrator enables a node with:

```
ovs-vsctl set open . external_ids:ovn-cms-options=enable-chassis-as-gw
```

## Schedulers

The schedulers are pure functions in `provider/neutron/gateway_scheduler.py`:
input the eligible chassis, the current bindings of all router ports in the
NB and the number wanted, `n = min(ovn-gateway-chassis-max, eligible)`;
output the chassis in priority order. Priorities are written as `n - rank`,
as `set_lrp_gateway_chassis()` does now.

### `leastloaded`

- The load of a chassis at rank `r` is the number of gateway ports where it
  is the `r`-th chassis by descending priority (rank 0 is the active one).
  Bindings of both models count, including the ones the provider does not
  own (see "Ownership").
- For `r = 0 .. n - 1`, take the not yet chosen eligible chassis with the
  lowest load at rank `r`; ties are broken by the chassis name, so the result
  is deterministic.
- Within one reconciliation run the loads are updated after each port, so a
  batch of ports is spread too.

### `chance`

- `n` chassis drawn at random from the eligible ones, in random order.
- A replacement during reconciliation is drawn at random from the eligible
  chassis not in the binding.
- The random generator is a module-level `random.Random` instance, so tests
  can seed or replace it.

### `static`

The list `ovn-gateway-chassis` in its order, without checking the Southbound
DB, as today.

## Binding models

### `gateway_chassis`

As today: one `Gateway_Chassis` row per chassis in
`Logical_Router_Port.gateway_chassis`. `static` writes them with ovsdbapp's
`lrp_set_gateway_chassis()` and no marker, so the default writes stay as
they are. Rows written by `leastloaded` and `chance` also get
`external_ids:ovirt_gateway_scheduler=<scheduler>`, which ovsdbapp can not
set; they are written by a command of our own
(`provider/ovndb/gateway_chassis_command.py`) that sets the port's binding
to exactly the chosen chassis: it removes the others, updates priorities
and adds the missing rows. New rows are named `<port>_<chassis>` as ovsdbapp
names them (ovn-nbctl uses `<port>-<chassis>`), and existing rows are
matched by chassis, not by name. The command verifies the port's
`gateway_chassis` column, so a concurrent change by another client makes
the transaction try again.

### `ha_chassis_group`

One `HA_Chassis_Group` per router, referenced by its gateway port's
`Logical_Router_Port.ha_chassis_group`, with one `HA_Chassis` per chassis:

| Column | Value |
|---|---|
| `HA_Chassis_Group.name` | `ovirt-gw-<router id>`; set at creation, never changed (the name is indexed, see `ovn_connection.UNINDEXED_COLUMNS` for why changed indexed columns are a problem) |
| `HA_Chassis_Group.external_ids:ovirt_router_id` | the router id |
| `HA_Chassis_Group.external_ids:ovirt_gateway_scheduler` | the scheduler that chose the chassis |
| `HA_Chassis.chassis_name`, `priority` | as for `Gateway_Chassis` |

- The port's `gateway_chassis` stays empty. ovn-northd uses only the group
  when both are set and logs a warning, so a conversion clears one in the
  same transaction that sets the other.
- Created, filled and referenced from the port by one command of our own,
  `SetHaChassisGroupCommand` (`provider/ovndb/ha_chassis_group_command.py`),
  in the request transaction that creates the gateway. It looks the group
  up by name among the rows the transaction sees and creates it if there is
  none, so it works for a port inserted by the same transaction, and the
  uuid of a new group is not needed before the commit. Like the
  `Gateway_Chassis` command, it sets exactly the given chassis: it removes
  the others, updates priorities and adds the missing ones; it verifies the
  group's `ha_chassis` and the port's `gateway_chassis`. A chain of
  ovsdbapp commands (`ha_chassis_group_add`, `..._add_chassis`, `db_set`)
  could not remove the chassis that are no longer chosen in the same
  command.
- When the gateway moves to another network (`update_router()`), the
  existing group is reused and its chassis are replaced in the same
  transaction, as the physical network and so the eligible chassis may
  differ.
- `HA_Chassis_Group` is a root table: OVSDB does not delete it when it is no
  longer referenced. The group is deleted, with ovsdbapp's
  `ha_chassis_group_del`, in the transaction that removes the gateway
  (`_remove_lr_gw_port()`) or the router (`delete_router()`).
- For that, router ports are deleted by `DelLrpCommand` instead of
  ovsdbapp's `lrp_del`. `Logical_Router_Port` is not a root table:
  python-ovs sends nothing for a deleted row of it, and ovsdb-server deletes
  it by garbage collection only after checking the references, so the port
  would still reference the group and the transaction fail ("referential
  integrity violation"; seen live, not by unit tests). `DelLrpCommand`
  removes the port from its router and clears its `ha_chassis_group`
  without deleting the row in the IDL. For a port without a group it sends
  the same update as `lrp_del`.

## Ownership

The provider changes a binding after it was written only if it owns it:

| Binding | Owned when |
|---|---|
| `Gateway_Chassis` rows | all rows carry `ovirt_gateway_scheduler`, or they are exactly what `static` would write for the current `ovn-gateway-chassis` (same chassis, priorities `n..1`) |
| `HA_Chassis_Group` | `external_ids:ovirt_router_id` is the id of the router of the port |
| no binding | a gateway port of a provider router |

Bindings made by an administrator, by an older provider with another list,
or by other tools are left alone, as are ports of routers that are not the
provider's. `lrp_has_gateway_chassis()` keeps answering "bound" for every
binding of either model, owned or not, so the request paths never overwrite
one.

The second rule makes the bindings of existing installations owned, so that
they can be moved to a scheduler or to `ha_chassis_group` without manual
work, as long as `ovn-gateway-chassis` still holds the list they were
written with. `README.adoc` says so; a binding that is not owned is moved by
removing it (`ovn-nbctl lrp-del-gateway-chassis`), after which the next
reconciliation binds the port.

## Distributed floating IPs

With `ovn-distributed-floating-ip=true`, the `dnat_and_snat` entry of a
floating IP gets `logical_port` (the name of the VM's LSP, `target.port_id`
in `_add_floatingip_nat()`) and `external_mac`. OVN then does the NAT on the
chassis where that port is bound: the floating IP's traffic enters and
leaves the physical network there and does not cross the gateway chassis.
SNAT of the subnets stays on the gateway chassis, and the gateway port still
needs a binding: OVN accepts `logical_port` only on routers with a
distributed gateway port.

- **Only on external networks with a physical network.** On a network
  without a `localnet` port there is no physical segment on the VM's
  chassis; such floating IPs stay centralized.
- **Not for load balancer VIPs.** They have no NAT entry
  (`docs/specs/nlb.md`, "Floating IP on a VIP") and are unchanged.
- **The MAC.** Not the MAC of the floating IP's LSP: that LSP keeps
  `"<MAC> <IP>"` in `addresses`, so the external switch already forwards
  that MAC to it, and the NAT's MAC would compete with it in the L2 lookup.
  A floating IP gets its own MAC the first time it is distributed, unique
  among LSPs, LRPs and NAT `external_mac`s
  (`ip_utils.random_unique_mac()` extended to NAT rows), stored in the
  floating IP's LSP as `external_ids:ovirt_floatingip_external_mac` and
  kept for its lifetime, so upstream ARP caches stay valid across
  re-association.
- **Ownership.** A NAT entry counts as distributed by the provider when its
  `external_mac` equals the stored `ovirt_floatingip_external_mac` of the
  floating IP whose address it has. Only those are turned back into
  centralized entries.
- **The VM's chassis must map the physical network.** Every chassis that
  hosts VMs with floating IPs needs the external network's physical network
  in `ovn-bridge-mappings`; otherwise the floating IP does not work while
  the VM runs there. The provider can not enforce this. When the Southbound
  DB is available, reconciliation logs a warning for a distributed floating
  IP whose port has `options:requested-chassis` (set from `binding:host_id`)
  naming a chassis without the mapping. `README.adoc` states the
  requirement.
- The VM's port being down does not change the entry (Neutron centralizes
  floating IPs of ports that are down; see "Differences from Neutron").

## Request paths

The callers stay where they are; what they write depends on the options:

| Path | Change |
|---|---|
| `_bind_new_gateway_port()`, in the transaction of `add_router()`/`update_router()` | chassis from the configured scheduler; written in the configured model. The new LRP is not in the IDL cache: its own binding is not counted, the external network is known from the request. |
| `_ensure_gateway_chassis()`, from SNAT sync and floating IP association | same, for an existing unbound port |
| `_remove_lr_gw_port()`, `delete_router()` | delete the router's owned `HA_Chassis_Group` in the same transaction |
| `_add_floatingip_nat()`, from `add_floatingip()`/`update_floatingip()` | `logical_port` and `external_mac` when the floating IP is distributed |

`_ensure_gateway_chassis()` commits on its own, outside the request
transaction (as now). It runs within a modifying request, and the
reconciliation run holds the same lock that serializes the modifying
Neutron and Octavia requests (`handlers.neutron._write_lock`), so they
never bind the same port twice and a run never interleaves with a request;
two binds of the same chassis to a port would fail on the unique index of
`Gateway_Chassis.name`. New
ports in `_bind_new_gateway_port()` are not visible to reconciliation before
the commit and need no lock. Concurrent `add_router()` requests may pick the
same chassis under `leastloaded`: the result is a little less balanced, not
wrong.

## Reconciliation

`reconcile_gateway_chassis()` in `provider/neutron/api/router_gateways.py`; each
run is one transaction, idempotent and computed from the committed state
(IDL cache). Steps:

1. **Binding model.** Owned bindings stored in the other model are
   converted to the configured one with the same chassis and priorities:
   create or reuse the group and clear `gateway_chassis`, or write the rows
   and clear `ha_chassis_group` and delete the group. The active chassis
   stays the same.
2. **Stale groups.** Owned groups whose router no longer exists or whose
   gateway port does not reference them are deleted.
3. **Scheduling**, only with `leastloaded` or `chance`, only if the
   Southbound DB is reachable and its IDL has synced; otherwise this step is
   skipped and logged once. For every owned binding:
   - a `static`-owned binding (second ownership rule) is scheduled anew,
     once, and gets the marker; this moves active gateways, so it is logged
     and documented as part of enabling a scheduler;
   - chassis that no longer exist or are no longer eligible are removed,
     but only if at least one eligible chassis is left for the port: a
     binding is never emptied, so an empty or broken `Chassis` table can not
     unbind all routers;
   - if fewer than `n` chassis remain, eligible ones are added at the lowest
     ranks by the scheduler;
   - the relative order of the remaining chassis is kept: the active
     gateway changes only when it was removed. Healthy bindings are not
     rebalanced; moving an active gateway interrupts traffic.
   - Unbound gateway ports of provider routers are bound.
4. **Floating IPs.** Every provider floating IP with a NAT entry is made
   distributed or centralized according to the option and the rules above,
   with `db_set` on its `NAT` row; with the option off, only the entries the
   provider distributed are changed.
5. Every change (router, port, removed and added chassis, model, floating IP
   mode) is logged at `INFO`.

When it runs:

- **Once at startup**, after the NB IDL has synced, in a background thread
  so the HTTP servers do not wait for it. With the default options and no
  owned groups or distributed entries, it writes nothing. This run is what
  applies a changed `ovn-gateway-binding` or `ovn-distributed-floating-ip`
  to existing routers and floating IPs, in both directions.
- **Periodically**, every `ovn-gateway-reschedule-interval` seconds, when
  the interval is not `0` and at least one of `ovn-gateway-scheduler`,
  `ovn-gateway-binding`, `ovn-distributed-floating-ip` is not at its
  default. A daemon thread (`provider/neutron/gateway_reconciler.py`)
  started by `ovirt_provider_ovn.py` and stopped when `serve()` returns.
  The loss and return of the Southbound DB are logged once each, not on
  every run.

The startup run is the first run of the reconciliation thread; with all
three options at their defaults the thread stops after it.

Reacting to `Chassis` events of the SB IDL (ovsdbapp `RowEvent`) would make
rescheduling faster. It is left out: the periodic run is simpler, covers the
provider being down while chassis change, and OVN fails over by BFD on its
own while a chassis is still listed.

## API

No change. `GET /v2.0/routers` and `GET /v2.0/floatingips` do not show the
gateway chassis or the NAT mode (Neutron's OVN driver does not either).
`docs/openapi/` is unchanged.

## Differences from Neutron

- No availability zones: `availability_zone_hints` of routers and the
  `availability-zones=` item of `ovn-cms-options` are ignored.
- Rescheduling is periodic, not driven by `Chassis` events.
- No fallback to non-gateway chassis when none has `enable-chassis-as-gw`.
- A distributed floating IP stays distributed while its port is down;
  Neutron moves it to the gateway chassis until the port is up again.
- The floating IP's `external_mac` is a MAC of its own, not the MAC of the
  floating IP port: the provider keeps that port as an LSP.
- Bindings and NAT entries the provider does not own are never changed.

## Code layout

| File | Change |
|---|---|
| `provider/ovirt_provider_config.py`, `ovirt_provider_config_common.py` | the new options, their readers and validation |
| `provider/ovn_connection.py` | `Chassis` in the SB IDL helper tables; `list_chassis()` returning `None` when the SB is unavailable or not synced, like `list_service_monitors()` |
| `provider/neutron/gateway_scheduler.py` (new) | pure functions: parsing of `ovn-cms-options` and `ovn-bridge-mappings`, eligibility, loads, the three schedulers, ownership, the reconciliation plan per port (chassis to remove and add, model conversion) |
| `provider/neutron/api/router_gateways.py` | the request paths above; `reconcile_gateway_chassis()` applying the plan |
| `provider/neutron/api/floating_ips.py` | distributed NAT entries, the floating IP's MAC, the floating IP step of reconciliation |
| `provider/neutron/api/routers.py`, `router_interfaces.py` | group deletion with the gateway or the router |
| `provider/neutron/mappers/floating_ips.py` | `OVN_FLOATINGIP_EXTERNAL_MAC = 'ovirt_floatingip_external_mac'` |
| `provider/ovndb/ovn_north.py` | binding in both models with the marker; removal of single chassis; group lookup and deletion; NAT update |
| `provider/ovndb/gateway_chassis_command.py`, `ha_chassis_group_command.py` (new) | writing exactly a binding in either model, clearing the other one; deleting a router port so that its group can go in the same transaction |
| `provider/neutron/ip.py` | `random_unique_mac()` also avoids NAT `external_mac`s |
| `provider/ovirt_provider_ovn.py` | the startup run and the periodic thread |
| `README.adoc`, `provider/ovirt-provider-ovn.conf` | options, enabling a gateway node, the bridge mapping requirement of distributed floating IPs, moving existing installations |
| `docs/specs/tx_behavior.md` | the group created and referenced in the request transaction |
| `BACKLOG.md` | the items of "Not in scope" |

## Delivery

Three PRs, each to `master` from an up-to-date `master` (no stacking), each
usable on its own:

1. Southbound `Chassis`, eligibility, `leastloaded` and `chance`, the
   `Gateway_Chassis` marker, ownership, reconciliation (steps 3 and 5) and
   the periodic thread.
2. `ovn-gateway-binding=ha_chassis_group`: the group in the request paths,
   reconciliation steps 1 and 2, the startup run.
3. `ovn-distributed-floating-ip`: NAT entries, the MAC, reconciliation
   step 4.

## Acceptance criteria

Defaults:

1. With the default options, the existing tests pass unchanged, the NB
   writes of `add_router()`, `update_router()`, `delete_router()`, floating
   IP association and SNAT sync are the same as before, the startup run
   writes nothing and no periodic thread is started.

Schedulers:

2. `leastloaded`, three eligible chassis, six routers with gateways: each
   chassis is the active gateway of two routers; each port has three chassis
   with distinct priorities.
3. `chance` with a seeded generator: the chassis are a subset of the
   eligible ones, of size `n`, without repetition.
4. A chassis without `enable-chassis-as-gw`, without the bridge mapping of
   the external network's physical network, or outside a set
   `ovn-gateway-chassis`, is never chosen; `ovn-cms-options` is read from
   `other_config` and, if absent there, from `external_ids`.
5. `ovn-gateway-chassis-max=2`: no port gets more than two chassis.
6. After `ovn-sbctl chassis-del` of an active gateway, within one interval
   the affected ports lose it, the next chassis is active, and they are
   filled up to `n` if there are candidates.
7. A new eligible chassis is added to ports that have fewer than `n`; full
   ports are not changed.
8. With the Southbound DB unreachable or the `Chassis` table empty, a run
   removes no chassis.
9. Enabling a scheduler on an installation with `static` bindings and the
   same `ovn-gateway-chassis` schedules them anew once; bindings that do not
   match the list are not changed.
10. Ports whose bindings are not owned (rows without the marker that do not
    match the list, groups without the router's `ovirt_router_id`) are never
    changed.
11. No eligible chassis: floating IP association answers 400 and SNAT logs
    the warning, as today without `ovn-gateway-chassis`.

HA chassis groups:

12. `ha_chassis_group`: a router with a gateway has one group
    `ovirt-gw-<router id>` with the chassis and priorities the scheduler
    chose; the port's `gateway_chassis` is empty; it is written in the
    request transaction.
13. Removing the gateway or deleting the router deletes the group in the
    same transaction; moving the gateway to another network reuses it.
14. Switching `ovn-gateway-binding` and restarting converts every owned
    binding in both directions and keeps its active chassis; stale owned
    groups are deleted.

Distributed floating IPs:

15. With the option on and an external network with a physical network,
    the NAT entry has `logical_port` = the VM's LSP and `external_mac` = the
    floating IP's own MAC, different from the MAC of its LSP and stable
    across disassociation and association.
16. External networks without a physical network and load balancer VIPs
    keep centralized entries / no entries.
17. Switching the option and restarting converts the provider's entries in
    both directions; entries distributed by others are not changed.
18. Live: the floating IP answers from the VM's chassis (no floating IP
    traffic on the gateway chassis, checked with `tcpdump`), SNAT of the
    subnet still leaves through the gateway chassis.

## Testing

- Unit tests:
  - `provider/tests/test_gateway_scheduler.py` for the pure functions with
    plain row stubs: parsing, eligibility, loads, tie-breaking, the
    maximum, the allow list, `chance` with a seeded generator, ownership,
    the reconciliation plans of criteria 6 to 10 and 14;
  - the API paths with `object.__new__(NeutronApi)` and `MagicMock`
    `idl`/`ovn_north`/`tx_manager`, asserting on the commands added to the
    transaction, as in `tests/test_router_gateway.py` and
    `tests/test_floatingip.py` (criteria 1, 12, 13, 15, 16);
  - configuration readers, defaults and invalid values.
  Each must fail without the change.
- Live checks: OVN central container with three ovn-controller containers
  (`docs/specs/integration-testing-env.md`), `ovn-cms-options` and
  `ovn-bridge-mappings` set on them, the provider from the tree with each
  option; check `ovn-nbctl lrp-get-gateway-chassis`,
  `ovn-nbctl ha-chassis-group-list`, `ovn-nbctl lr-nat-list` and
  `ovn-sbctl show` after creating routers and floating IPs, after
  `ovn-sbctl chassis-del`, after adding a chassis and after switching each
  option and restarting; check criterion 18 and that `ovn-northd` logs no
  warnings about the bindings. Run it on the OVN versions of
  `docs/specs/metadata.md` (21.12, 22.09, 24.03).
- Integration tests in `provider/integration-tests/` if the CI environment
  gets more than one controller container; otherwise a `BACKLOG.md` entry.
  The OpenStack CLI and Terraform tests must pass unchanged with the
  default options.

## Not in scope

Each goes into `BACKLOG.md` when this is implemented:

- Router `availability_zone_hints` and chassis availability zones: they
  need API and contract changes.
- Rescheduling on `Chassis` events.
- Rebalancing of healthy bindings, e.g. an admin command.
- Applying a changed `ovn-gateway-chassis` to existing `static` bindings
  that no longer match it.
- Centralizing distributed floating IPs of ports that are down.
