# Names of VMs in the native DNS of OVN

Status: implemented in the provider, see "Implementation"; the engine side
is done separately. Decided on 2027-01-01: DNS is off by default and
enabled per network, see "Nothing changes without `dns_domain`"; on
2027-01-02: a provider option enables it for the installation, see
question 1, and the other questions, see "Questions". What is left is in
`BACKLOG.md`.

## Motivation

VMs of an OVN network reach each other by address only. The provider gives
them the DNS servers of the subnet (`dns_nameservers`), and these servers do
not know the VMs unless somebody maintains the records.

OVN can answer itself. A row of the NB table `DNS` holds names and
addresses, `Logical_Switch.dns_records` refers to it, and ovn-controller on
the host of the VM answers the queries for these names. All other queries go
on to the DNS server the guest asked. No DNS server has to be installed, and
the names work while the engine and the provider are down.

The table exists since OVN 2.8 (2017). Later versions added options:

| Option | Since | What it does |
|---|---|---|
| `ovn-owned` | 24.03 | a query for a known name without an address of the asked type (AAAA of an IPv4-only VM) is refused at once instead of going to the real server |
| `ttl` | after 26.09, not released on 2027-01-01 | the TTL of the answers; without it always 3600 seconds |

## What was checked

2027-01-01, one host with OVS 3.5 in userspace, two VMs on a switch, a DNS
server behind a router, `dig` in a VM.

| Query | 22.09.0-31 | 24.03.8 | 26.09.0 |
|---|---|---|---|
| A by full and by short name, PTR, without EDNS or with | **with EDNS the answer is malformed**; A without EDNS works | works | works |
| a name OVN does not know, also of the same domain | real server | real server | real server |
| AAAA of a name that has only an A record | real server | real server; refused with `ovn-owned` | same as 24.03 |
| any query over TCP | real server | real server | real server |
| real server down | known names work | same | same |
| server address that does not exist, in another subnet, or the router | answered | answered | answered |
| server address that does not exist, in the same subnet | no answer: ARP fails | same | same |
| egress UDP of the VM dropped by an ACL | no answer | same | same |
| new record usable after | 66 ms | 22 ms | 86 ms |

One client got about 1800 answers per second on 26.09, median 0.2 ms. The
queries are handled by ovn-controller, not by the datapath, so this is a
limit of the whole host.

**The malformed answer.** ovn-controller of 22.09.0-31, the version in the
repositories of oVirt 4.5.7, counts the additional record of the query as
the answer. glibc resolves the name by default and does not with `options
edns0`. systemd-resolved sends EDNS, so its guests are expected to fail; that
was not tried. OVN ignores the additional records since commit `b7fe2c8b1b`
(February 2024). The version on the hosts matters, not the one of OVN
central. 22.12.0-34 has the same error; ovn-controller 21.12 of el8 hosts was
not tested.

**Minimum: EL9 hosts with ovn-controller 24.03.** The newest OVN for EL8 in
the CentOS NFV SIG repositories is 22.12, so an EL8 host can not get the fix.
On EL9, `ovn24.03-host` replaces the `ovn22.09-host` that oVirt installs
(`docs/ovn-controller-upgrade.md`). Checked on 2027-01-02 on the two hosts of
the oVirt stand, OVN central 22.09.2, with netns ports and the NB rows this
provider writes (DNS row, DHCP `domain_name`, a fair meter in the `Copp` of
the switch):

| | EL8, 22.12.1 (`ovn22.12` 22.12.0-34) | EL9, 24.03.6 (`ovn24.03` 24.03.5-14) |
|---|---|---|
| A by any case, PTR, without EDNS | answered | answered |
| A with EDNS | the query's OPT record is copied in front of the answer | correct |
| AAAA of an IPv4-only name, an unknown name | real server | real server |
| DHCP `domain_name` | given | given |
| fair meter of 10 or 50 queries per second | 500 of 500 queries in a second answered, meter counters 0 | same |

**The meter does not limit on these hosts.** The `dns_lookup` flow carries
`controller_meter`, the OpenFlow flow has `controller(...,pause,meter_id=1)`,
and `ovs-ofctl meter-features` shows meter support on both hosts: Open vSwitch
2.15.8 with kernel 4.18 on EL8, and 2.17.9 with kernel 5.14 on EL9. Yet no
query was dropped and the meter stayed at zero packets. Whether a newer Open
vSwitch applies a meter to a `controller` action with `pause` was not
checked.

**Guests with musl (Alpine) do not resolve IPv4-only names.** The AAAA query
of a name that has only an A record goes to the real server, which answers
NXDOMAIN for a name it does not know. musl sends A and AAAA together and
takes NXDOMAIN on either as "no such name", so `ping web.<domain>` in Alpine
fails with "bad address" while the A query is answered. glibc and
systemd-resolved use the A answer. Seen on 2027-01-02 on the EL9 host of the
oVirt stand (ovn-controller 24.03.6, OVN central 22.09, so no `ovn-owned`),
where CoreDNS and systemd-resolved resolved the same names, with EDNS and
over TCP. `ovn-owned` does not help either: it answers REFUSED, and musl,
by its source (`res_msend.c`), ignores REFUSED and waits for its timeout
(not tried). Only ovn-controller could fix this, by answering an empty
NOERROR for a known name without a record of the asked type. Until then,
guests with musl need a resolver in between that does so, for example
CoreDNS with an empty answer for AAAA in the domain of the network (what
ovirt-k8s-service does in its clusters), or IPv6 addresses for the names.

## Proposal

The API is the one of Neutron (extension `dns-integration`), so clients and
Terraform know it:

- a network has `dns_domain`, a port has `dns_name` and the read-only
  `dns_assignment`;
- a port gets records when its network has a `dns_domain` and the port a
  `dns_name`: the short name, the full name and PTR, for all fixed IPs;
- one `DNS` row per network, marked in `external_ids`; rows of others are
  never touched;
- `ovn-owned` is set when the NB schema has the column `options`.

**Nothing changes without `dns_domain`.** Other projects depend on this API.
Existing networks and ports get no rows, existing fields and errors stay,
the new fields are only added to the responses.

**The administrator enables it, the owner of a network turns it on.** A
provider option, off by default (`[NETWORK] ovn-dns-enabled`), says that
OVN on all hosts answers correctly. While it is off,
everything stays as before the update: the provider ignores `dns_domain` and
`dns_name` as it ignores every unknown attribute today, so a client that
already sends them sees no change, and `dns-integration` is not listed in
`/extensions`. When it is on, `dns_domain` of a network turns DNS on for that
network; a UI shows this as a switch with the domain, only when the
extension is listed. Whoever creates a network does not know the versions on
the hosts, the administrator does; and with the switch per network, DNS can
be used on the networks of updated clusters before all are updated.

### Where the name comes from

The engine sends the name of the NIC (`nic1`) and the id of the vNIC, never
the name of the VM. Three sources are possible:

| Source | For whom | Price |
|---|---|---|
| the client sets `dns_name` | Terraform, Kubernetes and other API clients | nothing more to do |
| the engine sends the name of the VM as `dns_name` | coVirt Engine | a change in its backend, only when the provider lists the extension |
| the provider asks the REST API of the engine for the VM of the vNIC | classic oVirt | a service account, and the provider depends on the engine |

The first two are proposed. The third can be added if classic oVirt needs it.

A port update of the engine must not reset a `dns_name` that a client set.

### Names of load balancers

A load balancer has no DNS name of its own. The Octavia API has no such
attribute, and Neutron names a VIP through its port. The provider does the
same: the name of a load balancer is the `dns_name` of its VIP port, and the
records are built like those of any other port (short name, full name, PTR
to the VIP address). This is a workaround, because a client needs a second
request. Two ways work:

1. Create the load balancer, then name its VIP port:

   ```
   POST /v2.0/lbaas/loadbalancers   {"loadbalancer": {"vip_subnet_id": ...}}
   PUT  /v2.0/ports/{vip_port_id}    {"port": {"dns_name": "web"}}
   ```

   The provider creates the VIP port (`device_owner: Octavia`). A PUT of that
   port accepts `dns_name`, and `name` and the other attributes that do not
   move the VIP. A change of its `fixed_ips` or MAC is refused with 409
   ("The addresses of port … are used by a load balancer and can not be
   changed"). Deleting the load balancer deletes the port, and with it the
   records of the name.
2. Create a port with the name, then the load balancer on it:

   ```
   POST /v2.0/ports                 {"port": {"network_id": ..., "dns_name": "web"}}
   POST /v2.0/lbaas/loadbalancers   {"loadbalancer": {"vip_port_id": ...}}
   ```

   The port must have one fixed IP. It stays the client's: deleting the load
   balancer gives it back with its name, so the name keeps answering until
   the port is deleted or renamed.

The name is answered only to the VMs of the network of the VIP, like every
name here (the DNS row belongs to that logical switch). A floating IP on the
VIP gets no name. ovirt-k8s-service names the VIPs of its load balancers the
first way; the UI does it in its create wizard and in Edit of a load
balancer. `TestClientContracts` in `provider/tests/test_dns.py` pins the
PUT of a VIP port with a name.

## Questions

All decided on 2027-01-02, except where marked as open.

1. Hosts with an ovn-controller that has the error. Enabling the feature there
   breaks names for some guests and looks like a random failure. Decided on
   2027-01-02: the provider option above; the provider does not try to find
   such hosts. ovn-controller does not write its version to the SB database
   (`Chassis.other_config` of the stand hosts has only feature flags), and
   guessing it from the flags fails when the fix is backported. The UI tells
   next to the switch that the hosts of the network need an ovn-controller
   with the fix. The documented minimum is EL9 hosts with ovn-controller
   24.03; EL8 hosts can not get it.
2. Several ports of a network with the same name. The engine keeps VM names
   unique, but a VM with two NICs in one network gives both ports its name,
   and API clients may set any `dns_name`. Neutron does not refuse it for
   its internal DNS (a 409 for a duplicate comes from Designate). Decided:
   not refused; the name answers with the addresses of all ports that have
   it, and it stays while one of them is left. Open, to check in the engine:
   whether VM names are unique regardless of case (DNS ignores it), and
   whether they are unique in the installation or only in a data center,
   while one OVN network may serve clusters of several data centers.
3. Networks joined by a router, linked routers included. Decided: records of
   the own network only, as ML2/OVN does (its ovn-controller looks up the
   records of the switch of the asking port). Names across a router can come
   later as an option.
4. TTL 3600: after a change of its address a VM can be unreachable by name
   for up to an hour for clients that cache. ML2/OVN has the same limit.
   Decided: documented. glibc without nscd does not cache; systemd-resolved
   does. When an OVN with `options:ttl` is released, a provider option sets
   it, with a short default (about 60 seconds): the answers are local and
   cheap.
5. The domain as the search list of the guests. ML2/OVN sends the domain in
   the DHCP option `domain_name`; that the `dns_domain` of the network was
   not used there was a bug (Red Hat bug 2036034), closed as fixed.
   Decided: on a network with `dns_domain`, the subnets get `domain_name`
   (DHCPv4) and `domain_search` (DHCPv6), unless the user set these options;
   networks without `dns_domain` stay as they are. Open: whether the network
   data of ovirt-ovn-metadata-agent can carry the search list.
6. Names that are not valid in DNS (`my_vm (copy)`). Decided: the provider
   validates `dns_name` as Neutron does (`validate_dns_name` of
   neutron-lib: labels of RFC 1123, a top-level label not all digits, a
   full name ending with the domain of the network) and answers 400. It
   never renames. The engine turns the VM name into a valid one (lower
   case, `-` for other characters) or sends none.
7. Load on ovn-controller when one VM floods it with queries. Decided: a
   network with DNS gets a meter for `dns` in the `Copp` of its switch, on
   by default; OVN 22.09.2 accepts the protocol `dns` there (checked with
   `ovn-nbctl copp-add`). The rate is set after a load test.

## Implementation

`provider/neutron/dns.py` holds the contract (validation, names, records),
`provider/neutron/api/dns.py` (`DnsApi.sync_dns()`) the NB rows. Options in
`[NETWORK]`:

- `ovn-dns-enabled` (default `false`). While it is off nothing below is
  written, the attributes are neither shown nor read, and
  `dns-integration` is not in `/extensions`.
- `ovn-dns-meter-rate` (default `1000`, `0` for no limit): the queries per
  second a host takes from the VMs of one network.

**Keys.** `dns_domain` is `Logical_Switch.external_ids:ovirt_dns_domain`,
`dns_name` is `Logical_Switch_Port.external_ids:ovirt_dns_name`, both in
lower case and written only when given (`''` or `null` removes them). The
rows the provider writes carry `ovirt_device_owner=ovirt:dns` and
`ovirt_network_id`; it changes and removes only rows with them.

**Per network with a `dns_domain`**, after every request that changes the
domain, a `dns_name`, the addresses of a named port or the subnet:

- one `DNS` row in `Logical_Switch.dns_records`: the short and the full
  name of each oVirt port with a `dns_name` and addresses, and PTR records;
  names and keys without the final period, as OVN matches them;
  `options:ovn-owned=true` where the NB schema has the column;
- the domain in the DHCP options of the subnet (`domain_name` for IPv4,
  `domain_search` for IPv6), marked with
  `DHCP_Options.external_ids:ovirt_dns_domain`; an option there without the
  mark was set by someone else and stays;
- a `Copp` row (`Logical_Switch.copp`, name `ovirt-dns-<network id>`) with
  `meters:dns=ovirt-dns`, and one `Meter` `ovirt-dns` for all networks:
  `pktps`, a drop band with the rate, `fair=true`, so that each network has
  its own instance of the rate on a host. A switch that already has a Copp
  row of someone else keeps it and gets no meter (logged). With a rate of 0
  there is no Copp row.

A network without a domain has none of these; removing the domain removes
them. Deleting the network removes its `DNS` and `Copp` rows, which are root
tables and would outlive the switch.

**Startup** (`startup_sync.py`, `sync_dns_all()`): with the option on, every
network is brought to this state, which applies a changed rate and restores
the rows after the option was off; with it off, the provider's rows, DHCP
options and the meter are removed and the keys are kept. Rows of deleted
networks are removed in both cases.

**Validation** as neutron-lib (question 6), 400 with its messages. A
`dns_name` that is a FQDN must end with the `dns_domain` of the network when
it is set; a network without a domain takes any valid name.
`dns_assignment` is computed as in Neutron: `host-<address>` without a name,
`openstacklocal.` without a domain.

## Checks

Done on 2027-01-02:

- Unit tests (`provider/tests/test_dns.py`), the contract in
  `docs/openapi/network-v2.yaml` with its cases in
  `test_openapi_contract.py`.
- OpenStack CLI (`TestDns` in `test_openstack_cli.py`, run when the
  provider lists the extension; the integration environment turns the
  option on).
- Live, OVN 22.09.2 central with the provider from the tree: NB and SB rows
  for create, rename, shared name, changed addresses, changed and removed
  domain, deleted port, subnet and network; `put_dhcp_opts` with
  `domain_name = "example.org"`; the `dns_lookup` flow with
  `controller_meter=ovirt-dns`; restarts with a changed rate, a rate of 0,
  the option off and on again. A request without the new attributes leaves
  the NB as it was.

Not done:

- Guests with glibc, systemd-resolved, musl and Windows on every OVN version
  that hosts may have; a load test for the rate.
- The Terraform test runs with the option on in CI but does not set the
  attributes.
- The projects that use the provider pass their own tests with it.
