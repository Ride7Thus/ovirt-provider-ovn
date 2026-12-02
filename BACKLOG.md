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

## OpenAPI check does not cover bodies

`automation/check_openapi.py` only compares paths and methods with the
served routes. Validating the mappers' output (`row2rest()`) and the
accepted input against the schemas in `docs/openapi/` would catch a mapper
change that forgets the contract.

## Network load balancer (Octavia v2 API): what is left

The Octavia v2 API is served on `[PROVIDER] octavia-port` (design and
behavior in `docs/specs/nlb.md`). Missing:

- Integration tests in `provider/integration-tests/` with the Ansible
  `openstack.cloud.lb_*` modules and traffic through the data plane. So far
  it was tested by hand against OVN 24.03 only.
- A run against the OVN versions shipped for el8 and el9.
- `SOURCE_IP` (`selection_fields=ip_src`), `allowed_cidrs` (an ACL on the
  VIP), SCTP and IPv6 health monitors, pagination of list requests.

## Tokens of the WebAdmin session are rejected (`unauthorized_client`)

The OVN UI plugin (ovirt-provider-ovn-ui) passes the WebAdmin SSO token
(`api.ssoToken()`) as `X-Auth-Token`. Every request then fails with
`Error during SSO authentication unauthorized_client`, in all three ovirt
auth plugins.

Cause: `sso.get_token_info()` calls `/sso/oauth/token-info` with the
provider's client id and secret. The engine SSO
(`OAuthTokenInfoServlet` -> `SsoService.getSsoSession(request, clientId,
token, true)`) rejects the request when the token belongs to another client:
the WebAdmin token belongs to `ovirt-engine-core`. Only tokens that the
provider got itself (`POST /tokens`, password grant) pass. The profile list
(`public-authz-search` scope) is not affected: it skips that check.

The engine REST API accepts the WebAdmin token (scope `ovirt-app-api`,
granted by `SsoPostLoginServlet`), because the engine validates it with its
own client. So the provider can identify the user through the REST API when
`token-info` answers `unauthorized_client`:

- `GET {engine}/api` with `Authorization: Bearer <token>`: 200 means the
  token is active (401 -> `Unauthorized`), `authenticated_user` gives the
  user id.
- `GET /api/users/{id}`: `user_name` (`<login>@<authz>`), `domain_entry_id`.
- `AuthorizationByUserName`: map the authn profile of
  `ovirt-admin-user-name` to the authz name with the profile list (as
  `extract_authz_name()` does) and compare with `user_name`.
- `AuthorizationByRole`: `/api/users/{id}/roles`, as now via `follow_link()`.
- `AuthorizationByGroup`: `/api/users/{id}/groups`.

Keep `token-info` as the first try: the engine (as an external network
provider client) and other clients use tokens from `POST /tokens`.

## OVN metadata service (for ovirt-ovn-metadata-agent)

`ovirt-ovn-metadata-agent` is a new host service. It serves EC2/OpenStack
compatible metadata at `169.254.169.254` to VMs on networks of this
provider (design: `PLAN.md` in the `ovirt-ovn-metadata-agent`
repository). It follows the neutron OVN metadata design
(`neutron/agent/ovn/extensions/metadata/`): one `localport` per network, a
namespace with haproxy on every chassis that hosts VMs of the network, and
a DHCP route to the metadata port. The agent reads only the OVN SB and the
local OVS database, so the provider has to create the NB side.

Network flag:

- New option `[METADATA] ovn-metadata-enabled-default=false` in
  `ovirt-provider-ovn.conf`: the default for new networks.
- Per-network flag `ovn_metadata_enabled` in `Logical_Switch.external_ids`,
  set through the network API like `port_security_enabled`
  (`NetworkMapper`).
- Not allowed on external networks (`provider:physical_network`, with a
  `localnet` port): answer 400.

Metadata port, one per network. It exists while the flag is on and the
network has an IPv4 subnet with DHCP:

- LSP `ovnmeta-<network id>`, `type=localport`,
  `addresses="<MAC> <IP>"`. `169.254.169.254` is not needed in `addresses`:
  VMs reach it through the port IP.
- `external_ids`: `ovirt_device_owner=ovirt:metadata`,
  `ovirt_network_id=<network id>`, `ovirt_metadata_cidrs="<IP>/<prefix>"`
  (space separated, ready for more than one subnet), `ovirt_mtu` (network
  MTU). ovn-northd copies them to `Port_Binding.external_ids`, where the
  agent reads them (checked on OVN 21.12). The key names are the contract
  with the agent: keep them stable.
- The IP comes from the subnet. The provider uses OVN dynamic addressing
  (`other_config:subnet`), so add the IP to `other_config:exclude_ips`
  (merge with an existing value) and keep it there on subnet updates.
- `_is_port_address_value_static()` (`provider/neutron/api/ports.py`) must
  treat `localport` as static, otherwise `add_subnet()` and
  `delete_subnet()` rewrite the port addresses.
- The port has no `ovirt_nic_name`, so `_is_port_ovirt_controlled()`
  already hides it from `GET /v2.0/ports`. Also refuse to update or delete
  it through the API.
- Lifecycle: create it with the subnet or when the flag is turned on;
  update it when the subnet CIDR changes; delete it with the subnet, with
  the network, or when the flag is turned off.

DHCP, as neutron does it in `_get_ovn_dhcpv4_opts()`:

- In the subnet `DHCP_Options.options` (`get_subnet_options()` in
  `provider/neutron/api/subnets.py`):
  `classless_static_route={169.254.169.254/32,<meta-ip>, 0.0.0.0/0,<gateway>}`.
  Without a gateway, only the first pair. With option 121 the client
  ignores option 3 (RFC 3442), so the default route must be in it.
- `host_routes` is not supported now (always `[]`). If it is added, put
  those routes between the metadata route and the default route.

Not needed:

- ACLs. The default security group allows all egress
  (`create_default_allow_egress_acls()`), and neutron adds no metadata ACL
  either. Document that a custom security group needs egress to
  `169.254.169.254/32` tcp/80.
- A static route on the router. neutron does not add one. Optional, only
  for VMs with static addresses that do not get option 121.

Also:

- A tool that turns the flag on for existing networks (creates the ports
  and DHCP routes, idempotent).
- Unit tests in `provider/tests`, the API in `docs/openapi/`, a spec in
  `docs/specs/metadata.md`.
- No change needed for VM port addresses. With dynamic addressing,
  `Port_Binding.mac` of a VM port holds `"<MAC> dynamic"` (checked on OVN
  21.12), so the IP is not in SB. The agent resolves the IP to a MAC from the
  neighbor table of the metadata namespace and finds the port by MAC. The
  metadata port itself must keep a static `"<MAC> <IP>"`.
