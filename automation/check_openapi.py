#!/usr/bin/env python3
#
# Check the OpenAPI contracts in docs/openapi:
#   - each file is a valid OpenAPI document,
#   - its paths and methods are exactly the routes the provider registers.
#
# Run with the provider directory on PYTHONPATH (see `tox -e openapi`).

import os
import sys

import yaml
from openapi_spec_validator import validate

from handlers import keystone_responses
from handlers import lbaas_responses
from handlers import neutron_responses
from handlers.selecting_handler import RESPONSE_VALUE_KEY
from handlers.selecting_handler import RESPONSE_VALUE_PARAMETER

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPECS = {
    'docs/openapi/network-v2.yaml': neutron_responses.responses(),
    'docs/openapi/identity-v2.yaml': keystone_responses.responses(),
    'docs/openapi/load-balancer-v2.yaml': lbaas_responses.responses(),
}
HTTP_METHODS = {'get', 'put', 'post', 'delete', 'patch', 'head', 'options'}


def registered_routes(tree, prefix=''):
    routes = set()
    for key, subtree in tree.items():
        if key == RESPONSE_VALUE_KEY:
            path = prefix or '/'
            routes.update((path, method.lower()) for method in subtree)
        elif key == RESPONSE_VALUE_PARAMETER:
            for name, param_tree in subtree.items():
                routes |= registered_routes(
                    param_tree, '{}/{{{}}}'.format(prefix, name)
                )
        else:
            path = '{}/{}'.format(prefix, key) if key else prefix
            routes |= registered_routes(subtree, path)
    return routes


def documented_routes(spec):
    return {
        (path, method)
        for path, item in spec['paths'].items()
        for method in item
        if method in HTTP_METHODS
    }


def check(spec_path, responses):
    with open(os.path.join(ROOT, spec_path)) as spec_file:
        spec = yaml.safe_load(spec_file)
    validate(spec)

    registered = registered_routes(responses)
    documented = documented_routes(spec)
    errors = [
        '{}: {} {} is served but not documented'.format(
            spec_path, method.upper(), path
        )
        for path, method in sorted(registered - documented)
    ] + [
        '{}: {} {} is documented but not served'.format(
            spec_path, method.upper(), path
        )
        for path, method in sorted(documented - registered)
    ]
    if not errors:
        print('{}: OK, {} operations'.format(spec_path, len(registered)))
    return errors


def main():
    errors = []
    for spec_path, responses in SPECS.items():
        errors += check(spec_path, responses)
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
