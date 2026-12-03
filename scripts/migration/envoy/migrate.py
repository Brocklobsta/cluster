#!/usr/bin/env python3
"""Review-only ClusterTool v5 HTTPRoute inventory; never writes to a cluster."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml


BASE = '1e3b3667b5e42e9139d13082fade27f5f3d8af02'
LEGACY = 'clusters/main/kubernetes'
DOMAIN = '${DOMAIN_0}'
DNS_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
NGINX = 'nginx.ingress.kubernetes.io/'
AUTH_PATH = '/outpost.goauthentik.io/auth/nginx'
AUTH_SERVICE = 'authentik-http.authentik.svc.cluster.local:10230'
AUTH_URL = f'http://{AUTH_SERVICE}{AUTH_PATH}'
SIGNIN = '/outpost.goauthentik.io/start?rd=$scheme://$http_host$escaped_request_uri'
AUTH_HEADERS = 'Set-Cookie,X-authentik-username,X-authentik-groups,X-authentik-entitlements,X-authentik-email,X-authentik-name,X-authentik-uid'
AUTH_SNIPPET = 'proxy_set_header X-Forwarded-Host $http_host;'
AUTH_KEYS = ('auth-method', 'auth-url', 'auth-signin', 'auth-response-headers', 'auth-snippet')
METADATA_KEYS = {'cert-manager.io/cluster-issuer', 'cert-manager.io/private-key-rotation-policy',
                 'checksum/services', 'checksum/secrets', 'meta.helm.sh/release-name',
                 'meta.helm.sh/release-namespace', 'kubectl.kubernetes.io/last-applied-configuration'}


def supported_host(host):
    # Day-one wildcard only covers single-label DOMAIN_0 hosts. Never infer a
    # new substitution from live data or accept an unexpected literal silently.
    return isinstance(host, str) and re.fullmatch(DNS_LABEL + r'\.\$\{DOMAIN_0\}', host)


def annotation_blockers(annotations):
    return {f'unsupported-annotation:{key}' for key in annotations
            if key not in METADATA_KEYS and key not in {NGINX + x for x in AUTH_KEYS}
            and not key.startswith('gethomepage.dev/')}


def ingress_model(cfg, style):
    allowed = {'enabled', 'ingressClassName', 'hosts', 'annotations', 'tls', 'integrations'}
    if style == 'prometheus':
        allowed |= {'paths', 'pathType'}
    annotations = cfg.get('annotations', {})
    integrations = cfg.get('integrations', {})
    nginx = integrations.get('nginx', {})
    declared_auth = nginx.get('auth', {})
    blockers = annotation_blockers(annotations)
    if set(cfg) - allowed or set(integrations) - {'homepage', 'nginx', 'certManager'} or set(nginx) - {'enabled', 'auth'}:
        blockers.add('unsupported-ingress-settings')
    if cfg.get('ingressClassName') not in {'internal', 'external'}:
        blockers.add('unknown-ingress-class')
    auth_url = annotations.get(NGINX + 'auth-url')
    auth_annotations = any(key.startswith(NGINX + 'auth-') for key in annotations)
    auth_host = None
    if declared_auth or auth_annotations:
        blockers.add('authentik-forward-auth-unrehearsed')
        auth_host = declared_auth.get('externalHost')
        if auth_annotations:
            signin = annotations.get(NGINX + 'auth-signin', '')
            auth_host = signin.removeprefix('https://').removesuffix(SIGNIN)
            if not signin.endswith(SIGNIN) or not signin.startswith('https://') or auth_url != AUTH_URL:
                blockers.add('unrecognized-source-forward-auth')
        elif declared_auth.get('type') != 'authentik' or declared_auth.get('internalHost') != AUTH_SERVICE:
            blockers.add('unrecognized-source-forward-auth')
        if not supported_host(auth_host):
            blockers.add('unrecognized-source-forward-auth')
            auth_host = None
    rules = []
    for item in cfg.get('hosts', []):
        if style == 'prometheus':
            item = {'host': item, 'paths': [{'path': p, 'pathType': cfg.get('pathType')}
                                           for p in cfg.get('paths', [])]}
        host = item['host']
        if not supported_host(host):
            blockers.add('unsupported-hostname-or-certificate-scope')
            continue
        if set(item) - {'host', 'paths'} or not item.get('paths'):
            blockers.add('unsupported-host-settings')
        for p in item.get('paths', []):
            if set(p) - {'path', 'pathType', 'type', 'backend'}:
                blockers.add('unsupported-path-settings')
            path_type = p.get('type', p.get('pathType')) if style == 'headlamp' else p.get('pathType')
            if path_type not in {'Prefix', 'Exact'}:
                blockers.add('unsupported-path-type:' + str(path_type))
            backend = p.get('backend', {}).get('service', {})
            if style != 'headlamp' and 'backend' in p:
                blockers.add('unsupported-source-backend-override')
            if not re.fullmatch(r'/[A-Za-z0-9/_.~-]*', p['path']) or '//' in p['path']:
                blockers.add('unsupported-path-syntax')
                continue
            rules.append({'host': host, 'path': p['path'], 'path_type': path_type,
                          'service': backend.get('name'), 'port': backend.get('port', {}).get('number')})
    if not rules:
        blockers.add('no-supported-rules')
    if integrations.get('homepage', {}).get('enabled') or any(k.startswith('gethomepage.dev/') for k in annotations):
        blockers.add('homepage-ingress-discovery-not-migrated')
    return {'hosts': sorted({r['host'] for r in rules}), 'rules': rules,
            'class': cfg.get('ingressClassName'), 'auth_host': auth_host, 'blockers': sorted(blockers)}


def compare_route(model, live, domain, services, name):
    blockers = set(model['blockers'])
    if not live:
        return {'rules': [], 'blockers': sorted(blockers | {'missing-live-ingress'}), 'verified': False}
    spec = live['spec']
    annotations = live['metadata'].get('annotations', {})
    blockers |= annotation_blockers(annotations)
    if any(k.startswith('gethomepage.dev/') for k in annotations):
        blockers.add('homepage-ingress-discovery-not-migrated')
    mismatches = set()
    if spec.get('ingressClassName') != model['class']:
        mismatches.add('ingress-class-drift')
    if spec.get('defaultBackend'):
        mismatches.add('unsupported-default-backend')
    expand = {host.replace(DOMAIN, domain): host for host in model['hosts']}
    if {h for tls in spec.get('tls', []) for h in tls.get('hosts', [])} != set(expand):
        mismatches.add('tls-host-drift')
    if annotations.get('cert-manager.io/cluster-issuer') != 'domain-0-le-prod':
        mismatches.add('missing-or-different-legacy-tls-issuer')
    actual = []
    for rule in spec.get('rules', []):
        if rule.get('host') not in expand:
            mismatches.add('live-host-drift')
            continue
        for p in rule.get('http', {}).get('paths', []):
            s = p.get('backend', {}).get('service', {})
            size = s.get('port', {}).get('number')
            if s.get('name') != name or type(size) is not int or not 0 < size < 65536:
                mismatches.add('unexpected-live-service-or-nonnumeric-port')
                continue
            if size not in services.get(name, set()):
                mismatches.add('missing-live-service-port')
            if not re.fullmatch(r'/[A-Za-z0-9/_.~-]*', p.get('path', '')):
                mismatches.add('unsupported-live-path-syntax')
                continue
            actual.append({'host': expand[rule['host']], 'path': p['path'], 'path_type': p.get('pathType'),
                           'service': s['name'], 'port': size})
    def identity(rule):
        return rule['host'], rule['path'], rule['path_type'] or ''
    expected = {identity(rule): rule for rule in model['rules']}
    if set(expected) != {identity(rule) for rule in actual} or len(actual) != len(expected):
        mismatches.add('path-rules-drift')
    if any(q.get('service') and (q['service'], q['port']) != (r['service'], r['port'])
           for r in actual if (q := expected.get(identity(r), {}))):
        mismatches.add('source-explicit-backend-drift')
    has_auth = any(k.startswith(NGINX + 'auth-') for k in annotations)
    auth = None
    if model['auth_host']:
        expected_auth = ['GET', AUTH_URL, 'https://' + model['auth_host'].replace(DOMAIN, domain) + SIGNIN,
                         AUTH_HEADERS, AUTH_SNIPPET]
        if [annotations.get(NGINX + k) for k in AUTH_KEYS] != expected_auth:
            mismatches.add('live-auth-contract-drift')
        else:
            auth = {'method': 'GET', 'url': AUTH_URL, 'signin': 'https://' + model['auth_host'] + SIGNIN,
                    'response_headers': AUTH_HEADERS.split(','), 'snippet': AUTH_SNIPPET}
    elif has_auth:
        mismatches.add('unexpected-live-forward-auth')
    return {'rules': sorted(actual, key=identity), 'auth': auth, 'verified': not mismatches,
            'blockers': sorted(blockers | mismatches)}


def render(rows):
    result = []
    types = {'Prefix': 'PathPrefix', 'Exact': 'Exact'}
    for row in sorted(rows, key=lambda item: (item['target_namespace'] or '', item['name'])):
        if (row.get('target_namespace') not in {'media', 'observability', 'smarthome'} or
                row['blockers'] or not row['verified'] or row.get('auth') or
                row['class'] not in {'internal', 'external'} or not row.get('rules') or
                any(r['path_type'] not in types or not supported_host(r['host']) for r in row['rules'])):
            continue
        # Hostnames are route-wide. Keep isolated per host if paths or services differ.
        by_host = {}
        for rule in row['rules']:
            match = {'path': {'type': types[rule['path_type']], 'value': rule['path']}}
            backend = {'name': rule['service'], 'port': rule['port']}
            by_host.setdefault(rule['host'], []).append({'matches': [match], 'backendRefs': [backend]})
        groups = []
        for host, rules in sorted(by_host.items()):
            for hosts, previous in groups:
                if previous == rules:
                    hosts.append(host)
                    break
            else:
                groups.append(([host], rules))
        for i, (hosts, rules) in enumerate(groups, 1):
            name = row['name'] if len(groups) == 1 else f"{row['name']}-{i}"
            result.append({'apiVersion': 'gateway.networking.k8s.io/v1', 'kind': 'HTTPRoute',
                           'metadata': {'name': name, 'namespace': row['target_namespace']},
                           'spec': {'parentRefs': [{'name': f"envoy-{row['class']}",
                                                    'namespace': 'envoy-gateway', 'sectionName': 'https'}],
                                    'hostnames': hosts, 'rules': rules}})
    return result


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], text=True, check=True,
                          stdout=subprocess.PIPE).stdout


def load_source(repo):
    paths = git(repo, 'ls-tree', '-r', '--name-only', BASE, f'{LEGACY}/media',
                f'{LEGACY}/observability', f'{LEGACY}/apps/home-assistant').splitlines()
    models, workloads = {}, {}
    for path in paths:
        if not path.endswith('/app/helm-release.yaml'):
            continue
        area, app = path.removeprefix(LEGACY + '/').split('/')[:2]
        target = 'smarthome' if area == 'apps' else area
        hr = yaml.safe_load(git(repo, 'show', f'{BASE}:{path}'))
        release = hr['metadata']['name']
        ns = hr['metadata']['namespace']
        workloads[ns] = {'workload': app, 'source': path, 'legacy_namespace': ns, 'target_namespace': target}
        values = hr['spec'].get('values', {})
        if app == 'kube-prometheus-stack':
            configs = [(f'{release}-{component}', values[component].get('ingress', {}), 'prometheus')
                       for component in ('alertmanager', 'prometheus')]
        elif app == 'headlamp':
            configs = [(release, values.get('ingress', {}), 'headlamp')]
        else:
            configs = [(release, cfg, 'common') for cfg in values.get('ingress', {}).values()]
            if app == 'recyclarr':
                configs.append((release, values['addons']['codeserver'].get('ingress', {}), 'common'))
        for name, cfg, style in configs:
            if cfg.get('enabled') is not True:
                continue
            if (ns, name) in models:
                raise ValueError('ambiguous source ingress')
            model = ingress_model(cfg, style)
            extra = {'gatus': ['gatus-ingress-discovery-not-migrated'],
                     'home-assistant': ['trusted-proxy-and-websocket-rehearsal-required']}
            model['blockers'] = sorted(set(model['blockers'] + extra.get(app, [])))
            models[ns, name] = model
    return workloads, models


def scope_inventory(repo, live):
    workloads, models = load_source(repo)
    ingresses = {}
    by_namespace = {}
    service_ports = {}
    service_types = {}
    for obj in live['items']:
        ns, name = (obj['metadata'][key] for key in ('namespace', 'name'))
        if obj['kind'] == 'Ingress':
            ingresses[ns, name] = obj
        elif obj['kind'] == 'Service':
            spec = obj['spec']
            service_types[ns, name] = spec.get('type')
            if spec.get('type') in {'ClusterIP', 'LoadBalancer', 'NodePort'} and spec.get('selector'):
                service_ports[ns, name] = {(p['name'] if 'name' in p else 'unnamed', p['port'])
                                          for p in spec.get('ports', []) if p.get('protocol', 'TCP') == 'TCP'}
                by_namespace.setdefault(ns, {})[name] = {p[1] for p in service_ports[ns, name]}
    # The live domain is used in memory to verify equality; never save or print it.
    anchor = ingresses.get(('emby', 'emby'), {}).get('spec', {})
    anchors = {rule['host'].removeprefix('emby.') for rule in anchor.get('rules', [])
               if rule.get('host', '').startswith('emby.')}
    if len(anchors) != 1:
        raise ValueError('unable to determine live comparison domain safely')
    domain = next(iter(anchors))
    if not re.fullmatch(DNS_LABEL + '(?:\\.' + DNS_LABEL + ')+', domain):
        raise ValueError('invalid live comparison domain')
    rows = []
    for (ns, name), model in sorted(models.items()):
        observed = compare_route(model, ingresses.get((ns, name)), domain, by_namespace.get(ns, {}), name)
        def overlaps(other, actual):
            return (not other or other == actual or
                    (other.startswith('*.') and actual.partition('.')[2] == other[2:]))
        conflicts = []
        for (other_ns, other_name), other in sorted(ingresses.items()):
            if (other_ns, other_name) == (ns, name):
                continue
            spec = other['spec']
            if spec.get('ingressClassName') != model['class']:
                continue
            if spec.get('defaultBackend') or any(overlaps(r.get('host'), host.replace(DOMAIN, domain))
                                                for r in spec.get('rules', []) for host in model['hosts']):
                conflicts.append(f'{other_ns}/{other_name}')
        if conflicts:
            observed['blockers'] = sorted(set(observed['blockers']) | {'shared-legacy-host-review-required'})
        services = sorted({(r['service'], r['port']) for r in observed['rules']})
        backend_types = sorted({service_types.get((ns, s)) or 'missing' for s, _ in services})
        if any(t != 'ClusterIP' for t in backend_types):
            observed['blockers'] = sorted(set(observed['blockers']) | {'non-clusterip-legacy-backend-review-required'})
        rows.append({**workloads[ns], 'name': name, 'class': model['class'], 'hosts': model['hosts'],
                     'same_class_host_collisions': conflicts,
                     'backend_service_types': backend_types,
                     'backend_port_names': sorted({n for s, p in services for n, port in service_ports.get((ns, s), set()) if port == p}),
                     **observed})
    unexpected = [f'{ns}/{name}' for ns, name in sorted(ingresses.keys() - models.keys()) if ns in workloads]
    if unexpected:
        raise ValueError('extra live ingress in a scoped workload namespace: ' + ', '.join(unexpected))

    # Unchanged objects are inventoried by name/class/features only. No global host export.
    unchanged = []
    for ns, name in sorted(ingresses.keys() - models.keys()):
        obj = ingresses[ns, name]
        annotations = obj['metadata'].get('annotations', {})
        flags = annotation_blockers(annotations)
        if any(k.startswith(NGINX + 'auth-') for k in annotations):
            flags.add('forward-auth')
        unchanged.append({'namespace': ns, 'name': name, 'class': obj['spec'].get('ingressClassName'),
                          'features': sorted(flags)})
    auth_ports = service_ports.get(('authentik', 'authentik-http'), set())
    auth_frontend_ports = service_ports.get(('authentik', 'authentik'), set())
    auth_spec = ingresses.get(('authentik', 'authentik'), {}).get('spec', {})
    auth_anns = ingresses.get(('authentik', 'authentik'), {}).get('metadata', {}).get('annotations', {})
    auth_backends = {(r.get('host'), p.get('path'), p.get('pathType'),
                      p.get('backend', {}).get('service', {}).get('name'),
                      p.get('backend', {}).get('service', {}).get('port', {}).get('number'))
                     for r in auth_spec.get('rules', []) for p in r.get('http', {}).get('paths', [])}
    outpost_verified = (auth_spec.get('ingressClassName') == 'external' and
                        auth_anns.get(NGINX + 'ssl-passthrough') == 'true' and
                        auth_anns.get(NGINX + 'backend-protocol') == 'HTTPS' and
                        (f'request.{domain}', '/outpost.goauthentik.io', 'ImplementationSpecific', 'authentik', 10229) in auth_backends and
                        (f'auth.{domain}', '/', 'Prefix', 'authentik', 10229) in auth_backends and
                        ('http', 10230) in auth_ports and ('main', 10229) in auth_frontend_ports)
    return {'source_commit': BASE, 'workloads': sorted(workloads.values(), key=lambda row: (row['target_namespace'], row['workload'])),
            'routes': rows, 'unchanged_ingresses': unchanged, 'authentik_dependencies': {
                'legacy_public': {'service': 'authentik/authentik', 'port': 10229,
                                  'hosts': {'auth.${DOMAIN_0}': '/', 'request.${DOMAIN_0}': '/outpost.goauthentik.io'},
                                  'upstream_protocol_annotation': 'HTTPS',
                                  'ssl_passthrough_annotation': True},
                'legacy_http_check': {'service': 'authentik/authentik-http', 'port': 10230},
                'legacy_observation_verified': outpost_verified, 'target_status': 'not-present-in-day-one'}
            }


def reviewed_rows(repo, inventory):
    """Use only the pinned source and reviewed port evidence; never trust a stale exemption."""
    workloads, models = load_source(repo)
    observed = {(row['legacy_namespace'], row['name']): row for row in inventory['routes']}
    if inventory['source_commit'] != BASE or set(observed) != set(models) or len(observed) != len(inventory['routes']):
        raise ValueError('observation does not match pinned source inventory')
    rows = []
    for (ns, name), model in sorted(models.items()):
        old = observed[ns, name]
        if old['class'] != model['class'] or old['hosts'] != model['hosts'] or old['target_namespace'] != workloads[ns]['target_namespace']:
            raise ValueError('observation does not match pinned class, host or namespace contract')
        if old['verified'] and {(r['host'], r['path'], r['path_type']) for r in old['rules']} != {
            (r['host'], r['path'], r['path_type']) for r in model['rules']
        }:
            raise ValueError('observation does not match pinned path contract')
        if any(r['service'] != name or type(r['port']) is not int or not 0 < r['port'] < 65536 for r in old['rules']):
            raise ValueError('observation contains an invalid Service reference')
        blockers = set(old['blockers']) | set(model['blockers'])
        if old.get('auth'):
            blockers.add('authentik-forward-auth-unrehearsed')
        if old['same_class_host_collisions']:
            blockers.add('shared-legacy-host-review-required')
        if old['backend_service_types'] != ['ClusterIP']:
            blockers.add('non-clusterip-legacy-backend-review-required')
        rows.append({**old, 'blockers': sorted(blockers)})
    return rows


def verify_target_services(routes, documents):
    """Return missing/nonlocal/non-TCP/unsupported target Service names & ports."""
    ports = {}
    for doc in documents:
        if doc.get('kind') != 'Service':
            continue
        m, s = doc['metadata'], doc['spec']
        if s.get('type', 'ClusterIP') != 'ClusterIP' or not s.get('selector'):
            continue
        key = m.get('namespace'), m['name']
        if key in ports:
            raise ValueError('duplicate target Service')
        ports[key] = {p['port'] for p in s.get('ports', []) if p.get('protocol', 'TCP') == 'TCP'
                      and p.get('appProtocol') in (None, 'http', 'kubernetes.io/ws')}
    missing = set()
    for route in routes:
        ns = route['metadata']['namespace']
        for rule in route['spec']['rules']:
            for ref in rule['backendRefs']:
                if ref['port'] not in ports.get((ns, ref['name']), set()):
                    missing.add(f"{ns}/{ref['name']}:{ref['port']}")
    return sorted(missing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--capture', action='store_true', help='read live Ingress and Service List JSON from stdin; write sanitized evidence to stdout')
    parser.add_argument('--evidence', type=Path, default=Path(__file__).with_name('legacy-observed.json'))
    parser.add_argument('--target-services', type=Path, help='check against local rendered target Service manifests')
    parser.add_argument('output', type=Path, nargs='?', help='fresh scratch directory for review artifacts, outside GitOps repository')
    args = parser.parse_args()
    repo = Path(git(args.repo, 'rev-parse', '--show-toplevel').strip()).resolve()
    if args.capture:
        if args.output or args.target_services:
            parser.error('--capture writes to stdout and cannot consume target services')
        print(json.dumps(scope_inventory(repo, json.load(sys.stdin)), indent=2, sort_keys=True))
        return
    if not args.output or args.output.resolve().is_relative_to(repo):
        parser.error('provide a new scratch directory outside the GitOps repository')
    inventory = json.loads(args.evidence.read_text())
    rows = reviewed_rows(repo, inventory)
    routes = render(rows)
    if args.target_services:
        missing = verify_target_services(routes, filter(None, yaml.safe_load_all(args.target_services.read_text())))
        if missing:
            raise SystemExit('missing/unsupported target Service ports: ' + ', '.join(missing))
    inventory['routes'] = [{**row, 'disposition': 'offline-candidate' if render([row]) else 'fenced'}
                           for row in rows]
    inventory['target_services'] = 'rendered-names-and-ports-checked' if args.target_services else 'unverified'
    args.output.mkdir(exist_ok=False)
    (args.output / 'inventory.json').write_text(json.dumps(inventory, indent=2, sort_keys=True) + '\n')
    (args.output / 'candidate-httproutes.yaml').write_text(
        '# REVIEW ONLY; NOT WIRED TO FLUX. No namespace opt-in or auth resources.\n' +
        yaml.safe_dump_all(routes, explicit_start=True, sort_keys=False))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, TypeError, yaml.YAMLError, ValueError) as error:
        # Error details for input/parser failures may include live values. Only emit
        # fixed exception category; compare_route reports known discrepancies by code.
        raise SystemExit(f'invalid or inconsistent migration input ({type(error).__name__})') from None
