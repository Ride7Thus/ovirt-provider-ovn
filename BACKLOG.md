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

## Updating a security group without a name fails with 500

`PUT /v2.0/security-groups/{id}` with a body that has no `name`, for example
`{"security_group": {"description": "x"}}`, passes validation
(`SecurityGroupMapper._optional_update_data` allows leaving `name` out), and
then `SecurityGroupMapper.rest2row()` reads `rest_sec_group_data['name']`
and raises `KeyError`, answered with 500.

To fix: use `.get()` in `rest2row()` and keep the current name when none is
given, then make `name` optional in `SecurityGroupUpdate` in
`docs/openapi/network-v2.yaml`.

## Router gateway with a null address fails with 500

`ExternalGatewayInfo.external_fixed_ips[].ip_address` and `subnet_id` are
nullable (`type: [string, 'null']`) in `docs/openapi/network-v2.yaml`, and
`RouterMapper.validate_add_rest_input()` only checks that both keys are
present, not that they have a value. So
`{"external_gateway_info": {"network_id": ..., "external_fixed_ips":
[{"subnet_id": ..., "ip_address": null}]}}` on `POST /v2.0/routers` or
`PUT /v2.0/routers/{id}` passes validation, and then
`RouterGatewaysApi._reserve_network_ip()` concatenates the exclude list
with `None` and raises `TypeError`, answered with 500. With a null
`subnet_id`, `_validate_create_routing_lsp_by_subnet()` is called with
`None` as well. Clients such as the oVirt UI plugin have to compute a free
address themselves.

To fix, either:

- Reject a null `ip_address`/`subnet_id` with 400 in
  `validate_add_rest_input()` and make both non-nullable strings in
  `ExternalGatewayInfo` of `network-v2.yaml` (the response schema can keep
  them nullable if the provider never returns null there); or
- Allocate the next free address of the subnet when `ip_address` is null
  (and take the network's only subnet when `subnet_id` is null), as Neutron
  does, and document it in the contract.

## remove_router_interface by subnet_id answers 500

`PUT /v2.0/routers/{id}/remove_router_interface` with `{"subnet_id": ...}`
removes the interface and then fails with 500 "Object of type UUID is not
JSON serializable". `_delete_router_interface_by_subnet()` in
`provider/neutron/api/router_interfaces.py` sets `deleted_lsp_id` to
`get_lsp(lrp=lrp).uuid` (the OVSDB row uuid, a `UUID` object) and returns it
as `port_id`; the port id is the LSP name, as `_delete_router_interface_by_port()`
returns. Clients see a failure although the change was made.

To fix: keep `lsp.name` (a string) in `deleted_lsp_id`, compare
`lsp_id == lr_gw_port` with the name as well, and add a test that serializes
the result of a removal by subnet.

## A security group rule with remote_ip_prefix needs an explicit ethertype

`POST /v2.0/security-group-rules` with `remote_ip_prefix` but without
`ethertype` fails with 400 "Conflicting value ethertype None for CIDR ...".
`docs/openapi/network-v2.yaml` documents `ethertype` as optional with the
default `IPv4`, and the rule is stored with `IPv4` when there is no prefix;
the default is applied after the prefix is compared.

To fix: apply the `IPv4` default before validating `remote_ip_prefix`, or
make `ethertype` required together with `remote_ip_prefix` in the contract.

## The gateway's default route is listed in routes and replaced by PUT

With an external gateway the provider adds a default route (`0.0.0.0/0` via
the gateway subnet's gateway) as a static route of the logical router. It is
returned in `routes`, and `PUT /v2.0/routers/{id}` with `routes` replaces the
static routes with the given list (`ip_utils.diff_routes()`), so a client
that sends only "its" routes removes the router's default route. The check
that a default route and a gateway do not go together only runs when the
same request carries `external_gateway_info`. None of this is in
`network-v2.yaml`.

To fix, either keep the gateway's route out of `routes` and out of the
diff, or document in the contract that it is listed and must be sent back.

## Security group rule descriptions are lost

A rule created with a `description` comes back with `description: null` from
create, show and list. `get_acl_external_ids()` in `provider/ovndb/acls.py`
stores it in the ACL's `external_ids` under
`SecurityGroupRuleMapper.REST_SEC_GROUP_RULE_DESCRIPTION` (`description`),
while the mapper reads `OVN_SEC_GROUP_RULE_DESCRIPTION`
(`ovirt_rule_description`). The unit tests mock both sides, so they agree
with each other but not with OVN.

To fix: store under `OVN_SEC_GROUP_RULE_DESCRIPTION`, read the old
`description` key as a fallback for existing ACLs, and add an integration test
that reads a description back.

## Router requests without the envelope fail with 500

`POST /v2.0/routers` and `PUT /v2.0/routers/{id}` read `content['router']`
directly (`provider/handlers/neutron_routes/routers.py`), so a body without
the `router` key or invalid JSON is answered with 500 instead of 400. The
other resources use `get_entity()`, which answers 400.

To fix: use `get_entity(content, 'router')`.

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
