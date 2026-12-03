# OVN metadata service: the provider side

`ovirt-ovn-metadata-agent` is a host service that serves EC2/OpenStack
compatible metadata at `169.254.169.254` to the VMs on networks of this
provider. It follows the neutron OVN metadata design
(`neutron/agent/ovn/extensions/metadata/`): one `localport` per network,
a namespace with haproxy on every chassis that hosts VMs of the network, and a
DHCP route to the metadata port.

The agent reads only the OVN Southbound DB and the local OVS DB. The provider
creates the Northbound side described here: the network flag, the metadata
port and the DHCP route. Code: `provider/neutron/metadata.py` (the contract)
and `provider/neutron/api/metadata.py` (`MetadataApi`).

## Network flag

| | |
|---|---|
| API | `ovn_metadata_enabled` (boolean) of a network, in `GET`, `POST` and `PUT /v2.0/networks` |
| Storage | `Logical_Switch.external_ids:ovn_metadata_enabled` = `True` / `False` |
| Default for new networks | `[METADATA] ovn-metadata-enabled-default`, `false` by default |
| Networks without the key | off: networks created before the flag existed keep working as before |

A network with a physical network (`provider:physical_network`, a `localnet`
port) can not have the service: its VMs are on a physical segment where the
namespaces of the agent do not exist.

- `POST` with `ovn_metadata_enabled: true` and a physical network: 400.
- `POST` with a physical network and no flag: the flag is `false`, whatever the
  default.
- `PUT` that leaves the flag on (given or current) together with a physical
  network: 400. A `PUT` replaces the physical network, so a `PUT` without
  `provider:physical_network` makes the network internal again.

## Metadata port

One per network. It exists while the flag is on, the network has an IPv4
subnet and no physical network.

| Column | Value |
|---|---|
| `name` | `ovnmeta-<network id>` |
| `type` | `localport` |
| `addresses` | `["<MAC> <IP>"]` |
| `external_ids:ovirt_device_owner` | `ovirt:metadata` |
| `external_ids:ovirt_network_id` | the network id |
| `external_ids:ovirt_metadata_cidrs` | `<IP>/<prefix>`; space separated, ready for more subnets (the provider allows one per network) |
| `external_ids:ovirt_mtu` | the network MTU (`mtu` of the network, else `dhcp-mtu`) |

ovn-northd copies `external_ids` to `Port_Binding.external_ids`, where the
agent reads them (checked on OVN 21.12, 22.09 and 24.03). **The key names and
the port name prefix are the contract with the agent: keep them stable.**

- **MAC**: `02:` and the first 5 bytes of the SHA-1 of the network id. Stable,
  so a recreated port keeps it.
- **IP**: the first free host address of the subnet. Not free: the gateway, the
  first host address (OVN's dynamic addressing always keeps it; a static
  address on it makes ovn-northd log `Duplicate IP set`; not applied to /30 and
  smaller), the addresses of the network's ports (static and dynamic), the
  addresses of its router ports, the network's `exclude_ips`. Once set, the IP
  is kept while it stays a host address of the subnet other than the gateway.
  No free address: 409.
- **No `exclude_ips`.** OVN's dynamic addressing skips the static addresses of
  all ports of a switch, a `localport` too. Checked on OVN 22.09 and 24.03: with
  the metadata port at `.2`, VM ports got `.3`, `.4`; after a northd restart
  (IPAM rebuilt) the next one got `.5`; a freed `.3` was given out again, `.2`
  never. Keeping the IP out of `exclude_ips` leaves that user-visible option
  untouched.
- **A race with ovn-northd.** The provider picks the IP from the addresses it
  sees. If northd gives the same address to a new VM port between that read
  and the commit, northd moves the VM port to another dynamic address once it
  sees the static one (checked on OVN 22.09). No duplicate remains, but such a
  VM gets a new address on its next DHCP renewal. When a subnet is created, the
  metadata port is created before the existing ports switch to dynamic
  addresses, so this can not happen there.
- `169.254.169.254` is not in `addresses`: VMs reach it through the port IP
  (the DHCP route), and the agent's namespace answers on both.

The port is not an oVirt port (it has no `ovirt_nic_name`), so it is not in
`GET /v2.0/ports`; `GET`, `PUT`, `DELETE /v2.0/ports/<it>`, adding it to a
router and using it as a load balancer VIP port answer 404. Load balancer
members never resolve to it. `add_subnet`/`delete_subnet` do not rewrite its
addresses (`localport` counts as static).

## DHCP

In the subnet's `DHCP_Options.options`, as neutron's `_get_ovn_dhcpv4_opts()`:

```
classless_static_route={169.254.169.254/32,<meta IP>,0.0.0.0/0,<gateway>}
```

Without a gateway, only the first pair. A client that gets option 121 ignores
option 3 (RFC 3442), so the default route has to be in it. The provider does
not support `host_routes`; if it does one day, they go between the two pairs.

## When it changes

`MetadataApi.sync_metadata(network_id)` reads the network, its subnet and its
metadata port and writes only the difference, in one transaction. It is
idempotent; the operations below call it after their own changes are
committed.

| Operation | Effect |
|---|---|
| Create a network | nothing yet: there is no subnet |
| Update a network | flag on: port and route; off: both removed; MTU: `ovirt_mtu`; physical network added: both removed (with the flag on this is a 400) |
| Delete a network | the port goes with the logical switch, the route with the subnet; the port does not count as a port that blocks the delete |
| Create a subnet | port and route, **before** the network's ports switch to dynamic addresses, so ovn-northd sees the static address first |
| Update a subnet | the route follows the gateway; the port IP moves only when the new gateway is the port IP |
| Delete a subnet | port removed |
| IPv6 subnet | nothing: the service is IPv4 only for now |

## Existing networks

`ovn_metadata_sync.py`, installed with the provider, uses the provider
configuration:

```
python3 /usr/share/ovirt-provider-ovn/ovn_metadata_sync.py --enable
python3 /usr/share/ovirt-provider-ovn/ovn_metadata_sync.py --disable --network <id>
python3 /usr/share/ovirt-provider-ovn/ovn_metadata_sync.py
```

`--enable`/`--disable` set the flag, without them it only syncs. Without
`--network` it handles all networks and `--enable` skips those with a
physical network; a network named with `--network` that can not be enabled is
an error (exit code 1). It prints the state of every network.

## Not done

- **ACLs.** The default security group allows all egress
  (`create_default_allow_egress_acls()`), and neutron adds no metadata ACL
  either. A custom security group must allow egress to `169.254.169.254/32`
  tcp/80.
- **A static route on the router** to the metadata IP. neutron does not add
  one; it would only help VMs with static addresses that do not take option
  121.
- **IPv6** (`fe80::a9fe:a9fe`).
