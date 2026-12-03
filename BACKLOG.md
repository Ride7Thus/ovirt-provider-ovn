# Backlog

## A failed request still commits its OVN transaction

`POST /v2.0/ports` with a static IP that is already taken answers 400 "The
ip X specified is already in use on network N" but still creates the port:
an LSP with the name and no address stays on the network, is listed by
`GET /v2.0/ports`, and the network can not be removed any more ("Unable to
delete network N. Ports exist for the network") until the stray port is
deleted. Found by the UI plugin's `make e2e-real` on 1.3.0.

It became easy to hit with the metadata service: the address of the
metadata port is not in the API (the port is left out of `GET /ports`), so a
client can not tell that it is taken, and every request for it leaves a
stray port. Before, a client could avoid the error by checking the addresses
of the listed ports.

Cause:

- `OvnTransactionManager.transaction()` (`provider/ovn_connection.py`)
  calls `self._tx.commit()` in `finally`, so the transaction is committed
  also when the `with` block raises.
- `PortsApi.add_port()` (`provider/neutron/api/ports.py`) adds the LSP to the
  transaction (`_create_port()`), and only then
  `get_update_port_addr_command()` -> `_get_port_addesses_suffix()` ->
  `validate.ip_available_in_network()` raises `RestDataError`. The commit in
  `finally` writes the LSP anyway.
- The same pattern in `update_port()`: a PUT with a taken IP answers 400 but
  the other changes of the request (name, `admin_state_up`, `device_id`,
  ...) are committed.
- Every `with self.tx_manager.transaction()` block can do this when it
  raises after adding commands: `floating_ips.py` (3), `load_balancers.py`
  (4), `metadata.py` (1), `networks.py` (3), `ports.py` (3),
  `router_gateways.py` (1), `security_groups.py` (2). Not checked one by one.

Reproduce:

1. A network with an IPv4 subnet and `ovn_metadata_enabled: true`; its
   metadata port gets the first free host address after the gateway, e.g.
   `.2` of a /24 with the gateway `.1`.
2. `POST /v2.0/ports` with `fixed_ips: [{ip_address: <that address>}]`:
   400.
3. `GET /v2.0/ports?network_id=<network>`: a port without an address is
   there. `DELETE /v2.0/networks/<network>`: 400 "Ports exist for the
   network".

To fix:

- Commit only when the block finishes without an exception; on an exception
  drop the transaction (do not commit, reset `self._tx`) and re-raise.
- Mind nested use: the inner `with` reuses `self._tx`, commits it and resets
  it at its own exit, so the outer block continues in a new transaction.
  Keep one commit at the outermost exit, or make nesting an error.
- Tests: `add_port` and `update_port` with a taken static IP leave no LSP and
  no changed columns; a unit test of `transaction()` that an exception in the
  block commits nothing.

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
