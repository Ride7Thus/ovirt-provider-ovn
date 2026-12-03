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
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA
#
# Refer to the README and COPYING files for full details of the license
"""
The name of the default security group. oVirt calls it Default (the name of
its OVN port group), Neutron default; the name is reserved, and any spelling
of it (any case, with or without _ - . or spaces) means this group. No
imports from the provider: the request filters use it too.
"""

import re

DEFAULT_PG_NAME = 'Default'


def is_default_group_name(value):
    if not isinstance(value, str):
        return False
    return re.sub(r'[\s_.-]', '', value).lower() == 'default'


def default_group_alias(value):
    """DEFAULT_PG_NAME for a name of the default group, else value."""
    return DEFAULT_PG_NAME if is_default_group_name(value) else value
