#!/bin/bash -ex
#
# Install what the unit tests need on an EL host or container, using the
# interpreter and ovsdbapp version the RPM gets on that distribution.
#
#   el9/el10: distribution python3 + python3-ovsdbapp from the oVirt COPR
#   el8:      platform python3 (3.6) + ovsdbapp 1.15 from PyPI, the version
#             the CentOS OpenStack Yoga SIG shipped for el8, as the COPR
#             no longer builds el8 packages.

# shellcheck disable=SC1091
. /etc/os-release
EL_MAJOR=${VERSION_ID%%.*}

COMMON_PKGS="git make findutils"

if [[ "$EL_MAJOR" == 8 ]]; then
    dnf install -y $COMMON_PKGS python3 python3-pip
    python3 -m pip install \
        'ovsdbapp==1.15.3' \
        netaddr \
        pytest \
        requests \
        requests-mock
    exit 0
fi

if [[ "$ID" == centos ]]; then
    COPR_CHROOT="centos-stream-${EL_MAJOR}-$(uname -m)"
else
    COPR_CHROOT="rhel-${EL_MAJOR}-$(uname -m)"
fi

dnf install -y dnf-plugins-core epel-release
dnf config-manager --set-enabled crb
dnf copr enable -y ovirt/ovirt-master-snapshot "$COPR_CHROOT"
dnf install -y ovirt-release-master
dnf install -y \
    $COMMON_PKGS \
    python3 \
    python3-netaddr \
    python3-ovsdbapp \
    python3-pytest \
    python3-requests \
    python3-requests-mock
