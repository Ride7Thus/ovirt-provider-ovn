# Backlog

## admin_state_up=false is ignored on port create and update

`PUT /v2.0/ports/<id>` with `admin_state_up: false` answers 200 but does not
disable the port: `Logical_Switch_Port.enabled` stays as it was. Seen on the
oVirt test stand (1.2.38 and 1.3.0 alike).

Cause: `PortsApi._update_port_values()` (`provider/neutron/api/ports.py`)
adds the column with `.add(ROW_LSP_ENABLED, is_enabled, is_enabled)`; the
third argument is the condition, so `False` is never written. `POST` goes
through the same function.

To fix: write the column when `is_enabled is not None`. Before that, check
what oVirt Engine sends as `admin_state_up` (e.g. for unplugged vNICs): today
`false` has no effect, after the fix it stops the traffic of the port, so
the fix changes the behavior of existing setups.

## The provider ignores SIGTERM in a container

`podman stop` (and `systemctl stop` of a podman unit) waits the full 10 s
timeout and then kills the provider with SIGKILL. Seen on the oVirt test
stand with the image of the root `Dockerfile`.

Cause, in `provider/ovirt_provider_ovn.py` `main()`:

- In the container the provider runs as PID 1. The kernel does not apply
  the default action of a signal to PID 1, and Python installs no SIGTERM
  handler, so SIGTERM is ignored. On a host under systemd the process is not
  PID 1 and the default action kills it, which is why the RPM service stops.
- `kill_handler(signal, frame)` is only registered with `atexit`, which
  calls it without arguments: a `TypeError` at exit, and it never runs on a
  signal.
- `main()` returns right after starting the servers; the `serve_forever`
  threads are not daemons and keep the process alive, so there is no main
  thread left to stop them.

To fix:

- Install a SIGTERM (and SIGINT) handler with `signal.signal()` that shuts
  the HTTP servers down and closes the OVN connection, and keep the main
  thread waiting for it (e.g. `threading.Event`), instead of `atexit`.
- Optionally `--init`/`tini` in the container as a safety net; the handler
  is still needed for a clean shutdown.
- Test: `podman stop` returns within a second and the log shows the
  shutdown messages.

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
