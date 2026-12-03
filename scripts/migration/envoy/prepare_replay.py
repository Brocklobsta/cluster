"""Build only synthetic replay inputs for egctl; never use kubectl apply."""
import argparse
from base64 import b64encode
from copy import deepcopy
from pathlib import Path
import subprocess

from jsonschema import Draft202012Validator
import yaml

from migrate import BASE, git, verify_target_services


def docs(path):
    return list(filter(None, yaml.safe_load_all(path.read_text())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path)
    parser.add_argument('candidates', type=Path)
    parser.add_argument('httproute_crd', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    assert not args.output.resolve().is_relative_to(args.repo.resolve())
    args.output.mkdir(exist_ok=False)
    namespace_file = 'kubernetes/config/namespaces/namespaces.yaml'
    gateway_dir = 'kubernetes/apps/networking/envoy-gateway/listeners'
    resources = list(yaml.safe_load_all(git(args.repo, 'show', f'{BASE}:{namespace_file}')))
    resources.append({'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': 'envoy-gateway'}})
    for name in ('gateways.yaml', 'https-redirect.yaml'):
        data = git(args.repo, 'show', f'{BASE}:{gateway_dir}/{name}')
        data = data.replace('${ENVOY_EXTERNAL_IP}', '192.0.2.10').replace('${ENVOY_INTERNAL_IP}', '192.0.2.11')
        resources.extend(yaml.safe_load_all(data))
    routes = list(yaml.safe_load_all(args.candidates.read_text().replace('${DOMAIN_0}', 'example.invalid')))
    crd, = docs(args.httproute_crd)
    schema = next(x['schema']['openAPIV3Schema'] for x in crd['spec']['versions'] if x['name'] == 'v1')
    for r in routes:
        Draft202012Validator(schema).validate(r)
    services = []
    for r in routes:
        for name, port in sorted({(b['name'], b['port']) for rule in r['spec']['rules'] for b in rule['backendRefs']}):
            namespace = r['metadata']['namespace']
            services.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'namespace': namespace, 'name': name},
                             'spec': {'clusterIP': f'192.0.2.{100 + len(services)}',
                                      'selector': {'mock-app': name}, 'ports': [{'port': port}]}})
    assert not verify_target_services(routes, services)
    assert len(verify_target_services(routes, [])) == len(services)
    (args.output / 'rendered-test-services.yaml').write_text(yaml.safe_dump_all(services, explicit_start=True))
    # Throwaway key and cert for the reserved test hostname only.
    key, cert = args.output / 'synthetic-key.pem', args.output / 'synthetic-cert.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-noenc', '-days', '7',
                    '-subj', '/CN=*.example.invalid', '-addext', 'subjectAltName=DNS:*.example.invalid',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
    fixture = {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'kubernetes.io/tls',
               'metadata': {'namespace': 'envoy-gateway', 'name': 'envoy-wildcard-tls'},
               'data': {'tls.key': b64encode(key.read_bytes()).decode(),
                        'tls.crt': b64encode(cert.read_bytes()).decode()}}
    key.unlink()
    cert.unlink()
    combined = resources + routes + services + [fixture]
    (args.output / 'no-public-opt-in.yaml').write_text(yaml.safe_dump_all(combined, explicit_start=True))
    # egctl v1.10.0's file loader drops Namespace labels. Use a separate positive
    # control which widens ONLY the dummy external HTTPS listener to All.
    positive = deepcopy(combined)
    external, = [d for d in positive if d['kind'] == 'Gateway' and d['metadata']['name'] == 'envoy-external']
    https, = [l for l in external['spec']['listeners'] if l['name'] == 'https']
    assert https['allowedRoutes']['namespaces'] == {'from': 'Selector', 'selector': {
        'matchLabels': {'gateway-access/external': 'true'}}}
    https['allowedRoutes']['namespaces'] = {'from': 'All'}
    (args.output / 'test-listener-open.yaml').write_text(yaml.safe_dump_all(positive, explicit_start=True))
    print(f'Gateway API schema verified {len(routes)} candidates; built two synthetic Envoy replay inputs')


if __name__ == '__main__':
    main()
