# Backlog

## Renaming a router loses it until the provider restarts

`PUT /v2.0/routers/{id}` with a new `name` renames the logical router in OVN
and answers 404 "Router <id> does not exist". From then on the router is
missing from `GET /v2.0/routers`, and `GET /v2.0/routers/{id}` answers 404,
until the provider restarts; `GET /v2.0/routers/<new name>` finds it. The
404 of the PUT itself comes from `RouterGatewaysApi._sync_router_snat()` ->
`OvnNorth.get_lr()` -> `idl.lookup(Logical_Router, <id>)`, which no longer
finds the row by uuid, falls back to `row_by_value(name=<id>)` and raises
`RowNotFound`. Seen on 7f13f070 and 17b8ec90 (ovsdbapp 2.x from pip, OVN
24.03), reproduced with the e2e-real setup of the UI plugin.

To fix: find out why the IDL row disappears after the name update (the
update command of `update_router()`), and add an integration test that
renames a router and reads it back by id and in the list.

## A router's status is wrong

`RouterMapper.row2rest()` sets `status` with `if row.enabled`, but
`Logical_Router.enabled` is an OVSDB optional, i.e. a list: a disabled router
(`[False]`) is reported `ACTIVE`, a router created without the column (`[]`,
enabled) `INACTIVE`. `admin_state_up` already does it right
(`row.enabled[0] if row.enabled else True`).

To fix: derive `status` from that same value.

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
