"""Verify Envoy v1.10 replay output against the unmodified candidate manifest."""
from pathlib import Path
import json
import sys

import yaml


def check(result, routes, open_listener):
    route_by_name = {r['metadata']['name']: r for r in result['httpRoutes']}
    expected_domains = {'envoy-internal': {'*'}, 'envoy-external': {'*'}}
    for route in routes:
        meta = route['metadata']
        spec = route['spec']
        name = meta['name']
        parent, = spec['parentRefs']
        gateway = parent['name']
        have, = route_by_name[name]['status']['parents']
        assert (have['parentRef']['name'], have['parentRef']['sectionName']) == (gateway, 'https')
        conditions = {c['type']: (c['status'], c['reason']) for c in have['conditions']}
        active = open_listener or gateway == 'envoy-internal'
        assert conditions['ResolvedRefs'][0] == 'True'
        assert conditions['Accepted'] == (('True', 'Accepted') if active else ('False', 'NotAllowedByListeners'))
        if active:
            expected_domains[gateway].update(spec['hostnames'])
    for gateway, domains in expected_domains.items():
        actual_hosts = {h['domains'][0]: h for cfg in result['xds'][f'envoy-gateway/{gateway}']['dynamicRouteConfigs']
                        for h in cfg['routeConfig'].get('virtualHosts', [])}
        assert set(actual_hosts) == domains, (gateway, set(actual_hosts), domains)
        redirect, = actual_hosts['*']['routes']
        assert '/http/' in actual_hosts['*']['name']
        assert redirect['redirect']['schemeRedirect'] == 'https' and 'route' not in redirect
        for route in routes:
            meta = route['metadata']
            ns, name = meta['namespace'], meta['name']
            if route['spec']['parentRefs'][0]['name'] == gateway:
                for host in set(route['spec']['hostnames']) & domains:
                    routed, = actual_hosts[host]['routes']
                    assert routed['match']['prefix'] == '/'
                    assert routed['route']['cluster'] == f'httproute/{ns}/{name}/rule/0'
    print(f'{"test-open" if open_listener else "day-one"}: {len(expected_domains["envoy-external"]) - 1} public and '
          f'{len(expected_domains["envoy-internal"]) - 1} private HTTPS backends; redirect only on HTTP')


if __name__ == '__main__':
    candidates, closed, opened = map(Path, sys.argv[1:])
    routes = list(yaml.safe_load_all(candidates.read_text().replace('${DOMAIN_0}', 'example.invalid')))
    check(json.loads(closed.read_text()), routes, False)
    check(json.loads(opened.read_text()), routes, True)
