"""Exercise every state tool through the public registry and real state services."""
from unittest.mock import patch
from rest_framework.test import APITestCase

from apps.mcp.registry import call_tool, list_tools
from apps.mcp.errors import MCPToolError
from apps.workflows.models import WorkflowNode, WorkflowStateChange
from apps.workflows.state_auth import activate, issue_token, revoke
from apps.workflows.tests import test_director_state as fixtures

SCENE = fixtures.SCENE


class WorkflowStateToolTests(APITestCase):
    def setUp(self):
        fixtures.DirectorStateTests.setUp(self)
        self.scope = 'linknow:canvas:tools'
        activate(self.user.id, self.scope, 'tool-run')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.id, 'scope_key': self.scope, 'ui_context': {'canvas_id': str(self.canvas.id)},
        }):
            self.token = issue_token(self.user, self.canvas.id, self.scope, 'tool-run')

    payload = fixtures.DirectorStateTests.payload

    def call(self, name, **arguments):
        return call_tool('workflow.' + name, {'state_token': self.token, **arguments})

    def test_registry_lists_all_four_state_tools(self):
        names = {tool['name'] for tool in list_tools()}
        self.assertTrue({'workflow.list_director_scenes', 'workflow.read_director_scene',
                         'workflow.validate_director_scene', 'workflow.commit_director_scene'} <= names)

    def test_list_filters_out_non_director_nodes(self):
        WorkflowNode.objects.create(canvas=self.canvas, node_key='text', node_type='text')
        result = self.call('list_director_scenes')
        self.assertEqual(result['canvas_id'], str(self.canvas.id))
        self.assertEqual(result['scenes'], [{'node_id': str(self.node.id), 'title': self.node.title}])

    def test_read_returns_contract_and_revision(self):
        result = self.call('read_director_scene', node_id=str(self.node.id))
        self.assertEqual(result['scene'], SCENE)
        self.assertEqual(result['revision'], 0)
        self.assertIn('units', result['contract'])

    def test_validate_does_not_create_a_receipt(self):
        result = self.call('validate_director_scene', node_id=str(self.node.id), scene=self.payload()['scene'])
        self.assertEqual(result, {'valid': True})
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_commit_records_agent_source_and_retry_is_idempotent(self):
        arguments = {'node_id': str(self.node.id), **self.payload()}
        result = self.call('commit_director_scene', **arguments)
        self.assertEqual(result['status'], 'committed')
        self.assertEqual(self.call('commit_director_scene', **arguments), result)
        self.assertEqual(WorkflowStateChange.objects.get().source, 'agent')

    def test_stale_commit_is_a_tool_error_and_preserves_latest_scene(self):
        self.call('commit_director_scene', node_id=str(self.node.id), **self.payload())
        with self.assertRaises(MCPToolError):
            self.call('commit_director_scene', node_id=str(self.node.id), **self.payload(request_id='stale'))
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_invalid_scene_is_reported_without_partial_write(self):
        payload = self.payload()
        payload['scene']['cameras'] = []
        with self.assertRaises(MCPToolError):
            self.call('commit_director_scene', node_id=str(self.node.id), **payload)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_invalid_node_id_and_non_director_are_tool_errors(self):
        for action in ('read_director_scene', 'validate_director_scene'):
            with self.subTest(action=action), self.assertRaises(MCPToolError):
                self.call(action, node_id='not-a-uuid', scene=SCENE)
        text = WorkflowNode.objects.create(canvas=self.canvas, node_key='text', node_type='text')
        with self.assertRaises(MCPToolError):
            self.call('read_director_scene', node_id=str(text.id))

    def test_revocation_applies_to_every_tool(self):
        revoke(self.user.id, self.scope)
        for action in ('list_director_scenes', 'read_director_scene', 'validate_director_scene', 'commit_director_scene'):
            with self.subTest(action=action), self.assertRaises(MCPToolError):
                self.call(action, node_id=str(self.node.id), **self.payload())
