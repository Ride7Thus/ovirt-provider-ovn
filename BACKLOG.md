# Backlog

## Unit tests fail with ovsdbapp 3.x

`tox -e coverage` pins `ovsdbapp<3` (see `tox.ini`). The reason: ovsdbapp
3.x added a `tier` argument to `OvnNbApiIdlImpl.pg_acl_del()` and passes it
on to `PgAclDelCommand`. A test mocks that command class and expects the
old argument list, so it fails:

- `provider/tests/test_api_security_groups.py`,
  `test_delete_security_group_rule`: the `expected_del_call` assertion
  fails in both parametrizations.

None of the target distributions ships ovsdbapp 3.x yet (el8 and el9 have
1.15, el10 has 2.11), so the pin is harmless for now.

To fix:

- Make `extend_call_by_version()` in `provider/tests/ovn_north_data.py`
  handle 3.x (append `None` for `tier`), or compare only the arguments the
  provider passes itself.
- Check that the provider code still works with 3.x, not only the tests.
- Remove the `ovsdbapp<3` pin from `tox.ini`.

## Router routes: nexthop not checked

Neutron refuses a route whose nexthop is not on a subnet connected to the
router, and a nexthop that is an address of the router itself
(`InvalidRoutes`, 400). The provider stores such a route, in a PUT of
`routes` and in `add_extraroutes` alike (`docs/specs/extraroutes.md`).
OVN ignores a route it can not resolve. To check it, compare the nexthop with
the networks of the router's ports, including ports that an administrator
linked with `peer`, so that routes through them stay possible.

## Network load balancer (Octavia v2 API): what is left

The Octavia v2 API is served on `[PROVIDER] octavia-port` (design and
behavior in `docs/specs/nlb.md`). Missing:

- A load balancer whose VIP subnet has no router is reachable by no
  client: nobody answers ARP for the VIP, as the VIP port has the
  `unknown` address so that clients on a routed VIP subnet get the
  router's MAC (`docs/specs/nlb.md`, "The VIP port"). Members must be on
  the VIP subnet then, so the case is of little use; refusing it, or
  documenting it in the API, is open.
- Traffic tests for the rest of the load balancer: health checks taking a
  backend out, floating IPs on VIPs, UDP, the Ansible
  `openstack.cloud.lb_*` modules. Draining and deleting members is covered
  by `provider/integration-tests/test_lb_member_drain.py`.
- A run against the OVN versions shipped for el8 and el9.
- `SOURCE_IP` (`selection_fields=ip_src`), `allowed_cidrs` (an ACL on the
  VIP), SCTP and IPv6 health monitors, pagination of list requests.

## ovn-bgp-agent: what is left

The southbound driver of ovn-bgp-agent announces router gateways, floating
IPs (with `ovn-gateway-nat-addresses=true`) and tenant subnets (design and
findings in `docs/specs/bgp_agent.md`). The plan, in this order (details in
the "Plan" section of the spec):

1. Migration of router ports with the legacy `lrp<id>` names (before
   1.3.0) to `lrp-<id>`: on such a gateway the agent's whole periodic sync
   fails with `IndexError`, so after a restart of the agent other routers'
   addresses are missing too; such interfaces are skipped. The provider
   only logs a warning for them at startup.
2. Static port addresses instead of `"<MAC> dynamic"`: VMs with dynamic
   addresses on provider networks are not announced, because OVN copies
   `addresses` into `Port_Binding.mac`, where the agent reads the address.
3. A container image of ovn-bgp-agent for the hosts, with a unit and a
   configuration template; checks of traffic through a real uplink,
   failover between gateway chassis, VLAN provider networks and vdsm's
   bridges; upstream patches for the `IndexError` and the missing
   `eventlet` requirement.
4. A spec for the dynamic routing of OVN 25.03 or later (the provider sets
   options on routers and their ports, ovn-controller and FRR announce the
   routes without an agent).

Not planned for now:

- The northbound driver (`nb_ovn_bgp_driver`): Neutron's `external_ids`
  keys, `neutron-<id>` names, `NAT.gateway_port` and the
  `NB_Global` `neutron:fip-distributed` flag. Needs its own spec.
- Load balancer VIPs: the agent looks for Neutron's `ovn-lb-vip-<id>`
  ports, which the provider's load balancers do not have.

## Gateway chassis scheduling: what is left

`docs/specs/gateway_scheduler.md` is implemented:
`ovn-gateway-scheduler` (`leastloaded`, `chance`),
`ovn-gateway-binding=ha_chassis_group` and `ovn-distributed-floating-ip`.
Not planned yet:

- Router `availability_zone_hints` and the `availability-zones=` item of
  `ovn-cms-options`: they need API and contract changes.
- Rescheduling on `Chassis` events of the southbound IDL instead of only
  every `ovn-gateway-reschedule-interval` seconds.
- Rebalancing of healthy bindings, e.g. after a chassis is added: today a
  new chassis only fills up bindings with fewer than
  `ovn-gateway-chassis-max` chassis.
- With `static`, a changed `ovn-gateway-chassis` does not reach existing
  bindings.
- Distributed floating IPs of VM ports that are down stay distributed;
  Neutron centralizes them until the port is up again.
- The warning about a chassis without the bridge mapping of a distributed
  floating IP looks at `options:requested-chassis` of the VM port, set only
  with `ovs-version-2.9=true`, not at the chassis the port is bound to in
  the southbound `Port_Binding`, which the southbound IDL does not monitor.
- Integration tests with more than one ovn-controller container; the
  scheduler, the HA chassis groups and distributed floating IPs are
  covered by unit tests and live checks only.

## Several fixed IPs on a port: what is left

`docs/specs/multiple_fixed_ips.md` is implemented. Open:

- The provider allocates the addresses of a port with several entries
  itself and holds `address_allocation_lock` while it does; it waits for
  the ports of the network that wait for a dynamic address from
  ovn-northd. A port created by another client of the NB DB, or by another
  provider instance, whose row has not reached this provider's IDL yet can
  still get the same address: northd does not move a dynamic address that
  collides with a static one.
- An address in use by another port is refused with 400; Neutron answers
  409 (`IpAddressAlreadyAllocated`).
- Several subnets per network, and so IPv4 and IPv6 addresses on one port;
  allowed address pairs.

## Names in the DNS of OVN: what is left

`docs/specs/dns.md` is implemented behind `[NETWORK] ovn-dns-enabled`.
Open:

- The meter of `ovn-dns-meter-rate` limits nothing on the hosts tested: Open
  vSwitch 2.15.8 and 2.17.9 with the kernel datapath answered 500 of 500
  queries in a second with a fair meter of 10 or 50, and the meter counted
  no packet (`docs/specs/dns.md`). To find out: whether a newer Open vSwitch
  or the userspace datapath applies a meter to `controller(...,pause)`; if
  none does, say so in the README or drop the option. The rate of 1000 is
  still a guess.
- Guests with glibc, systemd-resolved, musl and Windows, on every OVN
  version hosts may have, are not tried; `ovn-owned` (OVN 24.03) is written
  when the NB schema has it, which was checked only with unit tests.
- The engine: whether VM names are unique regardless of case and in the
  installation or only in a data center; the coVirt Engine sends the VM
  name as `dns_name` only when the extension is listed.
- Whether the network data of ovirt-ovn-metadata-agent can carry the
  search list.
- `dns_domain` and `dns_name` of floating IPs (extension
  `dns-domain-ports`, Designate) are not served.
- The meter `ovirt-dns` stays after the last network with DNS is deleted,
  until the provider starts again.
- A FQDN `dns_name` stays when the `dns_domain` of its network changes, and
  its records keep the old domain; Neutron refuses the FQDN only when it is
  set.

## Floating IPs on an external network without a localnet port

On an external network that is an overlay network (no physical network,
so no localnet port), the switch's ARP responder answers for a floating IP
with the MAC of the floating IP's own switch port, which is bound to no
chassis, so a client on that network does not reach the floating IP. With
a localnet port, as in real deployments, the gateway chassis answers and
the floating IP works. `provider/integration-tests/test_multiple_fixed_ips.py`
works around it with a static neighbour entry for the router gateway's MAC.
Either such networks get no ARP responder entry for the floating IP port
(its `addresses` stay empty or `unknown`), or they are documented as not
usable for floating IPs.
