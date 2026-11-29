#!/bin/bash -ex
#
# Build the Python 3.12 dependency RPMs of ovirt-provider-ovn on an el8 or el9
# host or container, as root. The result is a dnf repository:
#
#   packaging/python3.12/build.sh [OUTPUT_DIR]   (default: exported-deps)
#
# el10 needs none of these, its python3 is 3.12 and has the packages.

HERE=$(cd "$(dirname "$0")" && pwd)
OUTPUT_DIR=$(realpath -m "${1:-exported-deps}")
TOPDIR=$(mktemp -d)

# In dependency order: each package is installed before the next is built.
PACKAGES="pbr sortedcontainers netaddr fixtures ovs ovsdbapp"

# shellcheck disable=SC1091
. /etc/os-release
EL_MAJOR=${VERSION_ID%%.*}
if [[ "$EL_MAJOR" != 8 && "$EL_MAJOR" != 9 ]]; then
    echo "Only el8 and el9 need these packages, this is el$EL_MAJOR" >&2
    exit 1
fi

dnf install -y createrepo_c dnf-plugins-core rpm-build rpmdevtools
if [[ "$EL_MAJOR" == 8 ]]; then
    dnf install -y python3.12-rpm-macros
fi

mkdir -p "$TOPDIR"/{SOURCES,SPECS,BUILD,RPMS,SRPMS}
for package in $PACKAGES; do
    spec="$HERE/python3.12-$package.spec"
    spectool -g -C "$TOPDIR/SOURCES" "$spec"
    dnf builddep -y "$spec"
    rpmbuild --define "_topdir $TOPDIR" -ba "$spec"
    dnf install -y "$TOPDIR"/RPMS/noarch/python3.12-"$package"-[0-9]*.rpm
done

mkdir -p "$OUTPUT_DIR"
cp "$TOPDIR"/RPMS/noarch/*.rpm "$TOPDIR"/SRPMS/*.rpm "$OUTPUT_DIR"/
createrepo_c "$OUTPUT_DIR"
rm -rf "$TOPDIR"

# Smoke test: what the provider imports, on the installed packages.
python3.12 -c '
import netaddr, ovs, ovsdbapp
from ovsdbapp.schema.ovn_northbound.impl_idl import OvnNbApiIdlImpl
from ovsdbapp.schema.ovn_southbound.impl_idl import OvnSbApiIdlImpl
print("ovsdbapp", ovsdbapp.__version__, "netaddr", netaddr.__version__)
'
