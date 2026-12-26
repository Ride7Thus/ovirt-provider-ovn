# Compatibility with ovn-bgp-agent

[ovn-bgp-agent](https://opendev.org/openstack/ovn-bgp-agent) runs on the
chassis and announces over BGP (through FRR) the addresses OVN serves
there: router gateways, floating IPs, VMs on provider networks and, if
enabled, tenant subnets behind routers. It was written for Neutron ML2/OVN
and reads the OVN databases only, so it can work with this provider as far
as the provider writes what it reads.

This document records what the agent reads, what the provider writes, what
was changed for the agent and what is left. It was checked against
ovn-bgp-agent master `b7ee527` (2026-12-09) and OVN 24.03.

## Drivers

The agent has four drivers (`[DEFAULT] driver`):

| Driver | Reads | Status with the provider |
|---|---|---|
| `ovn_bgp_driver` (the default) | Southbound DB: `Port_Binding`, `Chassis`, `Datapath_Binding` | supported with `ovn-gateway-nat-addresses=true`, see below |
| `nb_ovn_bgp_driver` | Northbound DB, Neutron's `external_ids` keys and names | not supported |
| `ovn_evpn_driver`, `ovn_stretched_l2_bgp_driver` | `neutron_bgpvpn:*` keys | not supported |

## Southbound driver (`ovn_bgp_driver`)

It works on the topology that ovn-northd and ovn-controller write, and
reads almost no `external_ids`.

| What is announced | Status | How the agent finds it |
|---|---|---|
| Router gateway address | works | The chassisredirect port `cr-lrp-<X>` bound to the chassis; `<X>` is the switch port on the external network. The provider names router ports `lrp-<switch port id>`, so `<X>` is that switch port. Needs gateway chassis (`ovn-gateway-chassis`) and an external network with a physical network that the chassis maps in `ovn-bridge-mappings`. |
| Floating IPs | works with `ovn-gateway-nat-addresses=true` | `Port_Binding.nat_addresses` of the gateway's switch port, entries `"<MAC> <IP>... is_chassis_resident(\"cr-lrp-<X>\")"`. ovn-northd lists the NAT addresses there only when the switch port has `options:nat-addresses=router`; without it the list holds the gateway address only. |
| Tenant subnets (`expose_tenant_networks`) | works for router ports named `lrp-` | The router's patch ports `lrp-*` with their address in `mac`. |
| VMs on a provider network | not announced if their address is dynamic | The address is read from `Port_Binding.mac`, where OVN copies the switch port's `addresses` as they are: `"<MAC> dynamic"` for a port created without `fixed_ips`. The agent takes `dynamic` as the address and fails on it in `netaddr` (`AddrFormatError`). |
| Single VM addresses on tenant networks (`advertisement_method_tenant_networks=host`) | not announced if dynamic | same |
| Octavia load balancers | not supported | The agent looks for `ovn-lb-vip-<id>` ports by `neutron:port_name`; the provider's load balancers have no such ports. |

### `ovn-gateway-nat-addresses`

`[NETWORK] ovn-gateway-nat-addresses` (default `false`) gives the switch
port of every router gateway `options:nat-addresses=router`:

- new gateways get it in the transaction that creates them
  (`_connect_port_to_router()`);
- existing gateways get it once after startup
  (`NeutronApi.sync_gateway_nat_addresses()`, run by
  `neutron/startup_sync.py` under the lock of the modifying requests).

Besides the agent, the option makes ovn-controller send gratuitous ARPs for
the SNAT and floating IP addresses from the active gateway chassis, so
upstream routers learn the new location after a failover at once instead
of when their ARP entries expire. Neutron sets it on every gateway. It is
off by default because it changes what existing installations send on the
external networks.

Turning it off again does not remove the option from existing ports, as the
provider can not tell its own settings from an administrator's; remove it
with `ovn-nbctl remove logical_switch_port <port> options nat-addresses`.

### Router ports with the legacy name prefix

Router ports created by versions before 1.3.0 are named `lrp<id>` instead
of `lrp-<id>`. The agent skips such interface ports (their subnets are not
announced), and for such a gateway port its southbound driver fails with
`IndexError` in `get_provider_datapath_from_cr_lrp()` on the chassisredirect
port `cr-lrp<id>`.

This breaks more than that router: the exception aborts the agent's whole
periodic sync, on every run. Addresses exposed before stay announced, but
after a restart of the agent only the ones the sync reached before the
failure are announced again, and nothing the sync would withdraw is
withdrawn. On the test bed, one legacy gateway left the gateway of another
router and a VM on the provider network unannounced after a restart.

The provider logs a warning for every such port at startup
(`NeutronApi.list_legacy_router_ports()`). To fix a router, remove the
interface or gateway and add it again: new ports get the `lrp-` prefix.
Before running ovn-bgp-agent, no such gateway may be left.

### Verification

On the oVirt test bed: OVN central 22.09 in containers, a chassis with
ovn-controller 22.09.2 (Rocky Linux 8, kernel 4.18 with VRF), FRR 7.5.1 and
ovn-bgp-agent master `b7ee527` there (southbound driver, underlay exposing,
`expose_tenant_networks`), an FRR 9.1 BGP peer on another host, and the
provider from the tree with that chassis in `ovn-gateway-chassis`. A router
with a gateway on a flat external network mapped to `br-ex`, an interface,
a floating IP; the peer's BGP table:

| Step | Announced to the peer |
|---|---|
| option off | the gateway address only; `nat_addresses` holds no floating IP |
| option on, provider restarted | the startup sync sets `nat-addresses=router` on the existing gateway, the floating IP is announced |
| a floating IP added | announced at once |
| a second router created | its gateway port has the option from the start, its address is announced |
| a VM port on the external network with a fixed IP, bound to the chassis | announced |
| the same without `fixed_ips` (`"<MAC> dynamic"` in `Port_Binding.mac`) | not announced; the agent logs `Invalid IP to create a rule for port on the provider network: dynamic` on every sync |
| a router with the gateway port `lrp<id>`, made with `ovn-nbctl` | `IndexError` in every sync and event; after a restart of the agent two of five addresses are missing; the provider logs the warning at startup |
| the legacy router removed | the next sync announces everything again |
| a floating IP deleted | withdrawn at once |

Against OVN 24.03 (in containers, without the agent's data path), the
agent's southbound queries give the same: `nat_addresses` with the floating
IPs only with the option, the interface `lrp-<id>` taken as a tenant subnet,
`IndexError` for `cr-lrp<id>`.

The agent needs `eventlet` besides its `requirements.txt` (oslo.service
backend).

## Northbound driver (`nb_ovn_bgp_driver`)

Not supported. It relies on what Neutron writes:

- `external_ids` keys on switch ports (`neutron:network_name`,
  `neutron:cidrs`, `neutron:device_owner`, `neutron:device_id`,
  `neutron:port_fip`, `neutron:host_id`), on router ports
  (`neutron:network_name`, `neutron:router_name`), on NAT entries
  (`neutron:fip_network_id`) and on load balancers (`neutron:vip`,
  `neutron:vip_port_id`, `lr_ref`). The provider writes `ovirt_*` keys only;
  without `neutron:network_name` on the gateway's router port, not even the
  gateway address is announced.
- Names: the network of a floating IP is looked up as the switch named
  `neutron-<neutron:fip_network_id>`, routers as `neutron-<id>`. The
  provider names switches `ovirt-<name>-<uuid4>` and routers by their API
  name.
- `NB_Global.external_ids:neutron:fip-distributed`: without it the agent
  assumes distributed floating IPs and looks for `neutron:port_fip`; the
  provider's floating IPs are centralized.
- Centralized floating IPs need `NAT.gateway_port`, which the CMS sets (OVN
  23.09 or later); the provider does not.
- Switch port addresses are read from `addresses`, so dynamic addresses
  are taken as the IP `dynamic`.
- `Logical_Router_Port.status:hosting-chassis`, written by recent
  ovn-northd versions only.

Supporting it means writing Neutron's keys next to the provider's, naming
new switches and routers `neutron-<id>` (which changes names oVirt may
show and needs a migration for existing ones), setting `NAT.gateway_port`
and the `NB_Global` flag, and static port addresses. That needs its own
spec and decisions on naming; it is listed in `BACKLOG.md`.

## Plan

Writing an own BGP agent is not planned. Announcing `/32` routes through
FRR is the small part; the large one is bringing the traffic that arrives
on the chassis into OVN (ip rules, a routing table and proxy ARP for
`br-ex`, OVS flows rewriting MACs, VLANs, IPv6), which ovn-bgp-agent does
and the test bed showed working with the provider. The work goes in this
order; each step is a change of its own with its own tests, and steps 1–3
are opt-in like `ovn-gateway-nat-addresses`.

1. **Migrate router ports with the legacy names.** Rename `lrp<id>` to
   `lrp-<id>`, with the `router-port` option of the peer switch port and
   the names of its `Gateway_Chassis` rows, one transaction per router. The
   rename makes ovn-northd recreate the port bindings, so the router's
   traffic stops briefly: it runs on request (a tool like
   `ovn_metadata_sync.py`, or an option for the startup sync), not on every
   start. Afterwards the startup warning lists nothing. Until then, no
   legacy gateway may be left where ovn-bgp-agent runs.
2. **Static port addresses instead of `dynamic`.** Write the address OVN
   allocated into `addresses` (`"<MAC> <IP>"`), for new ports after the
   transaction that creates them commits (as the response already reads
   `dynamic_addresses`) and for existing ports in the startup sync. Then
   `Port_Binding.mac` carries the IP, and the agent (and the northbound
   driver later) announce VMs on provider networks. The allocation must
   stay what it is: northd skips static addresses when it allocates, the
   subnet's DHCP options are unchanged.
3. **Package ovn-bgp-agent for the hosts.** A container image (the el8
   hosts have python 3.6, the agent needs 3.9 or later) with the agent and
   `eventlet`, host network, privileged, with `/var/run/openvswitch` and the
   ovn-controller certificates (`/etc/pki/vdsm/ovn`) mounted, a systemd
   unit and a configuration template; FRR from the distribution on the
   host. Checks that the test bed did not cover: traffic from the BGP peer
   to a floating IP through a real uplink, failover between gateway chassis
   with the agent on each, VLAN provider networks, and coexistence with the
   bridges vdsm manages. Upstream patches: tolerate a `cr-lrp` port without
   the dash instead of aborting the sync, and list `eventlet` in the
   requirements.
4. **A spec for the dynamic routing of OVN (25.03 or later).** OVN 25.03
   added dynamic routing to the northbound schema: with options on a
   logical router and its ports, ovn-controller exports the router's routes
   (NAT addresses, load balancer VIPs, connected subnets) into a Linux VRF
   on the chassis where the port is active, and FRR announces them from
   there, without an agent. The provider would only set those options. The
   spec has to check the options and their behavior against the OVN 25.03
   documentation, decide how the provider detects the support (the NB
   schema version or the presence of the options), and how it is enabled
   (an option of the provider, per router through the API, or both). It
   only applies when central and the chassis run OVN 25.03 or later; the
   test bed and the el8/el9 hosts run 22.09 to 24.03, so steps 1–3 stay
   needed until then.
