#!/bin/bash -ex
#
# Install what the unit tests need on an EL host or container, with the
# Python stack the provider RPM runs on there, which is Python 3.12
# everywhere:
#
#   el8/el9: python3.12 from AppStream, python3.12-ovsdbapp and the libraries
#            below it built by packaging/python3.12/build.sh. Pass the
#            directory of that dnf repository:
#              automation/install_test_deps.sh exported-deps
#   el10:    python3 (3.12) and python3-ovsdbapp from the oVirt repositories.
#
# Then run the tests with automation/provider_python.sh as PYTHON.

# shellcheck disable=SC1091
. /etc/os-release
EL_MAJOR=${VERSION_ID%%.*}

COMMON_PKGS="git make findutils"

if [[ "$EL_MAJOR" == 8 || "$EL_MAJOR" == 9 ]]; then
    DEPS_REPO=$(realpath "${1:?el$EL_MAJOR needs the python3.12 deps repository}")
    dnf install -y \
        --repofrompath=python312-deps,"$DEPS_REPO" \
        --setopt=python312-deps.gpgcheck=0 \
        $COMMON_PKGS \
        python3.12 \
        python3.12-netaddr \
        python3.12-ovsdbapp \
        python3.12-pip \
        python3.12-requests
    # Test-only tools, not packaged for python3.12 on el8/el9.
    python3.12 -m pip install pytest requests-mock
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
