#!/bin/bash -e
#
# Print the interpreter the provider runs on, on this EL distribution, as the
# RPM spec picks it: python3.12 on el8/el9, python3 (3.12) on el10.
#
#   make unittest PYTHON="$(automation/provider_python.sh)"

# shellcheck disable=SC1091
. /etc/os-release
case "${VERSION_ID%%.*}" in
    8|9) echo /usr/bin/python3.12 ;;
    *) echo /usr/bin/python3 ;;
esac
