#!/bin/bash -e
#
# Copyright 2026 the ovirt-provider-ovn contributors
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
# Collects the files of a GitHub release from the artifacts of the build
# workflow, one directory per el version:
#
#   automation/collect_release_assets.sh OUTPUT_DIR ARTIFACT_DIR...
#
# Every RPM is copied: the provider and driver RPMs and the source RPM of
# each el version, and the python3.12 dependency RPMs of el8 and el9. Their
# names carry the dist tag, so a name found in two directories is an error.
# The source tarball has the same name in every directory and is taken from
# the first one. SHA256SUMS lists the checksums of all files.

if [[ $# -lt 2 ]]; then
    echo "usage: $0 OUTPUT_DIR ARTIFACT_DIR..." >&2
    exit 2
fi

OUTPUT_DIR=$1
shift
mkdir -p "$OUTPUT_DIR"

for dir in "$@"; do
    found=
    for file in "$dir"/*.rpm; do
        [[ -e "$file" ]] || continue
        found=1
        name=$(basename "$file")
        if [[ -e "$OUTPUT_DIR/$name" ]]; then
            echo "$name is in more than one artifact" >&2
            exit 1
        fi
        cp "$file" "$OUTPUT_DIR/"
    done
    if [[ -z "$found" ]]; then
        echo "no RPMs in $dir" >&2
        exit 1
    fi
    for file in "$dir"/*.tar.gz; do
        [[ -e "$file" ]] || continue
        name=$(basename "$file")
        [[ -e "$OUTPUT_DIR/$name" ]] || cp "$file" "$OUTPUT_DIR/"
    done
done

cd "$OUTPUT_DIR"
rm -f SHA256SUMS
sha256sum -- * > SHA256SUMS
