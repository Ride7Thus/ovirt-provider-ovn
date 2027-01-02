# Specification for a network load balancer (NLB) in ovirt-provider-ovn

Status: option B is implemented, see [Server layout](#server-layout) and
the sections after it. [Not done yet](#not-done-yet) lists what is missing.

## Motivation
ovirt-provider-ovn implements a subset of the
[networking API](https://docs.openstack.org/api-ref/network/v2/)
(networks, subnets, ports, routers, floating IPs, security groups) on top
of the OVN northbound database. Workloads on oVirt that are deployed with
OpenStack tooling (openstacksdk, Ansible `openstack.cloud`, Terraform,
Kubernetes cloud-provider-openstack) also expect a load balancer service.

OVN already has a native, distributed L4 load balancer: the `Load_Balancer`
table, attached to logical switches and logical routers. The OpenStack
project [ovn-octavia-provider](https://docs.openstack.org/ovn-octavia-provider/latest/)
exposes exactly this through the Octavia API. This spec describes how to
offer the same feature from ovirt-provider-ovn, with an API that existing
OpenStack clients can use unchanged.

## Scope
In scope:
* L4 load balancing for TCP, UDP and SCTP.
* IPv4 and IPv6 VIPs on provider-managed networks (health monitors IPv4
  only).
* Members on the VIP network or on networks routed to it by a provider
  router.
* Floating IPs on the VIP.
* Health monitors (TCP, UDP-CONNECT) backed by OVN service monitors.

Out of scope, same as ovn-octavia-provider:
* L7 (HTTP routing, `l7policies`, `l7rules`), TLS termination, certificates.
* Amphorae, flavors, availability zones, quotas.
* Load balancing algorithms other than `SOURCE_IP_PORT`.

## API options

### A. Neutron LBaaS v2 extension
Routes under the neutron endpoint, `/v2.0/lbaas/loadbalancers`,
`/v2.0/lbaas/listeners`, `/v2.0/lbaas/pools`, ..., announced as the `lbaasv2`
extension in `SUPPORTED_EXTENSIONS` (`provider/constants.py`).

* + Fits the current server: the neutron handler drops the first path
  element (`BaseHandler._parse_request_path()`), so `lbaas/loadbalancers` is
  just another `@rest` route.
* + No change to the Keystone catalog.
* − neutron-lbaas was deprecated in Queens and removed in Train (2019).
  openstacksdk, the `openstack loadbalancer` CLI, Ansible `openstack.cloud.lb_*`,
  Terraform `openstack_lb_*_v2` (by default) and cloud-provider-openstack all
  talk to the `load-balancer` service, not to neutron. Only
  `python-neutronclient` before Train and very old Terraform providers
  (`use_octavia = false`) use this API.

### B. Octavia v2 API (recommended)
Routes under `/v2/lbaas/...` on a `load-balancer` endpoint published in the
Keystone service catalog, with the semantics of the `ovn` Octavia provider.

* + This is what every current client uses.
* + The resource model is the LBaaS v2 model with a few additions
  (`vip_port_id`, `provider`, `/status`, `/stats`, cascade delete,
  batch member update), so option A is a subset of it.
* + ovn-octavia-provider is a reference for the mapping to OVN, including
  corner cases (multiple protocols, health check source ports, FIPs).
* − New endpoint in the catalog (`provider/handlers/keystone_responses.py`),
  new configuration key for the port, version discovery document at its
  root.
* − Clients expect the asynchronous Octavia life cycle
  (`provisioning_status`), see [Status handling](#status-handling).

### C. Both A and B on one implementation
The neutron handler already accepts `/v2.0/lbaas/...` and `/v2/lbaas/...`
alike, because it ignores the version element. The same `@rest` routes can
therefore serve option A on the neutron port and option B on the
`load-balancer` port, with a different root document on each.

* + Legacy clients work at no extra cost once B exists.
* − The LBaaS v2 and Octavia bodies differ slightly (`tenant_id` vs
  `project_id`, Octavia-only fields, the `lbaasv2` extension must be
  announced). Keeping both correct is ongoing work and test matrix.

Decision: B is implemented. C stays an option if a user of the legacy API
shows up: the same API code could be served on the neutron port as well,
with the body differences above handled there.

### D. No new API, conventions on Neutron resources
A port with a marker in `external_ids` (or a custom extension) whose
members are given as `allowed_address_pairs` or in a description.
Rejected: no client understands it, and it is not Neutron compatible.

## Server layout
* A third `HTTPServerIPv6` in `provider/ovirt_provider_ovn.py`, next to the
  keystone and neutron ones, serves `LoadBalancerHandler`
  (`provider/handlers/load_balancer.py`). It validates the token like
  `NeutronHandler` and takes the same `_write_lock`, because load balancers
  allocate addresses and change ports, routers and floating IPs.
* Configuration: `[PROVIDER] octavia-port`, default 9876 (Octavia's port);
  `0` disables the server and the catalog entry. `openstack-octavia-id` is
  the id of the catalog endpoint. The port is added to the firewalld
  service (`provider/scripts/ovirt-provider-ovn.xml`) and the Dockerfile.
* Catalog: a `load-balancer` service named `octavia` in the token response,
  with the URL `octavia_url()` (no version, as Octavia publishes it).
* `GET /` answers the Octavia versions document (`v2.0`, `CURRENT`, link to
  `/v2/`), which keystoneauth uses for discovery. Like the neutron handler,
  the first path element is dropped, so `/v2/lbaas/...` (openstacksdk) and
  `/v2.0/lbaas/...` (gophercloud, Terraform) both work.
* The routes live in `provider/handlers/lbaas_routes/` and are listed in
  `docs/openapi/load-balancer-v2.yaml`, which `automation/check_openapi.py`
  checks.

## Storage: one model per load balancer
A load balancer and everything below it (listeners, pools, members, health
monitors) is one JSON document, the *model*, stored in the `external_ids`
of its VIP port under `ovirt_lb`, next to `ovirt_lb_id`. The OVN rows are
derived from the model and never read back as the source of truth.

Why: an Octavia load balancer has several objects without a natural OVN
row (a pool without listener, a disabled listener, a health monitor that is
off), and the OVN rows change shape with the protocols in use. Deriving
the rows from one document keeps every request a read-modify-write of one
value plus a recomputation, under the write lock and in one transaction.
ovn-octavia-provider also keeps its metadata as JSON-like strings in
`external_ids`.

Every request:
1. reads the models from the VIP ports (`LoadBalancersApi._list_lb_models`),
2. changes the model in memory and validates the REST input
   (`provider/neutron/mappers/load_balancers.py`),
3. validates the model against the topology (`LbValidateCommand`, a
   read-only command that runs `lb_render.validate()`),
4. in one transaction: writes the model, creates or deletes health check
   ports, and adds `LbSyncCommand`.

`LbSyncCommand` (`provider/ovndb/lb_commands.py`) runs last in the
transaction. It reads the IDL, which already shows the pending changes of
the earlier commands of the transaction (a new VIP port, a floating IP
association), renders the model with `lb_render.render()` and brings the
`Load_Balancer` rows, their health checks and the `load_balancer` columns
of switches and routers in line, changing only what differs. It uses the
generic IDL row API only, so it works with ovsdbapp 1.15 (el8, el9), which
has no health check commands, and with 2.x (el10).

One detail of the python IDL: when a transaction both rewrites a map
column (`db_set`) and removes keys from it (`db_remove`), as the floating
IP code does, the IDL still shows the removed keys until the commit.
`lb_commands._external_ids()` applies the pending removals.

## Resources and their OVN mapping

| Octavia resource | OVN northbound |
|---|---|
| loadbalancer | the VIP port (an LSP holding the model) and one `Load_Balancer` row per protocol in use, named `ovirt-lb-<lb id>-<protocol>` |
| listener | a key `VIP:protocol_port` in `vips` (`[VIP]:port` for IPv6) |
| pool | the value of that key, `ip1:port1,ip2:port2` |
| member | one entry of that value |
| healthmonitor | a `Load_Balancer_Health_Check` row per VIP key, plus `ip_port_mappings` |
| floating IP on `vip_port_id` | one more key `FIP:protocol_port` per listener |

Rows carry `ovirt_lb_id` and `ovirt_lb_protocol` in `external_ids`.

### Load balancer
* `POST` takes `vip_subnet_id`, `vip_network_id` (its subnet is used) or
  `vip_port_id`, and optionally `vip_address`.
* Without `vip_port_id` the provider creates an unbound LSP on the VIP
  network holding the address statically, like a floating IP. The address
  is picked with `FloatingIpsApi._allocate_floating_ip_address()`, which
  got a `reserved` argument for addresses picked earlier in the same
  request. The port is a normal Neutron port (`name: octavia-lb-<id>`,
  `device_owner: Octavia`, `device_id: lb-<id>`).
* With `vip_port_id` the user's port becomes the VIP. Its floating IPs
  stop being NAT entries and become VIPs of the load balancer. When the
  load balancer is deleted, the port is kept, the model is removed from it
  and the NAT entries come back.
* The load balancer id is a new UUID, not the port id, because the port
  can be the user's.
* Without listeners there is no `Load_Balancer` row: an empty row would do
  nothing.
* `admin_state_up: false` deletes the rows; the model keeps everything and
  the rows come back with `true`.
* Fully populated create: `listeners` (each with an optional
  `default_pool` holding `members` and `healthmonitor`) and `pools` in the
  `POST` body are created in the same transaction. cloud-provider-openstack
  uses this. Listener and pool `POST` accept the nested objects as well
  (single-call create).
* `DELETE` answers 400 while listeners or pools exist (as Octavia), unless
  `?cascade=true`.

#### The VIP port
The VIP port is never bound. Its addresses are `"<MAC> <VIP>"` and
`unknown`:
* `"<MAC> <VIP>"` keeps the VIP out of the dynamic addresses ovn-northd
  hands out, and gives routers the MAC of the VIP (`lr_in_arp_resolve`),
  which a floating IP of the VIP needs;
* `unknown` makes ovn-northd add no ARP responder for the port. A client
  on the VIP's subnet then gets the MAC of the subnet's router: the switch
  sends ARP requests for the VIP of a load balancer attached to the router
  to the router port, and the router answers them. After the switch's
  load balancer translated the destination to a backend, the packet goes
  to the router, which routes it back to the backend. With the VIP port's
  MAC in the ARP reply, the switch would deliver the translated packet to
  the unbound VIP port, where it is dropped (`ovn-trace`: `ct_lb_mark`,
  then `output to <VIP port>`). Empty addresses would avoid the ARP
  responder as well, but then ovn-northd could give the VIP to another
  port.

A user's port used as VIP (`vip_port_id`) gets `unknown` and loses it again
when the load balancer is deleted. VIP ports of earlier versions get it at
startup (`NeutronApi.sync_load_balancer_vip_ports()`, run by
`neutron/startup_sync.py`). The port API does not show `unknown`: it reads
the first address only.

So the VIP subnet needs a router for clients on it, as for every other
client: without one nobody answers ARP for the VIP.

The DNS name of a load balancer is the `dns_name` of its VIP port
(`dns-integration`, see "Names of load balancers" in `docs/specs/dns.md`).

### Listener
* `protocol` TCP, UDP or SCTP; HTTP, HTTPS, TERMINATED_HTTPS and PROMETHEUS
  answer 400. A protocol and port can be used once per load balancer; TCP
  and UDP may share a port number.
* A listener without pool, or whose pool has no enabled member, is a key
  with an empty value. The rows have `options:reject=true`, so OVN answers
  with a TCP reset or ICMP unreachable instead of dropping silently.
* `connection_limit` only `-1`; `insert_headers`, `allowed_cidrs` and all
  TLS fields only their empty value. The `timeout_*` fields are stored and
  returned but not enforced: OVN has no per load balancer timeouts.
* Deleting a listener keeps its pool.

### Pool
* `lb_algorithm` only `SOURCE_IP_PORT` (OVN's default 5-tuple hash), as
  the `ovn` Octavia provider. `session_persistence` only null.
* The pool's protocol must be the listener's.
* `listener_id` makes it the listener's default pool (409 if the listener
  has one); with only `loadbalancer_id` it is unattached until a listener
  sets `default_pool_id`. A pool can be the default pool of several
  listeners.
* Deleting a pool deletes its members and health monitor and clears
  `default_pool_id` of its listeners.

### Member
* `weight` 1 (default) or 0; 0 takes the member out of rotation, as
  `admin_state_up: false` does. OVN has no weights, so other values answer
  400. `backup`, `monitor_address`, `monitor_port` only their defaults.
* `subnet_id` is optional: the VIP subnet is used when it contains the
  address, otherwise the provider subnet that does.
* The member subnet must be the VIP subnet or a subnet whose gateway is the
  same provider router as the VIP subnet's (`gateway_router`), and use the
  same IP version as the VIP. Otherwise 400: stricter than Octavia, but a
  load balancer is never silently broken.
* `PUT /v2/lbaas/pools/{pool_id}/members` replaces the members: a member
  with the address and port of an existing one keeps its id and gets the
  given updatable attributes, the others are created, the rest deleted.
* Address and port can not be updated (as Octavia).
* `tags` are stored and returned; `GET .../members?tags=a,b` lists the
  members that have all the tags, `tags-any=a,b` those with any of them.

#### Taking a member out of service (draining)
`admin_state_up: false` or `weight: 0` removes the member's address from
the backends of the `Load_Balancer` rows; the member itself, its health
check mapping and its status stay. In OVN:
* Connections opened before keep their backend: their conntrack entry,
  created by `ct_lb_mark`, keeps translating the VIP to it.
* New connections go only to the remaining backends.
* `DELETE` of the member changes the rows the same way, so connections
  that are still open keep working after it too; they end when the client
  or the backend closes them, or when the backend VM goes away.

The provider never sets `options:ct_flush` on the rows (off by default in
the OVN versions that have it, 24.03 among them). With `ct_flush=true`
ovn-controller flushes the conntrack entries of removed backends, and open
connections are reset as soon as the member is disabled. Options set by
others on the rows are kept, `ct_flush` included.

So an external service can drain a member with `admin_state_up: false`,
wait, then delete it, as ovirt-autoscaling does. To find the address of a
VM for a member, it can list `GET /v2.0/ports?device_id=<vNIC id>`: the
oVirt engine creates the port of a vNIC with the vNIC id as `device_id`
(`BaseNetworkProviderProxy.createNewPortForAllocate()`), and `fixed_ips`
hold the address.

`provider/integration-tests/test_lb_member_drain.py` checks this with
traffic: a long-lived connection keeps its backend after the member is
disabled (or its weight set to 0) and after it is deleted, while new
connections reach only the other backend. Without `ct_flush` checked
on OVN 24.03.10 (OVS 3.3, userspace datapath); with `ct_flush=true` the
long-lived connection was reset when the member was disabled.

### Attachment to switches and routers
OVN applies a `Load_Balancer` of a logical switch to traffic entering the
switch from its ports, in a distributed way (on the client's chassis). The
rows are attached to:
* the VIP network and every member network;
* when the VIP subnet has a gateway router: that router, and every network
  whose subnet has the same gateway router, so clients on any of them reach
  the VIP through their own switch;
* the router of each floating IP of the VIP, which handles traffic from
  the external network on its gateway chassis.

Adding or removing a router interface re-renders all load balancers
(`RouterInterfacesApi` calls `_resync_load_balancers()`).

### Health monitor
* `TCP` for TCP pools, `UDP-CONNECT` for UDP pools. HTTP, HTTPS, PING,
  SCTP and TLS-HELLO answer 400, as do monitors on SCTP pools and on IPv6
  load balancers. A pool has at most one monitor. `timeout` must not be
  greater than `delay`.
* Each VIP key of a monitored listener, floating IPs included, gets a
  `Load_Balancer_Health_Check` row with `interval` (`delay`), `timeout`,
  `success_count` (`max_retries`) and `failure_count` (`max_retries_down`).
  Rows no longer referenced are garbage collected by OVSDB.
* `ip_port_mappings[member ip] = "<member port>:<source ip>"`. The member
  port is found by its address on the member network. The source address is
  that of a *health check port*: an unbound LSP the provider creates on each
  subnet with monitored members (`name: ovn-lb-hm-<subnet id>`,
  `device_owner: ovn-lb-hm:distributed`, `ovirt_lb_hm_port=<subnet id>`),
  as ovn-octavia-provider does. It is deleted with the last monitored
  member of the subnet, across all load balancers. A member whose address
  is no provider port is balanced but not monitored.
* `NB_Global.options:svc_monitor_mac` is set by northd.

### Floating IP on a VIP
OVN NAT does not apply to load balancer VIPs, so a floating IP associated
with a VIP port (`POST`/`PUT /v2.0/floatingips` with that `port_id`):
* gets no `dnat_and_snat` entry (`_add_floatingip_nat()` and
  `_remove_floatingip_nat()` skip VIP ports),
* becomes one more key per listener in the rows, with the same members and
  health checks, and the rows are attached to its router.

The rest of the floating IP model is unchanged: an LSP on the external
network, the router id, and the checks that block removing the router, its
gateway or interfaces while the floating IP uses them. Association,
disassociation and deletion add an `LbSyncCommand` for the VIP's load
balancer to the floating IP transaction.

### Dependency checks
* `DELETE /v2.0/ports/{id}` of a VIP or health check port: 409; `PUT` that
  changes their addresses: 409.
* `DELETE /v2.0/subnets/{id}` and `/v2.0/networks/{id}`: 409 while a VIP or
  member uses the subnet (a network with a VIP port is refused anyway,
  because it has ports).
* Removing a router interface: 409 while a load balancer with members on
  more than one subnet uses that subnet. A load balancer within one subnet
  does not need the router; it is re-rendered instead.
* Floating IPs on VIPs are covered by the floating IP checks.

## Status handling
Octavia is asynchronous: `POST` answers 201 with `PENDING_CREATE` and
clients poll until `ACTIVE`. The provider applies every change before
answering, so:
* `provisioning_status` is always `ACTIVE`. Pollers stop at their first
  read; a failed request answers an error and changes nothing.
* `DELETE` answers 204; a following `GET` answers 404, which clients treat
  as deleted.
* `operating_status`, computed by `compute_operating_statuses()`:
  * `OFFLINE` for disabled resources and everything below a disabled load
    balancer; `NO_MONITOR` for members of pools without enabled monitor.
  * Monitored members: from the southbound `Service_Monitor` table, matched
    by address, port and protocol: `online` → `ONLINE`, `offline`/`error` →
    `ERROR`, no row yet → `NO_MONITOR`. A pool is `ERROR` when all its
    monitored members are, `DEGRADED` when some are; listeners and the load
    balancer are `DEGRADED` then.
  * The southbound database is read only when `[OVN REMOTE] ovn-sb-remote`
    is set (`ovn_connection.connect_sb()`, a read-only IDL on the
    `Service_Monitor` table, retried at most every 60 s after a failure).
    Without it, monitored members are `ONLINE`.
  * northd marks a monitor `offline` while the member port is not bound to
    a chassis, so members that are no running VMs show `ERROR`.
* `GET .../status` returns the status tree, `GET .../stats` zeros (OVN
  keeps no per VIP counters).

## Other endpoints
| Endpoint | Answer |
|---|---|
| `GET /` | versions document, no token needed |
| `GET /v2/lbaas/providers` | `ovn` only |
| `GET /v2/lbaas/providers/{provider}/flavor_capabilities`, `.../availability_zone_capabilities` | empty; 400 for another provider |
| `GET /v2/lbaas/flavors`, `flavorprofiles`, `availabilityzones`, `availabilityzoneprofiles` | empty lists (other methods 405) |
| `GET /v2/lbaas/l7policies` | empty list; `POST` 400 |
| `GET /v2/lbaas/quotas`, `/quotas/defaults`, `/quotas/{project_id}` | unlimited (`-1`) |
| `PUT .../loadbalancers/{id}/failover` | 202, nothing to do |
| `/v2/octavia/amphorae` | 404 |

A `provider` other than `ovn` in a request answers 400. Unknown attributes
answer 400, as Octavia does.

List filters work on any attribute, plus `loadbalancer_id` on listeners
and pools, `listener_id` on pools and `pool_id` on health monitors (they
match the reference lists; cloud-provider-openstack lists listeners by
`loadbalancer_id`), and `tags` / `tags-any`. Pagination and
sorting parameters are ignored.

## Code layout
* `provider/neutron/mappers/load_balancers.py`: field specs and validation
  of the REST input, mapping of the model to REST, operating statuses,
  status tree, list filtering. Pure, no OVN access.
* `provider/ovndb/lb_render.py`: `render()` and `validate()`, the OVN rows
  and attachments of a model, given a `Topology`. Pure.
* `provider/ovndb/lb_commands.py`: `IdlTopology`, `LbValidateCommand`,
  `LbSyncCommand`.
* `provider/neutron/api/load_balancers.py`: `LoadBalancersApi`, a mixin of
  `NeutronApi`, with the CRUD of all resources, VIP and health check ports,
  and the checks called by the networking API.
* `provider/handlers/load_balancer.py`, `provider/handlers/lbaas_routes/`,
  `provider/handlers/lbaas_responses.py`: the HTTP side.
* Hooks in `floating_ips.py`, `ports.py`, `subnets.py`, `networks.py`,
  `router_interfaces.py` of `provider/neutron/api/`.

## Dependencies
* OVN: the spec file requires `ovirt-openvswitch-ovn-* >= 2.15`. The
  provider uses the `Load_Balancer` columns `vips`, `protocol`, `options`,
  `health_check` and `ip_port_mappings`, and `Load_Balancer_Health_Check`.
  It checks for the health check table and columns and answers 400 to
  monitors when they are missing. Tested against OVN 24.03; the versions
  shipped for el8 and el9 still have to be tested.
* ovsdbapp 1.15 (el8, el9) and 2.x (el10): tested with 1.15.3 and 2.10.
* No new Python dependencies.

## Differences from Octavia
| Feature | Octavia (amphora) | ovn-octavia-provider | this provider |
|---|---|---|---|
| L7, HTTP(S) listeners, TLS | yes | no | no |
| Algorithms | RR, LC, SOURCE_IP, SOURCE_IP_PORT | SOURCE_IP_PORT | SOURCE_IP_PORT |
| Member weight | yes | no | 0 or 1 |
| Health monitors | all types | TCP, UDP-CONNECT (SCTP in newer releases) | TCP, UDP-CONNECT, IPv4 only |
| Member status | yes | yes (SB) | yes with `ovn-sb-remote` |
| Listener timeouts | yes | no | stored, not enforced |
| Statistics | yes | no | zeros |
| `provisioning_status` | async | async | always `ACTIVE` |
| Flavors, AZs, quotas | yes | n/a | empty / unlimited |
| Pagination, sorting | yes | yes | no |
| Projects | multi-tenant | multi-tenant | single tenant, like the rest of the provider |

## Testing
* Unit tests: `provider/tests/test_lb_render.py`, `test_lb_mappers.py`,
  `test_api_load_balancers.py`, `test_lbaas_handler.py`.
* Manually, against OVN 24.03 (NB, SB and northd) with openstacksdk, on
  ovsdbapp 2.10 and 1.15.3: create/update/delete of all resources, fully
  populated create, batch member update, health checks and health check
  ports, floating IP on a VIP and on a user port used as VIP, dependency
  checks, cascade delete, member status from the southbound database, and
  `ovn-trace` of a client on another network of the router reaching a
  member through `ct_lb_mark` in its own switch.
* Integration test with traffic: `provider/integration-tests/
  test_lb_member_drain.py` (draining and deleting a member, no
  `ct_flush`, member `tags` filter, ports by `device_id`, the VIP reached
  from its own subnet and from a backend), with backends and clients in IP
  namespaces of the controller container.

## Not done yet
* Integration tests with traffic for the rest: health checks taking a
  backend out, floating IPs on VIPs, UDP; Ansible `openstack.cloud.lb_*`.
* A VIP subnet without a router: no client reaches the VIP (see
  `BACKLOG.md`).
* Tests on the OVN versions shipped for el8 and el9.
* `SOURCE_IP` (`selection_fields=ip_src`), `allowed_cidrs` (an ACL on the
  VIP), SCTP and IPv6 health monitors, pagination.
* The legacy LBaaS v2 paths on the neutron port (option C).
