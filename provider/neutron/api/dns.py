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
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA
#
# Refer to the README and COPYING files for full details of the license
"""
The NB side of the names of a network in the native DNS of OVN, see
neutron.dns and docs/specs/dns.md: its DNS row, the domain in the DHCP
options of its subnet, and the Copp row that meters its DNS queries.

DNS, Copp and Meter are root tables: their rows outlive the logical switch,
so the deletion of a network removes them (dns_cleanup_commands()).

DnsApi is a mixin of NeutronApi and calls the other resource APIs through
it (_get_router_port_of, _is_port_ovirt_controlled,
_wait_for_pending_dynamic_addresses), which pylint can not see: no-member
is disabled for this module.
"""

from __future__ import absolute_import

import logging

import constants as ovnconst
import neutron.dns as dns
import neutron.ip as ip_utils
from neutron.api.base import NeutronApiBase
from ovirt_provider_config_common import dns_enabled
from ovirt_provider_config_common import dns_meter_rate

# pylint: disable=no-member

TABLE_DNS = 'DNS'
TABLE_COPP = 'Copp'
TABLE_METER = 'Meter'
TABLE_METER_BAND = 'Meter_Band'
ROW_LS_DNS_RECORDS = 'dns_records'
ROW_LS_COPP = 'copp'


class DnsApi(NeutronApiBase):
    """
    sync_dns() brings the NB to the state of the network; the operations
    that change its domain, the names or the addresses of its ports or its
    subnet call it after they are committed. Nothing is written while the
    dns-integration option is off.
    """

    def sync_dns(self, network_id):
        """Returns whether anything was changed."""
        if not dns_enabled():
            return False
        ls = self.ovn_north.get_ls(ls_id=network_id)
        if dns.LS_DOMAIN in ls.external_ids:
            ls = self._wait_for_pending_dynamic_addresses(ls)
        subnet = self.ovn_north.get_dhcp(ls_id=network_id)
        return self._commit(self._dns_commands(ls, subnet, enabled=True))

    def sync_dns_all(self):
        """
        At startup: every network follows the option, and rows of networks
        that no longer exist are removed. Returns the ids of the changed
        networks.
        """
        enabled = dns_enabled()
        changed = []
        existing = set()
        for ls in self.ovn_north.list_ls():
            network_id = str(ls.uuid)
            existing.add(network_id)
            subnet = self.ovn_north.get_dhcp(ls_id=network_id)
            if self._commit(self._dns_commands(ls, subnet, enabled)):
                changed.append(network_id)
        orphans = [
            self.idl.db_destroy(table, row.uuid)
            for table in (TABLE_DNS, TABLE_COPP)
            for row in self._owned_rows(table)
            if row.external_ids.get(dns.KEY_NETWORK_ID) not in existing
        ]
        self._commit(orphans)
        if not enabled or not dns_meter_rate():
            self._commit(self._meter_removal_commands())
        return changed

    def dns_cleanup_commands(self, ls):
        """The commands that remove the rows of the network, for its delete."""
        return [
            self.idl.db_destroy(table, row.uuid)
            for table in (TABLE_DNS, TABLE_COPP)
            for row in self._owned_rows(table)
            if row.external_ids.get(dns.KEY_NETWORK_ID) == str(ls.uuid)
        ]

    def _commit(self, commands):
        if commands:
            with self.tx_manager.transaction() as tx:
                for command in commands:
                    tx.add(command)
        return bool(commands)

    def _dns_commands(self, ls, subnet, enabled):
        domain = ls.external_ids.get(dns.LS_DOMAIN, '') if enabled else ''
        records = dns.records(domain, self._port_names(ls)) if domain else {}
        commands = self._record_commands(ls, records)
        commands += self._dhcp_commands(subnet, domain)
        commands += self._copp_commands(ls, bool(records))
        return commands

    def _port_names(self, ls):
        return [
            (
                lsp.external_ids.get(dns.LSP_NAME),
                ip_utils.get_port_ips(lsp, self._get_router_port_of(lsp)),
            )
            for lsp in ls.ports
            if self._is_port_ovirt_controlled(lsp)
            and lsp.external_ids.get(dns.LSP_NAME)
        ]

    def _record_commands(self, ls, records):
        network_id = str(ls.uuid)
        rows = [r for r in ls.dns_records if dns.is_owned(r, network_id)]
        if not records:
            return [
                command
                for row in rows
                for command in (
                    self.idl.db_remove(
                        ovnconst.TABLE_LS,
                        ls.uuid,
                        ROW_LS_DNS_RECORDS,
                        row.uuid,
                    ),
                    self.idl.db_destroy(TABLE_DNS, row.uuid),
                )
            ]
        commands = []
        if not rows:
            row = self.idl.db_create(
                TABLE_DNS,
                external_ids=dns.owner_ids(network_id),
                records=records,
                **self._dns_options(),
            )
            commands.append(row)
            commands.append(
                self.idl.db_add(
                    ovnconst.TABLE_LS, ls.uuid, ROW_LS_DNS_RECORDS, row
                )
            )
            return commands
        row, *extra = rows
        if dict(row.records) != records:
            commands.append(self.idl.dns_set_records(row.uuid, **records))
        options = self._dns_options()
        if options and dict(row.options) != {
            **dict(row.options),
            **options['options'],
        }:
            commands.append(
                self.idl.db_set(
                    TABLE_DNS, row.uuid, ('options', options['options'])
                )
            )
        for duplicate in extra:
            commands.append(
                self.idl.db_remove(
                    ovnconst.TABLE_LS,
                    ls.uuid,
                    ROW_LS_DNS_RECORDS,
                    duplicate.uuid,
                )
            )
            commands.append(self.idl.db_destroy(TABLE_DNS, duplicate.uuid))
        return commands

    def _dns_options(self):
        """
        options:ovn-owned=true where the NB schema has it (OVN 24.03): a
        query for a known name without an address of the asked type is
        answered at once instead of going to the real server.
        """
        if 'options' not in self.idl.tables[TABLE_DNS].columns:
            return {}
        return {'options': {dns.DNS_OPTION_OVN_OWNED: 'true'}}

    def _dhcp_commands(self, subnet, domain):
        """
        The domain as the search list of the guests: domain_name (DHCPv4) or
        domain_search (DHCPv6), marked with DHCP_DOMAIN_MARK. An option that
        is there without the mark was set by someone else and stays.
        """
        if subnet is None:
            return []
        key = (
            dns.DHCPV4_DOMAIN_NAME
            if ip_utils.is_subnet_ipv4(subnet)
            else dns.DHCPV6_DOMAIN_SEARCH
        )
        marked = dns.DHCP_DOMAIN_MARK in subnet.external_ids
        if not domain:
            if not marked:
                return []
            commands = [
                self.idl.db_remove(
                    ovnconst.TABLE_DHCP_Options,
                    subnet.uuid,
                    ovnconst.ROW_DHCP_EXTERNAL_IDS,
                    dns.DHCP_DOMAIN_MARK,
                )
            ]
            if key in subnet.options:
                commands.append(
                    self.idl.db_remove(
                        ovnconst.TABLE_DHCP_Options,
                        subnet.uuid,
                        ovnconst.ROW_DHCP_OPTIONS,
                        key,
                    )
                )
            return commands
        value = dns.dhcp_domain_value(domain)
        if marked and subnet.options.get(key) == value:
            return []
        if not marked and key in subnet.options:
            return []
        return [
            self.idl.db_set(
                ovnconst.TABLE_DHCP_Options,
                subnet.uuid,
                (ovnconst.ROW_DHCP_OPTIONS, {key: value}),
                (
                    ovnconst.ROW_DHCP_EXTERNAL_IDS,
                    {dns.DHCP_DOMAIN_MARK: domain},
                ),
            )
        ]

    def _copp_commands(self, ls, wanted):
        """
        The Copp row of the switch, with the meter of the DNS queries, while
        the network has records and the rate is not 0. A Copp row that is
        not the provider's is left alone.
        """
        if TABLE_COPP not in self.idl.tables:
            return []
        network_id = str(ls.uuid)
        copp = ls.copp[0] if ls.copp else None
        if copp is not None and not dns.is_owned(copp, network_id):
            if wanted:
                logging.warning(
                    'Network %s has a Copp row of another owner: its DNS '
                    'queries are not metered',
                    network_id,
                )
            return []
        rate = dns_meter_rate() if wanted else 0
        if not rate:
            if copp is None:
                return []
            return [
                self.idl.db_clear(ovnconst.TABLE_LS, ls.uuid, ROW_LS_COPP),
                self.idl.db_destroy(TABLE_COPP, copp.uuid),
            ]
        commands = self._meter_commands(rate)
        meters = {dns.COPP_PROTOCOL: dns.METER_NAME}
        if copp is None:
            columns = {
                'meters': meters,
                'external_ids': dns.owner_ids(ls.uuid),
            }
            if 'name' in self.idl.tables[TABLE_COPP].columns:
                columns['name'] = dns.METER_NAME + '-' + network_id
            row = self.idl.db_create(TABLE_COPP, **columns)
            commands += [
                row,
                self.idl.db_set(
                    ovnconst.TABLE_LS, ls.uuid, (ROW_LS_COPP, row)
                ),
            ]
        elif dict(copp.meters) != meters:
            commands.append(
                self.idl.db_set(TABLE_COPP, copp.uuid, ('meters', meters))
            )
        return commands

    def _meter_commands(self, rate):
        """
        One meter for all networks, fair: OVN gives each logical flow that
        uses it, so each network, its own instance of the rate, and a flood
        of queries in one network does not take the rate of the others.
        """
        meter = self._meter()
        if meter is None:
            return [
                self.idl.meter_add(
                    dns.METER_NAME,
                    dns.METER_UNIT,
                    rate=rate,
                    fair=True,
                    action='drop',
                    may_exist=True,
                    external_ids={dns.KEY_OWNER: dns.OWNER_DNS},
                )
            ]
        commands = [
            self.idl.db_set(TABLE_METER_BAND, band.uuid, ('rate', rate))
            for band in meter.bands
            if band.rate != rate
        ]
        if 'fair' in self.idl.tables[TABLE_METER].columns and list(
            meter.fair
        ) != [True]:
            commands.append(
                self.idl.db_set(TABLE_METER, meter.uuid, ('fair', True))
            )
        return commands

    def _meter_removal_commands(self):
        meter = self._meter()
        if meter is None or any(self._owned_rows(TABLE_COPP)):
            return []
        return [self.idl.meter_del(meter.uuid)]

    def _meter(self):
        if TABLE_METER not in self.idl.tables:
            return None
        return next(
            (
                meter
                for meter in self.idl.tables[TABLE_METER].rows.values()
                if meter.name == dns.METER_NAME
            ),
            None,
        )

    def _owned_rows(self, table):
        if table not in self.idl.tables:
            return []
        return [
            row
            for row in self.idl.tables[table].rows.values()
            if dns.is_owned(row)
        ]
