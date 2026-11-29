# OpenAPI contracts

OpenAPI 3.1 descriptions of the REST API of ovirt-provider-ovn, for the
projects that call it:

- [network-v2.yaml](network-v2.yaml): the Networking API (OpenStack
  Neutron v2.0 subset), port 9696 by default.
- [identity-v2.yaml](identity-v2.yaml): the Identity API (OpenStack
  Keystone v2.0 subset) that issues the tokens for the Networking API,
  port 35357 by default.
- [load-balancer-v2.yaml](load-balancer-v2.yaml): the Load Balancer API
  (OpenStack Octavia v2 subset, `ovn` provider semantics), port 9876 by
  default.

A client first gets a token with `POST /v2.0/tokens` from the Identity API,
then sends it in the `X-Auth-Token` header of every Networking and Load
Balancer API request.

`make openapi` (also part of `make check` and of CI) checks that the files
are valid OpenAPI and that their paths and methods are exactly the routes the
provider serves. It does not check request and response bodies yet, so a
change to a mapper in `provider/neutron/mappers/` needs a matching change
here.
