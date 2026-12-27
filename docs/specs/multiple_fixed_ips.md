# Several fixed IPs on a port

Status: implemented.

## Motivation

A port takes one entry in `fixed_ips`; a request with more is rejected
(`PortMapper._validate_common()`, "Specifying more then one fixed_ips value
is not allowed"). A VM that needs more addresses on one NIC, e.g. for
several services, a migrated host or a container runtime, can only configure
them itself. They work on the wire, since port security checks the MAC only,
but OVN does not know them:

- the dynamic allocation of OVN and the provider's own allocation (floating
  IPs, router gateways) can hand the same address to another port;
- the switch has no ARP/ND responder for them;
- a floating IP can not be associated with them, a load balancer member with
  such an address is not found on any port, and the remote group of a
  security group does not contain them.

Neutron allows several fixed IPs per port, and its clients use them:
`openstack port create --fixed-ip ... --fixed-ip ...`, several `fixed_ip`
blocks in `openstack_networking_port_v2` of Terraform, and `fixed_ip_address`
to choose the address of a floating IP.

## Goals

1. A port can have several fixed IPs, given with or without `ip_address`,
   on create and on update, with the request format and the results of
   Neutron.
2. All addresses of a port are known to OVN: reserved against other ports,
   answered by the ARP/ND responder, in the port group address sets.
3. A floating IP can be associated with any IPv4 address of a port
   (`fixed_ip_address`), one floating IP per address.
4. Any address of a port can be a load balancer member.
5. A port update that removes the address of an associated floating IP is
   refused as in Neutron, instead of leaving the NAT entry on the old
   address.
6. A port with one entry in `fixed_ips`, or none, is written to OVN as
   before.

## Neutron behavior

What the provider copies:

- `fixed_ips` is a list of `{"subnet_id", "ip_address"}`, either may be left
  out. An entry with `ip_address` takes that address, an entry without it a
  free address of the subnet. On update the list replaces the addresses of
  the port: addresses that are listed again are kept, the others are
  released, entries without `ip_address` get new addresses.
- An address given twice in one request is refused (400).
- A floating IP of a port with several IPv4 addresses needs
  `fixed_ip_address`: "Port %s has multiple fixed IPv4 addresses. Must
  provide a specific IPv4 address when assigning a floating IP" (400). An
  address that is not on the port: "Port %s does not have fixed ip %s"
  (400). `fixed_ip_address` without `port_id`: "fixed_ip_address cannot be
  specified without a port_id" (400). Each fixed IP has at most one floating
  IP per external network (409).
- A floating IP is associated with a fixed IP, not with the port as a whole:
  a port update whose `fixed_ips` no longer contain the `fixed_ip_address`
  of an associated floating IP is refused (bug 1999209, Neutron 2023.2):
  "Cannot update the fixed_ips of the port %s, because its original fixed_ip
  has been associated to a floating ip" (400). Neutron compares only the
  `ip_address` values, an entry with only `subnet_id` does not keep the
  address. Clients that change the address disassociate the floating IP
  first and associate it again afterwards; the provider does not move NAT
  entries by itself.

## OVN

A network has one subnet (one `DHCP_Options` row), so all fixed IPs of a
port are from that subnet. `Logical_Switch_Port.addresses` holds them in one
entry, in the order of the request:

| `fixed_ips` | `addresses` |
|---|---|
| none, or one entry without `ip_address` | `["MAC dynamic"]` (unchanged) |
| one entry with `ip_address` | `["MAC IP"]` (unchanged) |
| two or more entries | `["MAC IP1 IP2 ..."]` |

ovn-northd allocates at most one dynamic address per family, so with two or
more entries the provider allocates the addresses of the entries without
`ip_address` itself and writes all of them as static addresses. A port keeps
static addresses afterwards, also when an update goes back to one entry with
an address; an update to one entry without an address makes it dynamic
again, as before.

The first address is the one the VM gets by DHCP: OVN offers the first IPv4
address of the port (DHCPv6 the first IPv6 address). The VM configures the
others itself, e.g. by cloud-init.

What follows from `addresses` without changes in the provider:

- the ARP/ND responder of the switch answers for every address;
- the address sets of a port group (`@pg_ip4`, `@pg_ip6`), used for remote
  groups of security group rules, contain every address;
- `Port_Binding.mac` contains every address, so ovn-bgp-agent and the
  metadata agent, which look a port up by any of its addresses, see them.

Port security stays MAC only, as before.

## Allocation

`NeutronApiBase._allocate_ip_address()` picks addresses of floating IPs and
router gateways; ports with several entries use it too. It treats as used:

- every address of every switch port of the network: all static addresses,
  the dynamic address, the address of the router port behind a router type
  switch port;
- the gateway address of the subnet and the `exclude_ips` of the switch;
- the addresses picked earlier for the same request.

On update the addresses of the port itself that the request keeps are not in
use by another port, so they pass the check.

An address given in an entry must be a host address of the subnet and not in
use by another port. The provider holds one lock while it allocates and
commits (`address_allocation_lock`, shared with floating IPs, load balancer
VIPs and health check ports), so two requests can not pick the same address.

ovn-northd picks dynamic addresses the same way, the lowest free one, and it
does not move a dynamic address that a static address written later
collides with (checked with OVN 24.03: the colliding addresses stay). A port
created with a dynamic address just before has none yet until northd gives
it, so before allocating the provider waits, at most 5 seconds as for its
own dynamic ports, until the ports of the network that wait for a dynamic
address have one. What remains is a port created by another request whose
row has not reached the provider's IDL yet; the provider's own dynamic
ports are answered only after northd gave them their address.

## Requests

### Create and update

`PortMapper` accepts a list of dicts, each with `ip_address`, `subnet_id` or
both; the existing checks run on every entry: valid IP, `subnet_id` of the
port's network, no fixed address on a `dhcpv6-stateless` subnet. New checks:

- an address given twice: 400 "Duplicate IP address <ip> in fixed_ips";
- two or more entries on a `dhcpv6-stateless` subnet: 400, as the subnet
  gives one automatic address per port;
- two or more entries on a router type port: 400, a router port has one
  address.

On update with `fixed_ips`, every address used as `fixed_ip_address` of an
associated floating IP must be one of the `ip_address` values, or the
request is refused with the Neutron error above. The check runs before
anything is written.

### Responses

`fixed_ips` lists every address, in the order of `addresses`, each with the
subnet id. A port with a dynamic address lists its dynamic address as
before.

### Floating IPs

- `fixed_ip_address` is accepted on create and update together with
  `port_id`. Without it the port must have one IPv4 address, which is taken
  as before.
- The address is stored in the floating IP's external ids
  (`ovirt_fip_fixed_ip`); floating IPs associated before have none and use
  the first IPv4 address of the port, which was the only one they could
  have.
- The NAT entry's `logical_ip` is the chosen address; with distributed
  floating IPs `logical_port` stays the port.
- The "port already has a floating IP" check becomes per address: another
  floating IP on the same port and address is refused (409); on other
  addresses of the port it is allowed.
- An update with the same `port_id` and a different `fixed_ip_address`
  moves the NAT entry to the new address. An update with the same port and
  address whose NAT entry has another `logical_ip` rewrites it.
- `fixed_ip_address` in responses is the chosen address.

A floating IP of a load balancer VIP port is a VIP of the load balancer; VIP
ports have one address, see below.

### Load balancers

- A member address is looked up on every address of the network's ports
  (`IdlTopology.port_by_address()`), so health checks find the member's
  port whatever address of it is used.
- A user port given as `vip_port_id` must have one fixed IP (400
  otherwise): the VIP port's addresses are rewritten for the VIP
  (`docs/specs/nlb.md`).

### Router interfaces

Attaching a port with several fixed IPs to a router is refused (400): the
router port gets one address of the subnet.

## Upgrades

Existing ports have one address and are written and read as before. The
check of port updates against floating IPs is new for all ports; it refuses
only requests that left a floating IP on a released address before.

## API contract

`docs/openapi/network-v2.yaml`:

- `Port.fixed_ips`, `PortCreate.fixed_ips`, `PortUpdate.fixed_ips`: no
  `maxItems: 1`;
- `FloatingIp*.fixed_ip_address`: an IP address or null;
- the new 400 and 409 errors.

## Differences from Neutron

- A network has one subnet, so all fixed IPs are from it.
- An address in use by another port is refused with 400 as before, Neutron
  answers 409 (`IpAddressAlreadyAllocated`).
- Addresses picked by the provider are the lowest free ones, Neutron's are
  random.
- A load balancer VIP port and a router interface port have one address.

## Testing

Unit tests (`object.__new__(NeutronApi)`, MagicMock `idl`/`ovn_north`/
`tx_manager`):

- `PortMapper`: several entries accepted, duplicates and invalid entries
  refused; `row2rest` lists every address;
- create and update with two and three entries, with and without
  `ip_address`: the `addresses` written, the allocation skipping used,
  excluded, gateway and already picked addresses, own kept addresses on
  update;
- one entry with and without an address: the same commands as before;
- `dhcpv6-stateless` and router ports refused;
- a port update that drops the address of a floating IP refused, one that
  keeps it allowed;
- floating IPs: `fixed_ip_address` required with several IPv4 addresses,
  wrong address refused, without `port_id` refused, two floating IPs on two
  addresses of one port, the same address refused, moving to another address
  of the same port, a stale NAT entry rewritten on re-association,
  `fixed_ip_address` read back, legacy floating IPs without the external id;
- `port_by_address()` finding a second address;
- the OpenAPI contract cases for the new attributes and errors.

Integration tests:

- `test_multiple_fixed_ips.py`: a port with two given addresses and one
  picked by the provider, in the API and in `Logical_Switch_Port.addresses`;
  the ARP responder answering for each and a neighbour reaching each; a
  floating IP on the second address with its NAT entry and traffic through
  it to a server listening on that address only; the refused port update;
  moving the floating IP to another address of the port. The client on the
  external network gets a static neighbour entry for the floating IP: on an
  external network without a localnet port the switch's ARP responder
  answers with the MAC of the unbound floating IP port (`BACKLOG.md`).
- `test_openstack_cli.py`: `port create` with three `--fixed-ip`, one
  without an address; `port set`/`port unset --fixed-ip`, where unset
  needs `subnet=` as well, since openstackclient removes only an entry
  equal to the one the port shows; a duplicate address refused;
  `floating ip create`/`set --fixed-ip-address`, required with several
  addresses; the port update that drops the address of a floating IP
  refused.
- `test_terraform.py`: a port with two given addresses and one picked by
  the provider, and a floating IP associated with the second address; the
  second stage adds an address and moves the floating IP to the first one,
  with an empty plan after every apply. `all_fixed_ips` after the change is
  read from the state: the output keeps the planned value until the next
  refresh.

## Not in scope

- Several subnets per network, and so IPv4 and IPv6 addresses on one port.
- Allowed address pairs.
- Moving the NAT entry of a floating IP when the port's address changes:
  refused as in Neutron.
