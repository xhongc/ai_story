from copy import deepcopy
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework.exceptions import ValidationError

from apps.projects.models import Project
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowStateChange
from apps.workflows.director_contract import validate_scene
from apps.workflows.state_auth import issue_token, authorize, revoke, activate
from apps.workflows.state_service import commit_scene, StateConflict, edit_transaction
from apps.mcp.toolsets.workflow_state import handle
from apps.mcp.errors import MCPToolError


SCENE = {'version': 2, 'objects': [{'id': 'actor-1', 'assetId': 'actor_male', 'position': [0, 0, 0]}],
         'cameras': [{'id': 'camera-1', 'position': [0, 2, 5], 'fov': 50}], 'activeCameraId': 'camera-1'}


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class DirectorStateTests(APITestCase):
    def setUp(self):
        self.expiry = patch('apps.workflows.views._service_expired', return_value=False)
        self.expiry.start()
        self.addCleanup(self.expiry.stop)
        cache.clear()
        self.user = get_user_model().objects.create_user(username='state-owner')
        self.other = get_user_model().objects.create_user(username='state-other')
        self.project = Project.objects.create(user=self.user, name='State test', original_topic='Test')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user,
            name='Canvas', state_revision_enforced=True)
        self.node = WorkflowNode.objects.create(canvas=self.canvas, node_key='director', node_type='director',
            config_data={'type': 'director', 'directorScene': deepcopy(SCENE), 'keep': 'unchanged'})
        self.client.force_authenticate(self.user)
        self.url = f'/api/v1/workflows/canvases/{self.canvas.id}/directors/{self.node.id}/'
        self.graph_url = f'/api/v1/workflows/canvases/{self.canvas.id}/graph/'

    def payload(self, revision=0, request_id='request-1'):
        scene = deepcopy(SCENE)
        scene['cameras'][0]['fov'] = 65
        return {'base_revision': revision, 'request_id': request_id, 'scene': scene}

    def test_commit_and_retry_are_one_change(self):
        payload = self.payload()
        response = self.client.put(self.url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        again = self.client.put(self.url, payload, format='json')
        self.assertEqual(again.data, response.data)
        self.node.refresh_from_db()
        self.assertEqual(self.node.config_data['keep'], 'unchanged')
        self.assertEqual(self.node.config_data['directorScene']['cameras'][0]['fov'], 65)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 1)

    def test_conflict_preserves_committed_scene(self):
        self.client.put(self.url, self.payload(), format='json')
        response = self.client.put(self.url, self.payload(request_id='request-2'), format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_request_id_cannot_be_reused_for_different_content(self):
        self.client.put(self.url, self.payload(), format='json')
        payload = self.payload()
        payload['scene']['cameras'][0]['fov'] = 70
        self.assertEqual(self.client.put(self.url, payload, format='json').status_code, 409)

    def test_invalid_scene_is_atomic(self):
        payload = self.payload()
        payload['scene']['cameras'][0]['fov'] = 200
        self.assertEqual(self.client.put(self.url, payload, format='json').status_code, 400)
        self.canvas.refresh_from_db()
        self.node.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)
        self.assertEqual(self.node.config_data['directorScene'], SCENE)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_blank_request_and_missing_version_are_rejected(self):
        self.assertEqual(self.client.put(self.url, self.payload(request_id=''), format='json').status_code, 400)
        payload = self.payload()
        del payload['base_revision']
        self.assertEqual(self.client.put(self.url, payload, format='json').status_code, 409)

    def test_other_user_cannot_read_or_write(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.put(self.url, self.payload(), format='json').status_code, 404)

    def test_read_returns_consistent_state_and_contract(self):
        result = self.client.get(self.url)
        self.assertEqual(result.data['scene'], SCENE)
        self.assertEqual(result.data['revision'], 0)
        self.assertIn('assets', result.data['contract'])

    def test_undo_is_a_new_conditional_change(self):
        saved = self.client.put(self.url, self.payload(), format='json')
        response = self.client.post(self.url + 'history/', {'change_id': saved.data['change_id'],
            'base_revision': 1, 'request_id': 'undo-1'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.node.refresh_from_db()
        self.assertEqual(self.node.config_data['directorScene'], SCENE)
        self.assertEqual(response.data['revision'], 2)

    def test_undo_rejects_intervening_edit(self):
        saved = self.client.put(self.url, self.payload(), format='json')
        self.client.put(self.url, self.payload(1, 'second'), format='json')
        response = self.client.post(self.url + 'history/', {'change_id': saved.data['change_id'],
            'base_revision': 1, 'request_id': 'undo-1'}, format='json')
        self.assertEqual(response.status_code, 409)

    def test_legacy_graph_cannot_overwrite_agent_edit(self):
        self.client.put(self.url, self.payload(), format='json')
        response = self.client.patch(self.graph_url, {'nodes': [], 'edges': []}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.client.patch(self.graph_url, {'nodes': [], 'edges': [], 'base_revision': 0,
            'request_id': 'stale-graph'}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertTrue(WorkflowNode.objects.filter(pk=self.node.pk).exists())

    def test_partial_node_edit_preserves_newer_runtime_facts(self):
        from apps.workflows.serializers import WorkflowNodeSerializer
        stale = self.node
        WorkflowNode.objects.filter(pk=stale.pk).update(status='completed', latest_output={'real': True})
        serializer = WorkflowNodeSerializer(stale, data={'title': 'Only rename'}, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        stale.refresh_from_db()
        self.assertEqual(stale.status, 'completed')
        self.assertEqual(stale.latest_output, {'real': True})

    def test_node_and_metadata_writes_require_revision(self):
        url = f'/api/v1/workflows/nodes/{self.node.id}/'
        self.assertEqual(self.client.patch(url, {'title': 'old'}, format='json').status_code, 400)
        response = self.client.patch(url, {'title': 'new', 'base_revision': 0, 'request_id': 'node-edit'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['edit_revision'], 1)
        url = f'/api/v1/workflows/canvases/{self.canvas.id}/'
        response = self.client.patch(url, {'name': 'Updated', 'base_revision': 1, 'request_id': 'rename'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['edit_revision'], 2)

    def test_delete_canvas_requires_the_observed_revision(self):
        url = f'/api/v1/workflows/canvases/{self.canvas.id}/'
        self.assertEqual(self.client.delete(url, {}, format='json').status_code, 409)
        self.assertTrue(WorkflowCanvas.objects.filter(pk=self.canvas.pk).exists())
        self.assertEqual(self.client.delete(url, {'base_revision': 0}, format='json').status_code, 204)

    def test_graph_retry_returns_the_same_complete_receipt(self):
        payload = {'base_revision': 0, 'request_id': 'graph-retry', 'edges': [], 'nodes': [
            {'id': str(self.node.id), 'node_key': 'director', 'node_type': 'director', 'config_data': self.node.config_data}]}
        first = self.client.patch(self.graph_url, payload, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        repeated = self.client.patch(self.graph_url, payload, format='json')
        self.assertEqual(repeated.data, first.data)
        self.assertEqual(first.data['edit_revision'], 1)
        self.assertEqual(len(first.data['nodes']), 1)

    def test_non_object_state_payload_is_rejected(self):
        self.assertEqual(self.client.put(self.url, [], format='json').status_code, 400)

    def test_graph_cannot_forge_runtime_fields(self):
        response = self.client.patch(self.graph_url, {'base_revision': 0, 'request_id': 'graph-1', 'edges': [],
            'nodes': [{'id': str(self.node.id), 'node_key': 'director', 'node_type': 'director',
                       'status': 'completed', 'latest_output': {'fake': True}, 'config_data': self.node.config_data}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.node.refresh_from_db()
        self.assertEqual(self.node.status, 'idle')
        self.assertEqual(self.node.latest_output, {})

    def test_system_structure_writer_advances_revision(self):
        with edit_transaction(self.canvas.id, source='system', kind='materialization'):
            WorkflowNode.objects.create(canvas=self.canvas, node_key='system', node_type='text')
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 1)
        with self.assertRaises(StateConflict):
            commit_scene(self.user, self.canvas.id, self.node.id, self.payload())

    def test_enable_is_explicit_and_idempotent(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        url = f'/api/v1/workflows/canvases/{self.canvas.id}/state/enable/'
        response = self.client.post(url, {'base_revision': 0}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['revision'], 1)
        again = self.client.post(url, {'base_revision': 1}, format='json')
        self.assertEqual(again.data['revision'], 1)

    def test_token_scope_and_revocation(self):
        scope = 'linknow:canvas:test'
        request = {'user_id': self.user.id, 'scope_key': scope, 'ui_context': {'canvas_id': str(self.canvas.id)}}
        activate(self.user.id, scope, 'run-1')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value=request):
            token = issue_token(self.user, self.canvas.id, scope, 'run-1')
        self.assertEqual(authorize(token)[1].id, self.canvas.id)
        result = handle('read', {'state_token': token, 'node_id': str(self.node.id)})
        self.assertEqual(result['scene'], SCENE)
        foreign = WorkflowNode.objects.create(canvas=WorkflowCanvas.objects.create(project=self.project,
            created_by=self.user, name='Other'), node_key='other', node_type='director')
        with self.assertRaises(MCPToolError):
            handle('read', {'state_token': token, 'node_id': str(foreign.id)})
        revoke(self.user.id, scope, 'run-1')
        with self.assertRaises(MCPToolError):
            handle('read', {'state_token': token, 'node_id': str(self.node.id)})

    def test_new_run_invalidates_old_token_but_old_cleanup_preserves_new_run(self):
        scope = 'linknow:canvas:race'
        request = {'user_id': self.user.id, 'scope_key': scope, 'ui_context': {'canvas_id': str(self.canvas.id)}}
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value=request):
            activate(self.user.id, scope, 'old')
            old = issue_token(self.user, self.canvas.id, scope, 'old')
            activate(self.user.id, scope, 'new')
            new = issue_token(self.user, self.canvas.id, scope, 'new')
            self.assertIsNone(issue_token(self.user, self.canvas.id, scope, 'old'))
        revoke(self.user.id, scope, 'old')
        with self.assertRaises(ValidationError):
            authorize(old)
        self.assertEqual(authorize(new)[1].pk, self.canvas.pk)

    def test_contract_uses_json_number_and_unicode_semantics(self):
        scene = deepcopy(SCENE)
        scene['version'] = 2.0
        scene['objects'][0]['name'] = '😀' * 80
        self.assertEqual(validate_scene(scene), scene)
        scene['objects'][0]['name'] += '😀'
        with self.assertRaises(ValidationError):
            validate_scene(scene)

    def test_contract_rejects_nonfinite_bool_duplicate_and_bad_asset(self):
        for change in ('number', 'bool', 'duplicate', 'asset', 'field'):
            scene = deepcopy(SCENE)
            if change == 'number': scene['cameras'][0]['fov'] = float('inf')
            if change == 'bool': scene['cameras'][0]['fov'] = True
            if change == 'duplicate': scene['objects'][0]['id'] = 'camera-1'
            if change == 'asset': scene['objects'][0]['assetId'] = 'unknown'
            if change == 'field': scene['paid'] = True
            with self.subTest(change=change), self.assertRaises(ValidationError):
                validate_scene(scene)
