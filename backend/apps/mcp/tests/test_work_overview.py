from uuid import uuid4
from django.core import signing
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool, list_tools
from django.test import override_settings
from rest_framework.test import APITestCase
from apps.mcp.tests import test_production_status as fixtures
from apps.workflows import state_auth
from apps.workflows.models import WorkflowCanvas, WorkflowGraphProposal, WorkflowNodeRun
from apps.workflows.work_overview import read_work_overview


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class WorkOverviewTests(APITestCase):
    setUp = fixtures.ProductionStatusTests.setUp
    token = fixtures.ProductionStatusTests.token

    def overview(self, token=None, **extra):
        return call_tool('workflow.read_work_overview', {'state_token': token or self.token(), **extra})

    def test_overview_reports_bounded_facts_and_excludes_payloads(self):
        for index in range(21):
            WorkflowNodeRun.objects.create(canvas=self.canvas, node_key=f'node-{index}',
                node_type='image_generation', status='running', input_payload={'secret': 'hidden'})
        WorkflowGraphProposal.objects.create(id=uuid4(), canvas=self.canvas, surface='graph',
            base_revision=0, document={'secret': 'hidden'}, changes={})
        result = self.overview()
        self.assertEqual(result['canvas']['id'], str(self.canvas.pk))
        self.assertFalse(result['composition']['exists'])
        self.assertEqual(len(result['active_node_tasks']['items']), 20)
        self.assertTrue(result['active_node_tasks']['has_more'])
        self.assertEqual(len(result['pending_proposals']['items']), 1)
        self.assertNotIn('hidden', str(result))
        self.assertIn('local_drafts', result['coverage']['not_inspected'])
        names = {row['name'] for row in list_tools()}
        self.assertIn('workflow.read_work_overview', names)
        self.assertTrue(set(result['read_tools']).issubset(names))

    def test_scope_and_revocation(self):
        token = self.token()
        claims = signing.loads(token, salt=state_auth.SALT)
        claims['capabilities'].remove('work_overview')
        with self.assertRaises(MCPToolError):
            self.overview(signing.dumps(claims, salt=state_auth.SALT))
        with self.assertRaises(MCPToolError):
            self.overview(token, canvas_id=str(uuid4()))
        state_auth.revoke(self.user.pk, 'production', 'run')
        with self.assertRaises(MCPToolError):
            self.overview(token)

    def test_other_canvas_tasks_are_not_included_and_service_checks_ownership(self):
        from django.http import Http404
        other = WorkflowCanvas.objects.create(project=self.project, created_by=self.other, name='private')
        WorkflowNodeRun.objects.create(canvas=other, node_key='private', node_type='llm', status='blocked')
        self.assertEqual(self.overview()['blocked_node_tasks']['items'], [])
        with self.assertRaises(Http404):
            read_work_overview(self.user, other.pk)
