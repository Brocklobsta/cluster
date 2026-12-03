import unittest

from migrate import compare_route, ingress_model, render, verify_target_services


class RouteTest(unittest.TestCase):
    def test_supported_rule_is_https_on_its_original_class_only(self):
        cfg = {'enabled': True, 'ingressClassName': 'internal', 'hosts': [
            {'host': 'media.${DOMAIN_0}', 'paths': [{'path': '/', 'pathType': 'Prefix'}]},
            {'host': 'emby.${DOMAIN_0}', 'paths': [{'path': '/ping', 'pathType': 'Exact'}]},
        ]}
        model = ingress_model(cfg, 'common')
        self.assertEqual(model['hosts'], ['emby.${DOMAIN_0}', 'media.${DOMAIN_0}'])
        rows = [{'target_namespace': 'media', 'name': 'emby', 'verified': True, 'blockers': [],
                 'class': 'internal', 'hosts': ['media.${DOMAIN_0}'], 'rules': [
                     {'host': 'media.${DOMAIN_0}', 'path': '/', 'path_type': 'Prefix',
                      'service': 'emby', 'port': 8096}]}]
        route, = render(rows)
        self.assertEqual(route['spec']['parentRefs'], [{'name': 'envoy-internal',
                                                        'namespace': 'envoy-gateway',
                                                        'sectionName': 'https'}])
        self.assertEqual(route['metadata']['namespace'], 'media')
        self.assertEqual(route['spec']['rules'][0]['backendRefs'], [{'name': 'emby', 'port': 8096}])
        self.assertEqual(route['spec']['rules'][0]['matches'], [{'path': {'type': 'PathPrefix', 'value': '/'}}])

    def test_auth_and_new_controller_annotations_never_get_a_backend_route(self):
        cfg = {'enabled': True, 'ingressClassName': 'external', 'hosts': [
            {'host': 'request.${DOMAIN_0}', 'paths': [{'path': '/', 'pathType': 'Prefix'}]}],
            'integrations': {'nginx': {'enabled': True, 'auth': {
                'type': 'authentik', 'externalHost': 'request.${DOMAIN_0}'}}},
            'annotations': {'nginx.ingress.kubernetes.io/new-feature': 'never emit this value'}}
        model = ingress_model(cfg, 'common')
        self.assertIn('authentik-forward-auth-unrehearsed', model['blockers'])
        self.assertIn('unsupported-annotation:nginx.ingress.kubernetes.io/new-feature', model['blockers'])
        self.assertNotIn('never emit this value', str(model))
        self.assertEqual(render([{'target_namespace': 'media', 'name': 'ombi', 'verified': True,
                                  'blockers': model['blockers']}]), [])

    def test_live_drift_neither_emits_a_route_nor_leaks_unexpected_values(self):
        cfg = {'enabled': True, 'ingressClassName': 'internal', 'hosts': [
            {'host': 'jellyfin.${DOMAIN_0}', 'paths': [{'path': '/', 'pathType': 'Prefix'}]}]}
        model = ingress_model(cfg, 'common')
        live = {'metadata': {'annotations': {'nginx.ingress.kubernetes.io/auth-url': 'private-value'}},
                'spec': {'ingressClassName': 'external', 'rules': [{'host': 'jellyfin.scope.invalid',
                          'http': {'paths': [{'path': '/', 'pathType': 'Prefix', 'backend': {'service': {
                              'name': 'jellyfin', 'port': {'number': 8096}}}}]}}],
                         'tls': [{'hosts': ['jellyfin.scope.invalid']}]}}
        observed = compare_route(model, live, 'scope.invalid', {'jellyfin': {8096}}, 'jellyfin')
        self.assertIn('ingress-class-drift', observed['blockers'])
        self.assertIn('unexpected-live-forward-auth', observed['blockers'])
        self.assertNotIn('private-value', str(observed))

    def test_render_does_not_trust_verified_bit_when_auth_or_class_is_unsafe(self):
        common = {'target_namespace': 'media', 'name': 'ombi', 'verified': True,
                  'blockers': [], 'class': 'external', 'hosts': ['request.${DOMAIN_0}'],
                  'rules': [{'host': 'request.${DOMAIN_0}', 'path': '/', 'path_type': 'Prefix',
                             'service': 'ombi', 'port': 3579}]}
        self.assertEqual(render([{**common, 'auth': {'url': 'auth-endpoint'}}]), [])
        self.assertEqual(render([{**common, 'class': 'tc-stopped'}]), [])
        self.assertEqual(render([{**common, 'rules': [{**common['rules'][0],
                                                     'path_type': 'ImplementationSpecific'}]}]), [])

    def test_target_check_requires_local_numeric_service_port_not_target_port(self):
        route = {'metadata': {'namespace': 'media'}, 'spec': {'rules': [
            {'backendRefs': [{'name': 'immich', 'port': 10323}]}]}}
        doc = {'kind': 'Service', 'metadata': {'name': 'immich', 'namespace': 'immich'},
               'spec': {'selector': {'app': 'immich'}, 'ports': [{'port': 8080, 'targetPort': 10323}]}}
        self.assertEqual(verify_target_services([route], [doc]), ['media/immich:10323'])
        doc['metadata']['namespace'] = 'media'
        self.assertEqual(verify_target_services([route], [doc]), ['media/immich:10323'])
        doc['spec']['ports'][0]['port'] = 10323
        self.assertEqual(verify_target_services([route], [doc]), [])
