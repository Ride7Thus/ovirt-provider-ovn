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
Work done once after startup on the existing NB contents, in a daemon
thread so that the HTTP servers do not wait for the NB connection:

- with `[NETWORK] ovn-gateway-nat-addresses`, the switch ports of existing
  router gateways get `options:nat-addresses=router`
  (NeutronApi.sync_gateway_nat_addresses());
- router ports with the legacy 'lrp' name prefix are logged, as
  ovn-bgp-agent can not handle them (docs/specs/bgp_agent.md);
- load balancer VIP ports created by earlier versions get the 'unknown'
  address, so clients on the VIP's subnet reach the VIP
  (NeutronApi.sync_load_balancer_vip_ports(), docs/specs/nlb.md);
- the service proxy ports and ACLs of the networks follow the configuration,
  e.g. a changed `[NETWORK] ovn-service-proxy-port`
  (NeutronApi.sync_service_proxies(), docs/specs/service_proxy.md);
- the DNS rows, DHCP domains and Copp rows of the networks follow
  `[NETWORK] ovn-dns-enabled` and `ovn-dns-meter-rate`: written when it is
  on, removed when it was turned off (NeutronApi.sync_dns_all(),
  docs/specs/dns.md);
- security group rules whose remote group was deleted, left behind by
  versions up to 1.6.0, are deleted; they matched nothing in OVN, and
  every read of their groups failed
  (NeutronApi.remove_dangling_security_group_rules()).

The run holds the lock of the modifying API requests, so it does not
interleave with one. A failure of a step is logged; the other steps still
run and the provider keeps serving.
"""

from __future__ import absolute_import

import logging
import threading


def run(api_factory, lock):
    """The startup work; never raises."""
    _sync_router_gateways(api_factory, lock)
    _sync_load_balancer_vip_ports(api_factory, lock)
    _sync_service_proxies(api_factory, lock)
    _sync_dns(api_factory, lock)
    _remove_dangling_security_group_rules(api_factory, lock)


def _remove_dangling_security_group_rules(api_factory, lock):
    try:
        with lock:
            removed = api_factory().remove_dangling_security_group_rules()
    except Exception:
        logging.exception(
            'Startup removal of the dangling security group rules failed'
        )
        return
    if removed:
        logging.info(
            'Deleted the security group rules %s, their remote group '
            'does not exist',
            ', '.join(removed),
        )


def _sync_service_proxies(api_factory, lock):
    try:
        with lock:
            changed, _failed = api_factory().sync_service_proxies()
    except Exception:
        logging.exception('Startup sync of the service proxies failed')
        return
    if changed:
        logging.info(
            'Updated the service proxy of the networks %s', ', '.join(changed)
        )


def _sync_dns(api_factory, lock):
    try:
        with lock:
            changed = api_factory().sync_dns_all()
    except Exception:
        logging.exception('Startup sync of the DNS records failed')
        return
    if changed:
        logging.info(
            'Synchronized the DNS records of the networks %s',
            ', '.join(changed),
        )


def _sync_load_balancer_vip_ports(api_factory, lock):
    try:
        with lock:
            changed = api_factory().sync_load_balancer_vip_ports()
    except Exception:
        logging.exception('Startup sync of the load balancer VIP ports failed')
        return
    if changed:
        logging.info(
            'Added the unknown address to the load balancer VIP ports %s',
            ', '.join(changed),
        )


def _sync_router_gateways(api_factory, lock):
    try:
        with lock:
            api = api_factory()
            changed = api.sync_gateway_nat_addresses()
            legacy = api.list_legacy_router_ports()
    except Exception:
        logging.exception('Startup sync of the router gateways failed')
        return
    if changed:
        logging.info(
            'Set nat-addresses=router on the gateway switch ports %s',
            ', '.join(changed),
        )
    for router_id, lrp_name in legacy:
        logging.warning(
            'Router %s: port %s has the legacy name prefix "lrp" instead of '
            '"lrp-"; ovn-bgp-agent does not handle it, see '
            'docs/specs/bgp_agent.md',
            router_id,
            lrp_name,
        )


def start(api_factory, lock):
    """Run the startup work in a daemon thread; returns the thread."""
    thread = threading.Thread(
        target=run,
        args=(api_factory, lock),
        name='startup-sync',
        daemon=True,
    )
    thread.start()
    return thread
