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
