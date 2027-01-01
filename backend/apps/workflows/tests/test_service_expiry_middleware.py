from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from apps.agent.views import SERVICE_CUTOFF_DATE as AGENT_CUTOFF
from apps.mcp.rpc import _SERVICE_CUTOFF_DATE as MCP_CUTOFF
from apps.workflows.views import SERVICE_CUTOFF_DATE as WORKFLOW_CUTOFF


@override_settings(MCP_ACCESS_TOKEN='test-token', SERVICE_CUTOFF_DATE=AGENT_CUTOFF)
class LimitedServiceExpiryTest(APITestCase):
    def _auth(self):
        return {'HTTP_AUTHORIZATION': 'Bearer test-token'}

    def test_limited_services_are_available_on_cutoff_date(self):
        with patch('apps.mcp.rpc.timezone.localdate', return_value=MCP_CUTOFF):
            response = self.client.get('/mcp/', **self._auth())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'ok')

    def test_limited_services_return_503_after_cutoff_date(self):
        checks = (
            ('/mcp/', 'apps.mcp.rpc.timezone.localdate', MCP_CUTOFF),
            ('/api/v1/agent/models/', 'apps.agent.views.timezone.localdate', AGENT_CUTOFF),
            ('/api/v1/workflows/canvases/', 'apps.workflows.views.timezone.localdate', WORKFLOW_CUTOFF),
        )
        for path, patch_target, cutoff in checks:
            with self.subTest(path=path), patch(patch_target, return_value=cutoff + timedelta(days=1)):
                response = self.client.get(path, **self._auth())
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['code'], 'service_expired')

    def test_director_state_routes_obey_the_workflow_cutoff(self):
        canvas = '00000000-0000-0000-0000-000000000001'
        node = '00000000-0000-0000-0000-000000000002'
        root = f'/api/v1/workflows/canvases/{canvas}/'
        for method, path in [('get', f'{root}directors/{node}/'),
                             ('put', f'{root}directors/{node}/'),
                             ('post', f'{root}directors/{node}/validate/'),
                             ('get', f'{root}directors/{node}/history/'),
                             ('post', f'{root}directors/{node}/history/'),
                             ('post', f'{root}state/enable/')]:
            with self.subTest(method=method, path=path), patch(
                'apps.workflows.views.timezone.localdate', return_value=WORKFLOW_CUTOFF + timedelta(days=1)
            ):
                response = getattr(self.client, method)(path, {}, format='json')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['code'], 'service_expired')
