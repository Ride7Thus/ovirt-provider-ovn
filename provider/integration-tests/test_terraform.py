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
Compatibility with the OpenStack provider of OpenTofu/Terraform
(terraform-provider-openstack): networks (internal and with a physical
network through segments), subnets, ports (one with several fixed IPs),
security groups and rules, routers with an interface, an external gateway
and a route, floating IPs (one bound to a chosen address of that port)
and a load balancer with listener, pool, member and health monitor.

What matters for these tools is that the provider reads back what it was
given: after every apply, a plan must find nothing to change. The test
applies a configuration, changes every resource in a second stage, reads
them through data sources, imports them, and destroys them. Attributes the
provider computes, such as all_fixed_ips after a change of fixed_ip, are
read from the state: an output keeps their planned value until the next
refresh.

The binary is TF_BINARY, else tofu or terraform from PATH; without one the
module is skipped. The provider is reached through the Keystone v2 URL in
OS_AUTH_URL (default http://localhost:35357/v2.0, where the integration
environment publishes it); the catalog must point at addresses the test host
reaches, including the load balancer port. terraform-provider-openstack is
installed by init from the registry, or from a mirror configured for the
binary (e.g. a filesystem_mirror in ~/.tofurc).
"""

import json
import os
import shutil
import subprocess
import uuid

import pytest

TF_BINARY = (
    os.environ.get('TF_BINARY')
    or shutil.which('tofu')
    or shutil.which('terraform')
)
AUTH_URL = os.environ.get('OS_AUTH_URL', 'http://localhost:35357/v2.0')

pytestmark = pytest.mark.skipif(
    not TF_BINARY, reason='neither tofu nor terraform is installed'
)

CONFIG = '''
terraform {
  required_providers {
    openstack = { source = "terraform-provider-openstack/openstack" }
  }
}

variable "auth_url" { type = string }
variable "prefix" { type = string }
variable "stage" { type = number }

locals {
  first = var.stage == 1
}

provider "openstack" {
  auth_url    = var.auth_url
  user_name   = "admin"
  password    = "admin"
  tenant_name = "tenant"
}

resource "openstack_networking_network_v2" "net" {
  name                  = "${var.prefix}-net${local.first ? "" : "-2"}"
  description           = local.first ? "network" : "network 2"
  mtu                   = local.first ? 1400 : 1300
  port_security_enabled = true
  admin_state_up        = true
}

resource "openstack_networking_subnet_v2" "sub" {
  name            = "${var.prefix}-sub"
  description     = local.first ? "subnet" : "subnet 2"
  network_id      = openstack_networking_network_v2.net.id
  cidr            = "10.70.0.0/24"
  gateway_ip      = "10.70.0.1"
  dns_nameservers = local.first ? ["8.8.8.8"] : ["1.1.1.1", "8.8.4.4"]
}

resource "openstack_networking_secgroup_v2" "sg" {
  name        = "${var.prefix}-sg"
  description = local.first ? "group" : "group 2"
}

resource "openstack_networking_secgroup_rule_v2" "ssh" {
  security_group_id = openstack_networking_secgroup_v2.sg.id
  direction         = "ingress"
  ethertype         = "IPv4"
  protocol          = "tcp"
  port_range_min    = 22
  port_range_max    = 22
  remote_ip_prefix  = local.first ? "10.0.0.0/8" : "192.168.0.0/16"
  description       = "ssh"
}

resource "openstack_networking_port_v2" "port" {
  name               = "${var.prefix}-port"
  description        = local.first ? "port" : "port 2"
  network_id         = openstack_networking_network_v2.net.id
  admin_state_up     = local.first
  security_group_ids = [openstack_networking_secgroup_v2.sg.id]
  fixed_ip {
    subnet_id  = openstack_networking_subnet_v2.sub.id
    ip_address = local.first ? "10.70.0.50" : "10.70.0.60"
  }
  lifecycle {
    ignore_changes = [fixed_ip, security_group_ids]
  }
}

resource "openstack_networking_port_v2" "multi" {
  name       = "${var.prefix}-multi"
  network_id = openstack_networking_network_v2.net.id
  fixed_ip {
    subnet_id  = openstack_networking_subnet_v2.sub.id
    ip_address = "10.70.0.70"
  }
  fixed_ip {
    subnet_id  = openstack_networking_subnet_v2.sub.id
    ip_address = "10.70.0.71"
  }
  fixed_ip {
    subnet_id = openstack_networking_subnet_v2.sub.id
  }
  dynamic "fixed_ip" {
    for_each = local.first ? [] : ["10.70.0.72"]
    content {
      subnet_id  = openstack_networking_subnet_v2.sub.id
      ip_address = fixed_ip.value
    }
  }
}

resource "openstack_networking_network_v2" "ext" {
  name     = "${var.prefix}-ext"
  external = true
  segments {
    network_type     = "flat"
    physical_network = "${var.prefix}-physnet"
  }
}

resource "openstack_networking_subnet_v2" "ext" {
  name       = "${var.prefix}-ext-sub"
  network_id = openstack_networking_network_v2.ext.id
  cidr       = "172.34.0.0/24"
  gateway_ip = "172.34.0.1"
}

resource "openstack_networking_router_v2" "router" {
  name                = "${var.prefix}-router"
  description         = local.first ? "router" : "router 2"
  external_network_id = openstack_networking_network_v2.ext.id
  depends_on          = [openstack_networking_subnet_v2.ext]
}

resource "openstack_networking_router_interface_v2" "iface" {
  router_id = openstack_networking_router_v2.router.id
  subnet_id = openstack_networking_subnet_v2.sub.id
}

resource "openstack_networking_router_route_v2" "route" {
  count            = local.first ? 0 : 1
  router_id        = openstack_networking_router_v2.router.id
  destination_cidr = "192.168.70.0/24"
  next_hop         = "10.70.0.100"
  depends_on       = [openstack_networking_router_interface_v2.iface]
}

resource "openstack_networking_floatingip_v2" "fip" {
  pool        = openstack_networking_network_v2.ext.name
  description = local.first ? "fip" : "fip 2"
  depends_on  = [openstack_networking_subnet_v2.ext]
}

resource "openstack_networking_floatingip_associate_v2" "fip" {
  floating_ip = openstack_networking_floatingip_v2.fip.address
  port_id     = openstack_networking_port_v2.port.id
  depends_on  = [openstack_networking_router_interface_v2.iface]
}

resource "openstack_networking_floatingip_v2" "multi" {
  pool       = openstack_networking_network_v2.ext.name
  depends_on = [openstack_networking_subnet_v2.ext]
}

resource "openstack_networking_floatingip_associate_v2" "multi" {
  floating_ip = openstack_networking_floatingip_v2.multi.address
  port_id     = openstack_networking_port_v2.multi.id
  fixed_ip    = local.first ? "10.70.0.71" : "10.70.0.70"
  depends_on  = [openstack_networking_router_interface_v2.iface]
}

resource "openstack_lb_loadbalancer_v2" "lb" {
  name          = "${var.prefix}-lb${local.first ? "" : "-2"}"
  vip_subnet_id = openstack_networking_subnet_v2.sub.id
  depends_on    = [openstack_networking_router_interface_v2.iface]
}

resource "openstack_lb_listener_v2" "listener" {
  name            = "${var.prefix}-listener${local.first ? "" : "-2"}"
  protocol        = "TCP"
  protocol_port   = 80
  loadbalancer_id = openstack_lb_loadbalancer_v2.lb.id
}

resource "openstack_lb_pool_v2" "pool" {
  name        = "${var.prefix}-pool"
  protocol    = "TCP"
  lb_method   = "SOURCE_IP_PORT"
  listener_id = openstack_lb_listener_v2.listener.id
}

resource "openstack_lb_member_v2" "member" {
  pool_id       = openstack_lb_pool_v2.pool.id
  address       = "10.70.0.80"
  protocol_port = 8080
  subnet_id     = openstack_networking_subnet_v2.sub.id
  weight        = local.first ? 1 : 0
}

resource "openstack_lb_monitor_v2" "monitor" {
  pool_id     = openstack_lb_pool_v2.pool.id
  type        = "TCP"
  delay       = local.first ? 5 : 10
  timeout     = 3
  max_retries = 2
}

data "openstack_networking_secgroup_v2" "default" {
  name = "default"
}

data "openstack_networking_network_v2" "ext" {
  network_id = openstack_networking_network_v2.ext.id
}

data "openstack_networking_subnet_v2" "sub" {
  name       = openstack_networking_subnet_v2.sub.name
  depends_on = [openstack_networking_subnet_v2.sub]
}

data "openstack_networking_port_v2" "port" {
  name       = openstack_networking_port_v2.port.name
  depends_on = [openstack_networking_port_v2.port]
}

data "openstack_networking_router_v2" "router" {
  name       = openstack_networking_router_v2.router.name
  depends_on = [openstack_networking_router_v2.router]
}

output "default_sg" {
  value = data.openstack_networking_secgroup_v2.default.name
}
output "sub_cidr" {
  value = data.openstack_networking_subnet_v2.sub.cidr
}
output "port_ips" {
  value = data.openstack_networking_port_v2.port.all_fixed_ips
}
output "multi_ips" {
  value = openstack_networking_port_v2.multi.all_fixed_ips
}
output "multi_fip_fixed_ip" {
  value = openstack_networking_floatingip_associate_v2.multi.fixed_ip
}
output "port_up" {
  value = openstack_networking_port_v2.port.admin_state_up
}
output "router_id" {
  value = (
    data.openstack_networking_router_v2.router.id
    == openstack_networking_router_v2.router.id
  )
}
output "fip_port" {
  value = (
    openstack_networking_floatingip_associate_v2.fip.port_id
    == openstack_networking_port_v2.port.id
  )
}
'''

IMPORTED = [
    'openstack_networking_network_v2.net',
    'openstack_networking_network_v2.ext',
    'openstack_networking_subnet_v2.sub',
    'openstack_networking_subnet_v2.ext',
    'openstack_networking_port_v2.port',
    'openstack_networking_secgroup_v2.sg',
    'openstack_networking_secgroup_rule_v2.ssh',
    'openstack_networking_router_v2.router',
    'openstack_networking_floatingip_v2.fip',
    'openstack_lb_loadbalancer_v2.lb',
    'openstack_lb_listener_v2.listener',
    'openstack_lb_pool_v2.pool',
    'openstack_lb_monitor_v2.monitor',
]


class Workspace(object):
    """A working directory with the configuration, and the binary on it."""

    def __init__(self, path, prefix):
        self.path = path
        self.prefix = prefix
        self.stage = 1
        with open(os.path.join(path, 'main.tf'), 'w') as config:
            config.write(CONFIG)

    def run(self, *args, check=True):
        result = subprocess.run(
            [TF_BINARY] + list(args),
            cwd=self.path,
            capture_output=True,
            text=True,
            timeout=900,
            env=dict(os.environ, TF_IN_AUTOMATION='1'),
        )
        if check and result.returncode:
            raise AssertionError(
                '{} {} failed ({}):\n{}\n{}'.format(
                    os.path.basename(TF_BINARY),
                    ' '.join(args),
                    result.returncode,
                    result.stderr[-6000:],
                    result.stdout[-2000:],
                )
            )
        return result

    def attribute(self, address, name):
        """An attribute of a resource or data source in the state."""
        state = json.loads(self.run('show', '-json').stdout)
        for resource in state['values']['root_module']['resources']:
            if resource['address'] == address:
                return resource['values'][name]
        raise AssertionError(address + ' is not in the state')

    def command(self, name, *args, check=True):
        """A command that reads the configuration, with its variables."""
        variables = [
            '-var=auth_url=' + AUTH_URL,
            '-var=prefix=' + self.prefix,
            '-var=stage={}'.format(self.stage),
        ]
        flags = ['-input=false', '-no-color']
        if name in ('apply', 'destroy'):
            flags.append('-auto-approve')
        return self.run(name, *flags, *variables, *args, check=check)

    def assert_no_changes(self):
        """
        No resource changes in a new plan. Outputs and data sources read
        during apply may show up, they are not drift of the resources.
        """
        self.command('plan', '-out=check.tfplan')
        plan = json.loads(self.run('show', '-json', 'check.tfplan').stdout)
        changes = [
            '{} {}'.format(
                change['address'], '/'.join(change['change']['actions'])
            )
            for change in plan.get('resource_changes', [])
            if change['change']['actions'] not in (['no-op'], ['read'])
        ]
        if changes:
            text = self.run('show', '-no-color', 'check.tfplan').stdout
            raise AssertionError(
                'the plan after apply changes {}:\n{}'.format(
                    ', '.join(changes), text[-6000:]
                )
            )

    def destroy(self):
        self.command('destroy')
        assert self.run('state', 'list').stdout.strip() == ''

    def outputs(self):
        outputs = json.loads(self.run('output', '-json').stdout)
        return {key: output['value'] for key, output in outputs.items()}

    def state_id(self, address):
        return self.attribute(address, 'id')

    def reimport(self, address, import_id=None):
        import_id = import_id or self.state_id(address)
        self.run('state', 'rm', address)
        self.command('import', address, import_id)


@pytest.fixture
def workspace(tmp_path):
    space = Workspace(str(tmp_path), 'tf{}'.format(uuid.uuid4().hex[:6]))
    space.run('init', '-input=false', '-no-color')
    yield space
    space.command('destroy', check=False)


def test_lifecycle(workspace):
    workspace.command('apply')
    workspace.assert_no_changes()
    outputs = workspace.outputs()
    assert outputs['default_sg'] == 'Default'
    external = workspace.attribute(
        'data.openstack_networking_network_v2.ext', 'external'
    )
    assert external is True
    assert outputs['sub_cidr'] == '10.70.0.0/24'
    assert outputs['port_ips'] == ['10.70.0.50']
    assert outputs['port_up'] is True
    assert outputs['router_id'] is True
    assert outputs['fip_port'] is True
    given, allocated = outputs['multi_ips'][:2], outputs['multi_ips'][2:]
    assert given == ['10.70.0.70', '10.70.0.71']
    assert len(allocated) == 1 and allocated[0].startswith('10.70.0.')
    assert allocated[0] not in given + ['10.70.0.1', '10.70.0.50']
    assert outputs['multi_fip_fixed_ip'] == '10.70.0.71'

    workspace.stage = 2
    workspace.command('apply')
    workspace.assert_no_changes()
    outputs = workspace.outputs()
    assert outputs['port_up'] is False
    multi_ips = workspace.attribute(
        'openstack_networking_port_v2.multi', 'all_fixed_ips'
    )
    assert multi_ips[:2] == given and multi_ips[3:] == ['10.70.0.72']
    assert len(multi_ips) == 4
    assert outputs['multi_fip_fixed_ip'] == '10.70.0.70'

    workspace.destroy()


def test_import(workspace):
    workspace.command('apply')
    for address in IMPORTED:
        workspace.reimport(address)
    member = 'openstack_lb_member_v2.member'
    workspace.reimport(
        member,
        '{}/{}'.format(
            workspace.state_id('openstack_lb_pool_v2.pool'),
            workspace.state_id(member),
        ),
    )
    workspace.assert_no_changes()
    port = 'openstack_networking_port_v2.port'
    assert workspace.attribute(port, 'all_fixed_ips') == ['10.70.0.50']
    sg_id = workspace.state_id('openstack_networking_secgroup_v2.sg')
    assert workspace.attribute(port, 'all_security_group_ids') == [sg_id]
    workspace.destroy()
