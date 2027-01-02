#!/bin/bash -e
#
# Copyright 2027 the ovirt-provider-ovn contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# Prints the start of the description of a GitHub release, in Markdown, to
# which the build workflow appends the notes GitHub generates:
#
#   automation/release_notes.sh OWNER REPOSITORY TAG [DIGEST]
#
# It names the RPMs and the container image of the release,
# ghcr.io/<owner>/ovirt-provider-ovn:<tag> pushed by the image workflow,
# with the pull command, the page of the package and, when given, the digest
# of the image, to pull exactly this build.

if [ $# -lt 3 ] || [ $# -gt 4 ]; then
    echo "usage: $0 OWNER REPOSITORY TAG [DIGEST]" >&2
    exit 2
fi

OWNER="$1"
REPOSITORY="$2"
TAG="$3"
DIGEST="$4"
IMAGE="ghcr.io/${OWNER,,}/ovirt-provider-ovn"
PACKAGE="https://github.com/$OWNER/$REPOSITORY/pkgs/container/ovirt-provider-ovn"
README="https://github.com/$OWNER/$REPOSITORY/blob/$TAG/README.adoc"

cat <<EOF
## RPMs

Built by CI for el8, el9 and el10. On el8 and el9 install the
\`python3.12-*\` RPMs of the same el version as well. \`SHA256SUMS\`
lists the checksums of all files.

## Container image

The provider alone, without OVN, on AlmaLinux 9, for linux/amd64. Its
configuration goes to \`/etc/ovirt-provider-ovn/conf.d/*.conf\`, see the
[README]($README).

\`\`\`
podman pull $IMAGE:$TAG
\`\`\`

EOF
if [ -n "$DIGEST" ]; then
    cat <<EOF
Digest: \`$DIGEST\`, to pull exactly this build:
\`$IMAGE@$DIGEST\`.

EOF
fi
cat <<EOF
Package page: $PACKAGE

EOF
