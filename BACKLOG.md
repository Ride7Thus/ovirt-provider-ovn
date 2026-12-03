# Backlog

## OpenStack CLI compatibility

`provider/integration-tests/test_openstack_cli.py` runs the OpenStack CLI
(python-openstackclient 10.x, python-octaviaclient 3.x) against the provider.
These differences from Neutron are marked `xfail(strict=True)` there; fixing
one makes its test pass, and the mark has to be removed.

- **No `default` security group.** Neutron has one per project; the provider
  creates `Default` (capital D, its id is the name) only with the first port
  that has port security, so `--security-group default` and
  `--remote-group default` fail with "No SecurityGroup found". Renaming it
  touches existing setups (oVirt, port groups in OVN NB): decide how to alias
  `default` first.
- **`admin_state_up` of a port is "enabled and bound".** The mapper reports
  `up and enabled`, so a new port shows `admin_state_up: false` until a chassis
  binds it. In Neutron it is the administrative setting; the bound state is
  `status`.
- **Ports have no `status`** (`ACTIVE`/`DOWN` in Neutron); the CLI shows
  `None`. Together with the previous item: `status` from `up`,
  `admin_state_up` from `enabled`. Check the UI plugin and oVirt Engine, which
  read `admin_state_up`, before changing it.
- **`port list --fixed-ip ip-address=X`** is not filtered: the CLI sends
  `fixed_ips=ip_address=X` (openstacksdk 4.x even sends the list as
  `['ip_address=X']`), which the generic filter does not understand.
- **`description` of networks** (and of ports and routers) is not stored:
  `network set --description` answers 200 and `show` returns `null`.

Refused by design, with a reason the CLI shows, and covered by the tests:
subnets with `--no-dhcp` (a subnet of this provider is its OVN DHCP options)
and pool algorithms other than `SOURCE_IP_PORT` (as in ovn-octavia-provider:
OVN load balancers have no other).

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
