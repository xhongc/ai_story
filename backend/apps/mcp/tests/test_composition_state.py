from copy import deepcopy
from unittest.mock import patch

from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool, list_tools
from apps.workflows.models import WorkflowComposition, WorkflowCompositionChange, WorkflowNode
from apps.workflows.state_auth import activate, issue_token, revoke
from apps.workflows.tests.test_compositions import CompositionTests, DOCUMENT
from rest_framework.test import APITestCase


class CompositionStateTests(APITestCase):
    def setUp(self):
        CompositionTests.setUp(self)
        self.canvas.save()
        self.scope = 'linknow:canvas:composition-test'
        activate(self.user.id, self.scope, 'run')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.id, 'scope_key': self.scope, 'ui_context': {'canvas_id': str(self.canvas.id)},
        }):
            self.token = issue_token(self.user, self.canvas.id, self.scope, 'run')

    def call(self, action, **kwargs):
        return call_tool('workflow.' + action, {'state_token': self.token, **kwargs})

    def payload(self, revision=0, request_id='agent-create', document=None):
        return {'schema_version': 1, 'base_revision': revision, 'request_id': request_id,
                'document': deepcopy(document or {'name': 'Agent edit', 'portrait': False,
                                                 'tracks': [], 'clips': [], 'assets': []})}

    def seed(self):
        response = self.client.post(self.url, CompositionTests.payload(self), format='json')
        self.assertEqual(response.status_code, 201)

    def test_registry_and_absent_read_contract(self):
        names = {item['name'] for item in list_tools()}
        for action in ('read_composition', 'list_composition_assets', 'validate_composition', 'commit_composition'):
            self.assertIn('workflow.' + action, names)
        state = self.call('read_composition')
        self.assertFalse(state['exists'])
        self.assertEqual(state['contract']['document_schema']['required'], ['name', 'portrait', 'tracks', 'clips', 'assets'])
        self.assertFalse(WorkflowComposition.objects.exists())

    def test_current_canvas_also_allows_director_access_by_default(self):
        self.assertEqual(self.call('list_director_scenes')['canvas_id'], str(self.canvas.pk))

    def test_create_validate_idempotent_receipt_and_agent_history(self):
        payload = self.payload()
        self.assertTrue(self.call('validate_composition', **payload)['valid'])
        self.assertFalse(WorkflowComposition.objects.exists())
        first = self.call('commit_composition', **payload)
        self.call('commit_composition', **self.payload(1, 'second'))
        self.assertEqual(self.call('commit_composition', **payload), first)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 2)
        self.assertEqual(set(WorkflowCompositionChange.objects.values_list('origin', flat=True)), {'agent'})
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)

    def test_structural_edits_preserve_assets_and_unrelated_fields(self):
        self.seed()
        document = deepcopy(DOCUMENT)
        document['clips'][2]['fontSize'] = 40
        document['clips'][0]['start'] = 5
        document['clips'][1]['volume'] = .2
        result = self.call('commit_composition', **self.payload(1, document=document))
        self.assertEqual(result['document'], document)
        self.assertEqual(result['document']['assets'], DOCUMENT['assets'])
        self.assertEqual(WorkflowCompositionChange.objects.get(revision=1).document, DOCUMENT)

    def test_stale_and_reused_request_rejected_without_write(self):
        self.call('commit_composition', **self.payload())
        for action, payload in [('commit_composition', self.payload(request_id='stale')),
                                ('validate_composition', self.payload()),
                                ('commit_composition', self.payload(document={**self.payload()['document'], 'name': 'changed'}))]:
            with self.subTest(action=action), self.assertRaises(MCPToolError):
                self.call(action, **payload)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)

    def test_asset_url_duration_and_status_cannot_be_forged(self):
        self.seed()
        for changes in ({'url': 'https://other.example/secret.mp4'}, {'duration': 1000},
                        {'availability': 'missing', 'url': ''}, {'id': 'invented'}):
            document = deepcopy(DOCUMENT)
            document['assets'][0].update(changes)
            for action in ('validate_composition', 'commit_composition'):
                with self.subTest(changes=changes, action=action), self.assertRaises(MCPToolError):
                    self.call(action, **self.payload(1, document=document))
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)

    def test_catalog_filters_failed_nodes_and_has_stable_source_identity(self):
        node = WorkflowNode.objects.create(canvas=self.canvas, node_key='video', node_type='video',
            status='completed', latest_output={'video_url': '/storage/result.mp4', 'duration': 500})
        WorkflowNode.objects.create(canvas=self.canvas, node_key='failed', node_type='video',
            status='failed', latest_output={'video_url': '/storage/failed.mp4'})
        first = self.call('list_composition_assets')['assets']
        self.assertEqual(len(first), 1)
        self.assertEqual(first, self.call('list_composition_assets')['assets'])
        self.assertEqual(first[0]['sourceNodeId'], str(node.id))
        self.assertNotIn('duration', first[0])
        document = self.payload()['document']; document['assets'] = first
        self.call('commit_composition', **self.payload(document=document))
        node.latest_output = {'video_url': '/storage/new-result.mp4'}; node.save()
        self.assertEqual(len(self.call('list_composition_assets')['assets']), 2)

    def test_revocation_applies_to_all_tools(self):
        revoke(self.user.id, self.scope)
        for action in ('read_composition', 'list_composition_assets', 'validate_composition', 'commit_composition'):
            with self.subTest(action=action), self.assertRaises(MCPToolError):
                self.call(action, **self.payload())
        self.assertFalse(WorkflowComposition.objects.exists())

    def test_compatibility_endpoint_is_private_and_always_enabled(self):
        path = self.url + 'agent/'
        self.assertTrue(self.client.get(path).data['enabled'])
        self.assertEqual(self.client.post(path, {'enabled': False}, format='json').status_code, 400)
        self.assertTrue(self.client.post(path, {'enabled': True}, format='json').data['enabled'])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(path, {'enabled': True}, format='json').status_code, 404)

    def test_document_shape_and_media_ranges_are_validated(self):
        self.seed()
        for change in (lambda d: d['clips'][0].update(out=200),
                       lambda d: d['clips'][0].update(trackId='missing'),
                       lambda d: d.update(unrecognized=True)):
            document = deepcopy(DOCUMENT); change(document)
            with self.assertRaises(MCPToolError):
                self.call('commit_composition', **self.payload(1, document=document))
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)

    def test_read_ignores_attempt_to_select_another_canvas(self):
        from apps.workflows.models import WorkflowCanvas
        other = WorkflowCanvas.objects.create(project=self.canvas.project, created_by=self.other, name='private')
        state = self.call('read_composition', canvas_id=str(other.id))
        self.assertFalse(state['exists'])
        self.assertEqual(self.call('list_composition_assets', canvas_id=str(other.id))['canvas_id'], str(self.canvas.id))

    def test_default_grant_can_edit_composition_without_permission_switch(self):
        self.assertEqual(self.call('commit_composition', **self.payload())['revision'], 1)

    def test_source_disappearing_between_read_and_commit_is_rejected(self):
        node = WorkflowNode.objects.create(canvas=self.canvas, node_key='volatile', node_type='video',
            status='completed', latest_output={'video_url': '/storage/result.mp4'})
        document = self.payload()['document']
        document['assets'] = self.call('list_composition_assets')['assets']
        node.delete()
        with self.assertRaises(MCPToolError):
            self.call('commit_composition', **self.payload(document=document))
        self.assertFalse(WorkflowComposition.objects.exists())

    def test_default_editor_grant_includes_current_project_storyboards(self):
        self.assertEqual(self.call('read_storyboards')['project_id'], str(self.canvas.project_id))

    def test_failed_history_rolls_back_agent_commit(self):
        from django.db import DatabaseError
        self.seed()
        with patch.object(WorkflowCompositionChange.objects, 'create', side_effect=DatabaseError('history')):
            with self.assertRaises(DatabaseError):
                self.call('commit_composition', **self.payload(1, document=DOCUMENT))
        self.assertEqual(self.call('read_composition')['revision'], 1)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)
