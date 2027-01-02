# Service proxy of a network: the provider side

The VMs of an oVirt Kubernetes Service (oVKS) cluster have to reach oVKS
whatever their security groups, routers and floating IPs allow: the user
owns those and can close any of them. The way is an address in the VM's own
network, the service proxy, where ovirt-ovn-metadata-agent forwards one TCP
port on the hypervisor to oVKS:

```
VM -> service proxy IP:port (localport of the network) -> agent on the host -> oVKS
```

The provider creates the Northbound side described here: the network flag,
the service proxy port and the ACL that keeps it reachable. The agent binds
the port and forwards the TCP port; oVKS reads the address and the port from
the network. Code: `provider/neutron/service_proxy.py` (the contract) and
`provider/neutron/api/service_proxy.py` (`ServiceProxyApi`). The contract was
agreed with oVKS and ovirt-ovn-metadata-agent on 2027-01-02.

It is built like the metadata port (`docs/specs/metadata.md`), independent of
it: a network can have either, both or none.

## Network flag

| | |
|---|---|
| API | `ovn_service_proxy_enabled` (boolean) of a network, in `GET`, `POST` and `PUT /v2.0/networks` |
| Read-only | `ovn_service_proxy_ip` (the address) and `ovn_service_proxy_port` (the TCP port); both `null` while the network has no service proxy port |
| Storage | `Logical_Switch.external_ids:ovn_service_proxy_enabled` = `True` / `False`, written only when a request gives the flag |
| Networks without the key | off |

There is no default option: only a client that knows the flag turns it on,
and networks of other clients get no new key, port or ACL.

A network with a physical network can not have it, as with metadata:
`POST` with the flag and `provider:physical_network`, or a `PUT` that leaves
the flag on (given or current) together with a physical network, answers
400. A network without an IPv4 subnet keeps the flag, has no port and no
ACL, and both read-only values are `null`; they appear with the subnet. oVKS
refuses such a network.

## Service proxy port

One per network. It exists while the flag is on, the network has an IPv4
subnet and no physical network.

| Column | Value |
|---|---|
| `name` | `ovnsvc-<network id>` |
| `type` | `localport` |
| `addresses` | `["<MAC> <IP>"]` |
| `external_ids:ovirt_device_owner` | `ovirt:service-proxy` |
| `external_ids:ovirt_network_id` | the network id |
| `external_ids:ovirt_service_proxy_cidrs` | `<IP>/<prefix>` |
| `external_ids:ovirt_service_proxy_port` | the TCP port |
| `external_ids:ovirt_mtu` | the network MTU (`mtu` of the network, else `dhcp-mtu`) |

ovn-northd copies `external_ids` to `Port_Binding.external_ids`, where the
agent reads them. **The key names, the owner value and the port name prefix
are the contract with the agent and oVKS: keep them stable.**

- **MAC**: `02:` and the first 5 bytes of the SHA-1 of
  `service-proxy:<network id>`: stable, and other than the MAC of the
  metadata port, which hashes the bare network id.
- **IP**: chosen as the IP of the metadata port (the first free host address,
  never the gateway or the first host address, no `exclude_ips`), and never
  the IP of the metadata port. Once set, it is kept while it stays a host
  address of the subnet other than the gateway. No free address: 409.
- **DHCP** is not changed: the address is in the subnet, so the VMs need no
  route to it, and starting other VMs of the network is not affected.
- Like the metadata port, it is not an oVirt port: not in
  `GET /v2.0/ports`; `GET`, `PUT`, `DELETE /v2.0/ports/<it>`, adding it to a
  router and using it as a load balancer VIP port answer 404; it does not
  block the deletion of the network.

## ACL

One ACL in `Logical_Switch.acls` of the network, not in a port group:

| Column | Value |
|---|---|
| `direction` | `from-lport` |
| `priority` | `1100`, above the security groups (allow `1001`, drop `1000`) |
| `match` | `ip4.dst == <IP> && tcp.dst == <TCP port>` |
| `action` | `allow-related` |
| `external_ids` | `ovirt_device_owner=ovirt:service-proxy`, `ovirt_network_id=<network id>` |

The provider finds it by `ovirt_device_owner` and never touches other ACLs
of the switch. The security group API reads port groups only, so the ACL is
not shown there and can not be deleted through it.

oVKS checked the rule on OVN 22.09.2 with real traffic (2027-01-02): with a
drop at 1000 in both directions on the port group of the VM, TCP to the
service proxy opens and the replies pass; without the rule it is closed.
Another port of the same IP, VM to VM and a new connection from the service
proxy port to the VM stay closed. Two localports with their own rules in one
network work at the same time.

**Connection tracking.** `allow-related` is a stateful ACL. On a switch that
had no stateful ACL yet, i.e. a network none of whose ports is in a security
group, ovn-northd then sends all IP traffic of the switch through conntrack.
Traffic that was allowed stays allowed; it is what every network with a
security group already does.

## TCP port

`[NETWORK] ovn-service-proxy-port`, `9443` by default, one for all networks.
At startup the provider brings the ports and ACLs of all networks that have
the flag, a port or an ACL in line with it
(`NeutronApi.sync_service_proxies()` in `neutron/startup_sync.py`).

Running cluster nodes keep the TCP port they were created with, so changing
the option cuts existing oVKS clusters off their service; change it only
without clusters.

## When it changes

`ServiceProxyApi.sync_service_proxy(network_id)` reads the network, its
subnet, the service proxy port and ACL and writes only the difference, in
one transaction. It is idempotent; the operations below call it after their
own changes are committed and after `sync_metadata()`, so each of the two
ports sees the address of the other.

| Operation | Effect |
|---|---|
| Create a network | nothing yet: there is no subnet |
| Update a network | flag on: port and ACL; off: both removed; MTU: `ovirt_mtu`; a repeated `PUT` writes nothing |
| Delete a network | port and ACL go with the logical switch |
| Create a subnet | port and ACL, before the network's ports switch to dynamic addresses |
| Update a subnet | the port IP and the ACL move only when the new gateway is the port IP |
| Delete a subnet | port and ACL removed |
| IPv6 subnet | nothing: IPv4 only |
| Provider start | the TCP port of the configuration |

## Testing

Unit tests: `provider/tests/test_service_proxy.py`, the contract in
`test_openapi_contract.py`.

2027-01-02, OVN 22.09.2 (NB, SB and ovn-northd of
`quay.io/ovirt/ovirt-provider-ovn:centos-9`, the version of the stand), the
provider from the branch:

- a network with the flag and metadata: `null`s before the subnet; with
  `10.50.0.0/24` the metadata port got `.2`, the service proxy port `.3`
  with the columns above, a new VM port `.4`; the ACL became the
  `ls_in_acl` flows at priority 2100 in SB;
- the port is not in `GET /v2.0/ports`, `DELETE` answers 404; a repeated
  `PUT` with the flag left NB unchanged;
- a network created without the flag has no key; turning it on in a network
  without security groups added the conntrack flow of `ls_in_pre_acl`
  (none before); turning it off removed the port and the ACL;
- an IPv6-only network with the flag: no port, no ACL, `null`; with a
  physical network: 400;
- a restart with `ovn-service-proxy-port=8443` rewrote the port and the ACL
  of the enabled network and logged it; the API showed `8443`;
- deleting the subnet removed the port and the ACL.

## Not done

- **IPv6.**
- **A tool for existing networks** like `ovn_metadata_sync.py`: the flag is
  set through the API, and the startup sync handles the configuration.
