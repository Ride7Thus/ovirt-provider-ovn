# Python 3.12 dependencies for el8 and el9

ovirt-provider-ovn runs on Python 3.12 on every supported distribution.
el10 ships Python 3.12 as `python3` with all the libraries the provider
needs. el8 and el9 have Python 3.12 in AppStream (`python3.12`,
`python3.12-requests`), but not the OVSDB stack, so this directory builds
it:

| Package                  | Version | Why this version                         |
|--------------------------|---------|------------------------------------------|
| python3.12-ovsdbapp      | 2.11.0  | Same as python3-ovsdbapp on el10         |
| python3.12-ovs           | 3.5.4   | Same 3.5 series as python3-openvswitch3.5 on el10 |
| python3.12-netaddr       | 1.3.0   | Same as el10                             |
| python3.12-pbr           | 7.0.3   | Same as el10                             |
| python3.12-fixtures      | 4.2.2   | el10 has 4.3.2, which needs hatchling, not packaged for python3.12 on el8/el9 |
| python3.12-sortedcontainers | 2.4.0 | Same as el10                            |

All of them are noarch. `python3.12-ovs` is built without its `ovs._json`
C extension, which links to libopenvswitch. The library then parses JSON
with the standard library, which is slower on very large OVN databases.

The provider RPM requires these packages on el8 and el9, see
`provider_python` in `ovirt-provider-ovn.spec.in`. The driver keeps running
on the system python3, inside vdsm.

## Building

As root on an el8 or el9 host or container:

```
packaging/python3.12/build.sh exported-deps
```

It builds the packages in dependency order, installs each before building
the next, and leaves the RPMs, the SRPMs and the dnf repository metadata in
`exported-deps`. The `python3.12 deps` workflow does the same in CI and
caches the result until a file in this directory changes.

To install the provider from that repository:

```
dnf install --repofrompath=python312-deps,exported-deps \
    --setopt=python312-deps.gpgcheck=0 ovirt-provider-ovn
```

## Updating a package

Change `Version` in its spec, reset `Release` to 1 and add a `%changelog`
entry. CI rebuilds all of them and runs the unit tests on the result.
