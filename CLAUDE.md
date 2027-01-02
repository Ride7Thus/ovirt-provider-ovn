# ovirt-provider-ovn

An OpenStack Networking (Neutron v2), Identity (Keystone v2 tokens) and Load
Balancer (Octavia v2) API for oVirt, implemented on the OVN Northbound DB
through `ovsdbapp`. oVirt Engine uses it as an external network provider; the
`driver/` part runs on the hypervisors (vdsm hooks, ovn-controller setup).
This repository is a fork of oVirt's; `README.adoc` documents the
configuration, `docs/specs/` the designs, `docs/openapi/` the API contracts,
`BACKLOG.md` the known open work.

The functionality added since 1.2.37 is independent volunteer work of the
ovirt-provider-ovn contributors, not of Red Hat or the oVirt project (see
"About this fork" in `README.adoc`). Copyright headers:
- a new file: `# Copyright <year> the ovirt-provider-ovn contributors`;
- a change to a file with a Red Hat notice: keep that line and add
  `# Copyright <year> the ovirt-provider-ovn contributors` after it, once.

Never put Red Hat in the header of a new file.

## Layout

| Path | What |
|---|---|
| `provider/ovirt_provider_ovn.py` | entry point: Keystone `:35357`, Neutron `:9696`, Octavia `octavia-port` (`:9876`) HTTP servers |
| `provider/handlers/` | HTTP handlers; routes are registered with `@rest(METHOD, PATH, ...)` in `neutron_routes/` and `lbaas_routes/` |
| `provider/neutron/neutron_api.py` | `NeutronApi`, composed of the per-resource mixins in `neutron/api/` (they call each other through it, hence `# pylint: disable=no-member` there) |
| `provider/neutron/mappers/` | REST <-> OVN rows; decorators `validate_add`/`validate_update`, `map_from_rest` (takes the bare body, no `{"network": ...}` envelope), `map_to_rest` |
| `provider/ovndb/` | NB access: `ovn_north.py` (`OvnNorth`), ACLs, load balancer rendering (`lb_render.py`, `lb_commands.py`) |
| `provider/ovn_connection.py` | the IDL connection, `execute()` (maps ovsdbapp errors to 400/404), `OvnTransactionManager` |
| `provider/auth/plugins/` | auth: `ovirt` (engine SSO: by user name, role or group) and `static_token` |
| `provider/neutron/metadata.py`, `neutron/api/metadata.py` | NB side of the OVN metadata service (`docs/specs/metadata.md`) |
| `provider/tests/` | unit tests; `provider/integration-tests/` run against containers (Ansible `openstack.cloud`) |
| `automation/` | CI scripts, `check_openapi.py`, test containers |

## How the code works

- Each API request opens one transaction (`with self.tx_manager.transaction() as tx: tx.add(cmd)`), see `docs/specs/tx_behavior.md`. Some older paths still `execute()` commands directly.
- Reads come from the IDL cache. Changes made in a transaction are visible only after it commits, so logic that must see them (e.g. `sync_metadata()`) runs after the commit and must be idempotent.
- Errors: raise `BadRequestError` (400), `ElementNotFoundError` (404), `ConflictError` (409) from `handlers/base_handler.py`; any other exception becomes 500.
- A port is an oVirt port when its `external_ids` has `ovirt_nic_name`; other LSPs (router, localnet, floating IP, load balancer health check, metadata ports) must not be usable through the port API.
- Router names are deliberately not indexed in the IDL (`ovn_connection.UNINDEXED_COLUMNS`): python-ovs loses rows whose indexed column this IDL changes.
- `external_ids` keys read by other components are contracts, e.g. the metadata port keys read by ovirt-ovn-metadata-agent. Do not rename them.

## Tests and checks

Nothing is installed on the host: no pip, no virtualenv. Everything runs in containers.

- CI image (amd64): `automation/run_tests_in_container.sh` runs `make check unittest` in `quay.io/ovirt/ovirt-provider-ovn-tests:almalinux-9` (`IMAGE_TAG`); `CONTAINER_CMD=docker`, `CONTAINER_ARGS="--platform linux/amd64"` as needed.
- On an arm64 machine, build a throwaway image from `python:3.12` with `ovsdbapp==2.10.0 netaddr requests pytest mock requests-mock black flake8 pylint openapi-spec-validator pyyaml`, mount the tree and run `python -m pytest provider/tests` with `PYTHONPATH=provider`.
- Before a commit, all of these must pass:
  - `black -l 79 -S --check provider driver`
  - `flake8 provider driver`
  - `PYTHONPATH=provider pylint --errors-only provider driver`
  - `PYTHONPATH=provider python automation/check_openapi.py`
  - the unit tests, including `provider/tests/test_openapi_contract.py`, which needs `jsonschema` and `pyyaml` (the `openapi` tox env runs it; without them it is skipped)
  
  CI runs the unit tests on AlmaLinux 8, 9 and 10, the EL versions the RPMs are built for, and the integration tests once, in the AlmaLinux 9 containers. Containers (the test images of `automation/containers/`, the ghcr image of the root `Dockerfile`) are on EL9 only, AlmaLinux 9.
- Unit test style for new logic: build the API with `object.__new__(NeutronApi)` and `MagicMock` `idl`/`ovn_north`/`tx_manager` (see `tests/test_router_gateway.py`, `tests/test_metadata.py`), and assert on the commands added to the transaction. A new test must fail without the change.
- The unit tests pass with ovsdbapp 2.x and 3.x. A test that mocks an ovsdbapp command class compares only the arguments the provider passes, because ovsdbapp adds optional ones (3.x added `tier` to `PgAclDelCommand`).
- The `integration-tests` tox env does not use Ansible Galaxy, which was down for hours on 2026-12-26: `openvswitch.openvswitch` is installed from its GitHub tag (its `galaxy.yml` there says `2.3.0-dev`), the other collections (`openstack.cloud`, `community.general`, `ansible.utils`) come with the `ansible` pip package.
- OpenStack CLI compatibility: `provider/integration-tests/test_openstack_cli.py` (python-openstackclient and python-octaviaclient through the Keystone v2 catalog; `OS_CLIENT_CONFIG_FILE` points it at another cloud). A known difference from Neutron is marked `xfail(strict=True)` and listed in `BACKLOG.md`; refused by design, with a reason the CLI shows: subnets with `--no-dhcp` (a subnet is its OVN DHCP options) and pool algorithms other than `SOURCE_IP_PORT`. Locally it runs from a `python:3.12` container with the two clients and pytest, on the docker network of the OVN and provider containers, with the catalog host resolvable there (`[PROVIDER] provider-host`).
- Terraform/OpenTofu compatibility: `provider/integration-tests/test_terraform.py` applies a configuration with every resource type through terraform-provider-openstack, changes all of them, reads them through data sources, imports them and destroys them; after every apply the plan must have no resource changes. It uses `TF_BINARY` or `tofu`/`terraform` from PATH (CI installs OpenTofu) and `OS_AUTH_URL`; without a binary it is skipped. Locally it runs from a `python:3.12` image with the `tofu` binary (from `ghcr.io/opentofu/opentofu:minimal`) and the provider in a `tofu providers mirror`, configured as a `filesystem_mirror` in `~/.tofurc`. Member `weight` is 0 or 1 by design.
- Live checks: OVN central containers with the provider running from the tree; NB/SB state checked with `ovn-nbctl`/`ovn-sbctl`. Clean up test networks afterwards.

## Conventions

- Code, comments, docs, commit messages and PR descriptions are in English.
- Do not add `#` comments. A file that needs explanation gets it in its header (module docstring); functions get docstrings. Functional directives (`# pylint: disable=...`, `# noqa`) stay. Check `git diff origin/master -U0 | grep '^+.*#'` before a PR.
- A change to the API updates its contract in `docs/openapi/`: `check_openapi.py` compares paths and methods with the served routes, and `test_openapi_contract.py` validates the mappers' responses, the accepted request attributes and the error bodies against the schemas. A new response field or request attribute gets a case there. A new option goes into `README.adoc` and the sample `provider/ovirt-provider-ovn.conf`. A new feature gets a spec in `docs/specs/`. Problems found but not fixed go into `BACKLOG.md`.
- Defaults must not change the behavior of existing installations after an update. New behavior is opt-in (e.g. `ovirt-admin-role-scope=system`, networks without `ovn_metadata_enabled` are off).
- Commits: imperative subject; the body explains why and how the change was verified. Attribution trailers as configured.

## Git workflow

- One branch per change from an up-to-date `master`, a PR to `master`, merge commits.
- Avoid stacked PRs. A PR based on another branch that is merged after its base was merged never reaches `master`; that happened with #8 and had to be redone as #11. If stacking is unavoidable, retarget it to `master` before merging.

## Releases

1. In a `release/<version>` branch, set `VERSION` in the `Makefile` and add a `%changelog` entry to `ovirt-provider-ovn.spec.in` (`* <date> <name> <<email>> - <version>-1`); commit as `build: ovirt-provider-ovn-<version>-1`, PR, merge.
2. Tag the merge commit on `master` with `<version>` (or `<version>-<n>` for release `n`) and push the tag. `build.yml` takes the RPM release from the tag; untagged builds get a `.<timestamp>.git<hash>` suffix.
3. For a tag, `build.yml` (job `release`) creates the GitHub release with the RPMs of the AlmaLinux el8/el9/el10 builds, the python3.12 dependency RPMs, the tarball and `SHA256SUMS` (`automation/collect_release_assets.sh`); a rerun replaces the files. `image.yml` pushes `ghcr.io/<owner>/ovirt-provider-ovn:<tag>` (AlmaLinux 9, the provider on python3.12) and `:latest`, and `:master` for each push to master; pull requests only build the image. A new ghcr package may start private: make it public once in its package settings.
4. `publish-rpms` (COPR) runs only in the `oVirt` organization.
