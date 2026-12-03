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
Turns the OVN metadata service on or off for existing networks, or only
brings their metadata ports and DHCP routes in line with their flag.
Idempotent. Uses the provider's configuration to reach OVN NB:

  python3 /usr/share/ovirt-provider-ovn/ovn_metadata_sync.py \\
      [--enable | --disable] [--network ID ...]

Without --network it handles all networks; --enable skips the networks with
a physical network, which can not have the service.
"""

from __future__ import absolute_import
from __future__ import print_function

import argparse
import logging
import sys

import ovirt_provider_config
import neutron.metadata as metadata
from handlers.base_handler import BadRequestError
from handlers.base_handler import ConflictError
from handlers.base_handler import ElementNotFoundError
from neutron.api.metadata import is_metadata_enabled
from neutron.neutron_api import NeutronApi


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        description='Sync the OVN metadata ports of the provider networks.'
    )
    flag = parser.add_mutually_exclusive_group()
    flag.add_argument(
        '--enable',
        action='store_true',
        help='turn the metadata service on (ovn_metadata_enabled=true)',
    )
    flag.add_argument(
        '--disable',
        action='store_true',
        help='turn the metadata service off',
    )
    parser.add_argument(
        '--network',
        action='append',
        metavar='ID',
        help='only this network; may be repeated (default: all networks)',
    )
    return parser.parse_args(argv)


def _state(api, network_id):
    ls = api.ovn_north.get_ls(ls_id=network_id)
    port = metadata.find_metadata_port(ls)
    ip = metadata.metadata_port_ip(port)
    return 'enabled' if is_metadata_enabled(ls) else 'disabled', ip


def sync(api, network_ids, enabled):
    """
    Sync the given networks (all when None), setting their flag first when
    enabled is not None. Returns the number of networks that failed.
    """
    explicit = network_ids is not None
    if not explicit:
        network_ids = [str(ls.uuid) for ls in api.ovn_north.list_ls()]
    failed = 0
    for network_id in network_ids:
        try:
            ls = api.ovn_north.get_ls(ls_id=network_id)
            if enabled is None:
                api.sync_metadata(network_id)
            elif enabled and api._get_localnet_lsp(ls) and not explicit:
                print(
                    '{}: skipped, it has a physical network'.format(network_id)
                )
                continue
            else:
                api.set_metadata_enabled(network_id, enabled)
            flag, ip = _state(api, network_id)
            print(
                '{}: {}, metadata port {}'.format(
                    network_id, flag, ip or 'none'
                )
            )
        except (
            BadRequestError,
            ConflictError,
            ElementNotFoundError,
        ) as e:
            failed += 1
            print('{}: failed: {}'.format(network_id, e), file=sys.stderr)
    return failed


def main(argv=None):
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.WARNING)
    ovirt_provider_config.load()

    enabled = True if args.enable else False if args.disable else None
    failed = sync(NeutronApi(), args.network, enabled)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
