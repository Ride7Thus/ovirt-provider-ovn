# Upgrading ovn-controller on oVirt hosts

This guide replaces the OVN packages of an oVirt host with a newer OVN
release while the host stays Up and its VMs keep running. Examples:
on el9 from `ovn22.09` to `ovn24.03`, on el8 from `ovn-2021` to `ovn22.12`.

The procedure was tested on 2027-01-02 with OVN central 22.09.2:

- an el8 host went from ovn-controller 21.12 to 22.12.1;
- an el9 host, which was also the gateway chassis of a router, went from
  22.09.2 to 24.03.6.

Pings every 10 ms lost no packets between two ports on the upgraded host, or
between a port on it and a port on another host.

## Upgrade the hosts before OVN central

OVN upgrades ovn-controller on every host first, and only then ovn-northd and
its databases (OVN documentation, "OVN Upgrades"). A newer ovn-controller
works with the older Southbound database. The supported jumps are:

- from an LTS release to the next LTS release, or to any release in between;
- from a non-LTS release to the next LTS release.

22.03 and 24.03 are LTS releases, so hosts on 22.09 may go to anything up to
24.03. For a longer jump, follow the fail-safe procedure of the OVN
documentation.

While central is older, ovn-controller logs warnings such as
`OVN_Southbound database lacks Mirror table (database needs upgrade?)` once
at start. They are expected and go away after central is upgraded.

## Why not `dnf upgrade` or `systemctl restart`

- **The packages do not upgrade by themselves.** Each OVN series is a
  separate package name (`ovn22.09-host`, `ovn24.03-host`). The oVirt meta
  packages `ovirt-openvswitch-ovn*` require one exact name, so `dnf upgrade`
  never moves to a new series. `dnf swap` removes the meta packages instead.
  The driver (`ovirt-provider-ovn-driver`) requires
  `ovirt-openvswitch-ovn-host`.
- **Stopping the service releases the chassis.** The unit stops
  ovn-controller with `ovn-ctl stop_controller`, which exits without
  `--restart`. So `systemctl restart`, a package update that restarts the
  service, and the removal of the old package all do the same thing: they
  delete the host's `Chassis`, `Chassis_Private` and `Encap` rows from the
  Southbound database and release its ports. The new process registers the
  chassis again, but in between other hosts drop their tunnels to it.
  In the test this lost 0.44 s of traffic between hosts. A gateway chassis
  also loses the router ports bound to it.
  `RESTART=yes` in the systemd environment does not help: `ovn-ctl` resets
  it.
- **`ovn-appctl -t ovn-controller exit --restart` keeps everything.** The
  chassis, its tunnels and the port bindings stay in the Southbound database,
  and the OpenFlow flows stay in Open vSwitch. VMs keep forwarding
  traffic while no ovn-controller runs. In the test, 10 s without
  ovn-controller lost no packets. During that time nothing on the host
  reacts to changes: new or migrated VMs, new ports and changed flows wait
  until ovn-controller runs again. The package swap below takes 2 to 8 s.

## Procedure

Run it on one host at a time, as root. Do not start or migrate VMs to the
host while it runs.

1. Download the new packages, so the swap does not wait for the network,
   and note what is installed:

       mkdir -p /root/ovn-upgrade && cd /root/ovn-upgrade
       dnf download ovn24.03 ovn24.03-host
       rpm -qa 'ovn*' > rpms-before.txt
       cp -a /etc/sysconfig/ovn /etc/sysconfig/ovn-controller .

   `/etc/sysconfig/ovn-controller` holds the TLS options that
   `vdsm-tool ovn-config` wrote. It belongs to no package and the swap
   leaves it alone; the copy is only for safety.

2. Let the new ovn-controller compute its flows before it replaces the old
   ones (the value is in milliseconds):

       ovs-vsctl set open . external_ids:ovn-ofctrl-wait-before-clear=3000

3. Swap the packages, with the old ovn-controller stopped without releasing
   the chassis:

       ovn-appctl -t ovn-controller exit --restart
       rpm -e --nodeps ovn22.09-host ovn22.09
       dnf install -y ./ovn24.03-*.rpm ./ovn24.03-host-*.rpm
       systemctl enable --now ovn-controller

   On el8 the old packages are `ovn-2021-host ovn-2021`. After
   `exit --restart` the unit is `inactive`, not `failed`, and systemd does not
   restart it. Removing the old package disables the unit, so `enable` is
   needed.

4. Check the result:

       ovn-appctl -t ovn-controller version
       ovn-appctl -t ovn-controller connection-status
       grep -E '\|(ERR|EMER)\||error parsing' /var/log/ovn/ovn-controller.log | tail

   - `connection-status` must say `connected`.
   - The log must show no errors since the start.
   - On OVN central, `ovn-sbctl find encap chassis_name=<host>` must show the
     same `_uuid` as before the swap; a new one means the chassis was
     registered again.
   - `ovn-sbctl show` lists the host's ports.

5. Clean up:

       ovs-vsctl remove open . external_ids ovn-ofctrl-wait-before-clear

   If the removal left `/etc/sysconfig/ovn.rpmsave` or
   `/etc/logrotate.d/ovn.rpmsave` and they equal the new files, delete them.

After the swap `dnf check` reports that `ovirt-openvswitch-ovn*` miss their
required `ovn22.09` packages. This is expected: `dnf upgrade` does not put
the old packages back and upgrades the rest of the host as before. The host
upgrade from oVirt Engine was not tested.

## Rollback

Repeat step 3 with the names swapped: `exit --restart`, `rpm -e --nodeps` of
the new packages, `dnf install` of the old ones (`ovn22.09 ovn22.09-host` are
still in the repository), `systemctl enable --now ovn-controller`.

## Host reinstall

The meta packages stay installed, so a reinstall from oVirt Engine has no
OVN package to install; this was not tested. As after any reinstall, check
`ovn-remote` and `ovn-encap-ip` in the `external_ids` of Open vSwitch and
run `vdsm-tool ovn-config <central IP> <host IP> <host FQDN>` if the engine
wrote other values.
