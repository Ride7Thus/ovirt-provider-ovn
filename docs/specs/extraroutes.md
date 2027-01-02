# Atomic extra routes and linking routers

Status: implemented.

## Motivation

The routes of a router could only be replaced as a whole, with
`PUT /v2.0/routers/{id}` and `routes`. A client that adds a route reads the
routes, appends one and sends them back. Two clients doing this at the same
time lose one of the routes: 20 parallel additions of distinct routes done
this way leave 2 routes on the router.

Neutron has the `extraroute-atomic` extension for this: `PUT
/v2.0/routers/{id}/add_extraroutes` and `remove_extraroutes` change the
routes on the server. openstackclient uses them for `openstack router add
route` and `openstack router remove route`, which failed against the
provider with 404.

Routes are what links two routers: each needs a route to the networks behind
the other one. Neutron has no router-to-router link. The routers are linked
through a transit network, and users need a way to do it that works with the
provider.

## Neutron behavior

From the API reference of `extraroute-atomic`:

- The request body is the one of a router update that changes only
  `routes`: `{"router": {"routes": [{"destination": ..., "nexthop": ...}]}}`.
  The answer is the whole router, with `routes` after the change, and the
  codes are those of the update (200; 400, 401, 404, 412).
- The routes are a set of (destination, nexthop) pairs. A pair that is added
  but is already present is accepted. Routes with one destination and
  different nexthops are all accepted. An overlapping destination is added
  beside the existing routes.
- A route is removed only if destination and nexthop match exactly. A route
  to remove that is missing is accepted.

## Design

### API

`add_extraroutes(router_id, routes)` and `remove_extraroutes(router_id,
routes)` in `neutron/api/routers.py`, served at
`routers/{router_id}/add_extraroutes` and
`routers/{router_id}/remove_extraroutes`. `ExtraRoutesMapper` validates the
body: `routes` must be present and a list. The extension list has
`extraroute-atomic` next to `extraroute`.

- Adding checks, as an update does, that a router with an external gateway
  gets no default route (400). Then it adds all routes in one transaction.
- Removing leaves out the default route of the external gateway. That route
  is not one of the routes the client sets: it is not listed, and a PUT does
  not remove it. The routes that match exactly are removed in one
  transaction. Without a match, nothing is written.

### Several nexthops of a destination (ECMP)

The provider used to treat a destination as the key of a route. In a PUT,
the diff of the old and new routes was a dict by destination. Removing a
route removed every route with its prefix, and a second route to one
destination was lost. It now compares (destination, nexthop) pairs:

- `diff_routes()` returns sorted lists of pairs;
- a PUT removes and adds pairs, so it keeps the other nexthops of a
  destination;
- OVN makes routes with one prefix and different nexthops ECMP routes
  without a flag: `ovn-nbctl lr-route-list` shows them as `ecmp`.

### OVN commands

`ovndb/static_routes_command.py` has `AddStaticRoutesCommand` and
`RemoveStaticRoutesCommand`. Each takes a list of pairs and works only on the
main route table.

- The add command inserts the pairs that the router does not have. It sets
  `policy=dst-ip`, as `lr_route_add` does.
- The remove command removes the routes that match a pair.

Both read the router in `run_idl` and verify `static_routes`. Two requests
that add the same route at the same time do not both insert it: the commit
of the later one returns `TRY_AGAIN`, and ovsdbapp runs its commands again,
and they find the route. Ten parallel additions of one route leave one row.

ovsdbapp's `lr_route_add(..., may_exist=True, ecmp=True)` is not used. It
reads `external_ids` of every route of the router with the same prefix. A
route inserted earlier in the same transaction has no `external_ids` yet,
and python-ovs raises `AttributeError`. So two routes with one destination
could not be added in one request. That happened to add_extraroutes with two
nexthops, to a PUT with two new nexthops and to a router create with them.
The gateway's default route is still added with `lr_route_add`. It has no
other nexthop, and a route the client set never has its prefix.

### Validation

`RouterMapper.validate_routes()` is used for create, update and the two new
actions. Before, an invalid route reached ovsdbapp and was answered with 500.
Now it is answered with 400:

- the destination must be a CIDR;
- the nexthop must be an IP address (not `discard`);
- both must be of the same IP version;
- both must be strings.

A destination without a prefix length stays accepted as a host route, as
before. Neutron refuses it. The routes are normalized as OVN stores them
(`FD00::0001` is `fd00::1`), so a route sent in another notation matches its
row.

## Linking two routers

A transit network links two routers, as in Neutron. Its subnet gateway is the
interface of the first router. A port of the network is the interface of the
second: a subnet is connected to one router only, so connecting the second
router by subnet is refused with 400.

```
openstack network create transit
openstack subnet create --network transit --subnet-range 10.99.0.0/29 \
    --gateway 10.99.0.1 transit-sub
openstack router add subnet r1 transit-sub
openstack port create --network transit \
    --fixed-ip subnet=transit-sub,ip-address=10.99.0.2 r2-transit
openstack router add port r2 r2-transit
openstack router add route --route destination=10.2.0.0/24,gateway=10.99.0.2 r1
openstack router add route --route destination=10.1.0.0/24,gateway=10.99.0.1 r2
```

Routes are needed in both directions. OVN does not distribute routes between
routers, and without the route back the second router drops the answer. The
first router's own address on the transit network answers without routes.
Checked with network namespaces bound to the ports of both sides: the ping
passes both ways with a TTL of 62, and probes with TTL 1 and 2 are answered
by the first router (10.1.0.1) and then the second router (10.99.0.2).

SNAT of a router with an external gateway covers the networks attached to
it, not those behind the other router. A manual SNAT rule on the router for
them is removed by the next SNAT sync of the router.

Router ports linked directly with `peer` (no switch) are not part of the
API, and the provider does not support them:

- they are not listed as interfaces or ports;
- `DELETE /routers/{id}` is refused with 409 while a router has one, even
  when the API shows no interfaces;
- SNAT does not cover the networks behind them.

Traffic through them works with the same routes as through a transit
network. The routes can be set through the API, but the ports can only be
created with `ovn-nbctl`.

## Differences from Neutron

- A nexthop is not checked to be on a subnet connected to the router, in
  add_extraroutes and in a PUT alike (`BACKLOG.md`).
- There is no revision number, so 412 is never answered.
- A destination without a prefix length is a host route instead of 400.

## Upgrades

Existing routes are not changed. A PUT or create that lists two routes with
one destination now makes both, as ECMP routes. Before, one of them was kept.

## API contract

`docs/openapi/network-v2.yaml` has the two paths and the `ExtraRoutes`
request schema. `test_openapi_contract.py` has full requests for it.

## Testing

- `tests/test_extraroutes.py` covers:
  - the routes added or removed in one transaction;
  - normalization;
  - the default route refused with a gateway;
  - the gateway route kept on removal;
  - invalid bodies refused;
  - a PUT that keeps the other nexthops;
  - the commands, including a route inserted in the same transaction that
    has no `external_ids`;
  - the handlers;
  - the extension list.
- `tests/test_ip.py` tests `diff_routes()` with pairs, including ECMP.
- `integration-tests/test_openstack_cli.py`,
  `test_two_routers_through_a_transit_network`:
  - two routers linked as above, with `router add route` and `router remove
    route`;
  - an added route added again;
  - a second nexthop of a destination;
  - the exact removal, done twice;
  - the refusal of the transit subnet on the second router.
- Live, against OVN 24.03 with the provider from the tree:
  - ECMP rows in the NB;
  - 20 parallel add_extraroutes of distinct routes leave 20 routes. 20
    parallel PUTs that read and append a route, like `openstack router set
    --route`, left 2;
  - 10 parallel additions of one route leave one row;
  - 20 parallel removals remove exactly their routes.
- 2027-01-02, live, against OVN central and ovn-controller 22.09.2 of
  oVirt 4.5.7 (`quay.io/ovirt/ovirt-provider-ovn:centos-9`,
  `quay.io/ovirt/ovn-controller:centos-9`, OVS userspace datapath) with
  the provider from the tree on ovsdbapp 2.11, the version the packages of
  el8 and el9 require:
  - r1 links to r2 and r3 on one transit network, both in front of network
    B, and has two routes to B through them, added in one add_extraroutes.
    northd builds the ECMP flows, and 40 UDP flows with distinct source
    ports from a VM of r1 were split 20 and 20 between the two routers;
  - after remove_extraroutes of one nexthop, all traffic goes through the
    other one;
  - `test_openstack_cli.py`: 37 passed.
