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

## A router interface is added in several transactions

`add_router_interface()` (`provider/neutron/api/router_interfaces.py`)
does not use the request transaction. It commits one step at a time:

1. the switch port, created, or an existing one taken;
2. the switch port pointed to the router (`options:router-port`);
3. the subnet's gateway router;
4. the `Logical_Router_Port`;
5. SNAT and the load balancers.

As a result:

- A request that fails after step 1 leaves part of the interface behind,
  the problem the request transaction fixed for ports.
- Other requests see the switch port without its router port. Reading
  ports tolerates that (`_get_router_port_of()` in `ports.py`; found by
  `test_terraform.py`, which listed ports while another network's interface
  was being added). Other readers of router ports may not.

To fix: build all the steps in the request transaction. The switch port's
name is generated before the commit, so the LRP name is known in advance.

## Network load balancer (Octavia v2 API): what is left

The Octavia v2 API is served on `[PROVIDER] octavia-port` (design and
behavior in `docs/specs/nlb.md`). Missing:

- Integration tests in `provider/integration-tests/` with the Ansible
  `openstack.cloud.lb_*` modules and traffic through the data plane. So far
  it was tested by hand against OVN 24.03 only.
- A run against the OVN versions shipped for el8 and el9.
- `SOURCE_IP` (`selection_fields=ip_src`), `allowed_cidrs` (an ACL on the
  VIP), SCTP and IPv6 health monitors, pagination of list requests.
