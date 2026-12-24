"""HTTP adapters, opt-in and restoration behave consistently with the state service."""
from copy import deepcopy
import uuid

from rest_framework.test import APITestCase

from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowStateChange
from apps.workflows.state_service import commit_scene
from . import test_director_state as fixtures

SCENE = fixtures.SCENE


class StateViewsTests(APITestCase):
    setUp = fixtures.DirectorStateTests.setUp
    payload = fixtures.DirectorStateTests.payload

    def graph_payload(self, revision=0, request_id='graph-edit'):
        return {'base_revision': revision, 'request_id': request_id, 'edges': [], 'nodes': [{
            'id': str(self.node.id), 'node_key': self.node.node_key, 'node_type': 'director',
            'config_data': deepcopy(self.node.config_data),
        }]}

    def test_state_routes_require_authentication(self):
        self.client.force_authenticate(None)
        for method, url, payload in [
            ('get', self.url, None), ('put', self.url, self.payload()),
            ('post', self.url + 'validate/', self.payload()), ('get', self.url + 'history/', None),
            ('post', self.url + 'history/', {}),
            ('post', f'/api/v1/workflows/canvases/{self.canvas.id}/state/enable/', {'base_revision': 0}),
        ]:
            with self.subTest(method=method, url=url):
                response = getattr(self.client, method)(url, payload, format='json')
                self.assertIn(response.status_code, (401, 403))
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_preflight_checks_without_saving_and_rejects_invalid_candidate(self):
        response = self.client.post(self.url + 'validate/', self.payload(), format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'valid': True})
        payload = self.payload()
        payload['scene']['activeCameraId'] = 'missing'
        self.assertEqual(self.client.post(self.url + 'validate/', payload, format='json').status_code, 400)
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_preflight_does_not_bypass_later_version_check(self):
        self.assertEqual(self.client.post(self.url + 'validate/', self.payload(), format='json').status_code, 200)
        commit_scene(self.user, self.canvas.id, self.node.id, self.payload(request_id='intervening'))
        self.assertEqual(self.client.put(self.url, self.payload(), format='json').status_code, 409)

    def test_enable_rejects_invalid_existing_scene_atomically(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        self.node.config_data['directorScene']['cameras'] = []
        self.node.save()
        response = self.client.post(f'/api/v1/workflows/canvases/{self.canvas.id}/state/enable/',
                                    {'base_revision': 0}, format='json')
        self.assertEqual(response.status_code, 400)
        self.canvas.refresh_from_db()
        self.assertFalse(self.canvas.state_revision_enforced)
        self.assertEqual(self.canvas.edit_revision, 0)

    def test_enable_rejects_old_version_even_when_already_enabled(self):
        self.canvas.edit_revision = 2
        self.canvas.save()
        response = self.client.post(f'/api/v1/workflows/canvases/{self.canvas.id}/state/enable/',
                                    {'base_revision': 1}, format='json')
        self.assertEqual(response.status_code, 409)

    def test_wrong_resource_is_rejected_by_read_and_preflight(self):
        self.node.config_data = {'type': 'text'}
        self.node.save()
        self.assertEqual(self.client.get(self.url).status_code, 400)
        self.assertEqual(self.client.post(self.url + 'validate/', self.payload(), format='json').status_code, 400)

    def test_history_contains_exact_before_after_and_can_undo_flag(self):
        first = commit_scene(self.user, self.canvas.id, self.node.id, self.payload(), source='agent')
        second = commit_scene(self.user, self.canvas.id, self.node.id, self.payload(1, 'next'))
        response = self.client.get(self.url + 'history/')
        self.assertEqual([item['id'] for item in response.data], [second['change_id'], first['change_id']])
        self.assertTrue(response.data[0]['can_undo'])
        self.assertFalse(response.data[1]['can_undo'])
        self.assertEqual(response.data[1]['source'], 'agent')
        self.assertEqual(response.data[1]['before']['scene'], SCENE)
        self.assertEqual(response.data[1]['after']['scene'], self.payload()['scene'])

    def test_history_discovers_and_restores_scene_in_graph_commit(self):
        payload = self.graph_payload()
        payload['nodes'][0]['config_data']['directorScene']['exposure'] = 1.9
        response = self.client.patch(self.graph_url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        history = self.client.get(self.url + 'history/').data
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['before']['scene'], SCENE)
        restored = self.client.post(self.url + 'history/', {
            'change_id': history[0]['id'], 'base_revision': 1, 'request_id': 'undo-graph',
        }, format='json')
        self.assertEqual(restored.status_code, 200, restored.data)
        self.node.refresh_from_db()
        self.assertEqual(self.node.config_data['directorScene'], SCENE)

    def test_history_ignores_non_scene_edits_and_other_targets(self):
        response = self.client.patch(self.graph_url, self.graph_payload(), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        other = WorkflowNode.objects.create(canvas=self.canvas, node_key='second', node_type='director',
                                            config_data={'directorScene': deepcopy(SCENE)})
        commit_scene(self.user, self.canvas.id, other.id, self.payload(1, 'other-node'))
        self.assertEqual(self.client.get(self.url + 'history/').data, [])

    def test_history_does_not_offer_undo_for_new_scene_without_before(self):
        before = {'nodes': []}
        after = {'nodes': [{'id': str(self.node.id), 'config_data': {'directorScene': SCENE}}]}
        change = WorkflowStateChange.objects.create(canvas=self.canvas, actor=self.user, request_id='new-scene',
            fingerprint='f' * 64, base_revision=0, revision=1, kind='graph', before=before, after=after)
        self.canvas.edit_revision = 1
        self.canvas.save()
        history = self.client.get(self.url + 'history/').data
        self.assertFalse(history[0]['can_undo'])
        response = self.client.post(self.url + 'history/', {'change_id': str(change.id), 'base_revision': 1,
                                                          'request_id': 'undo-new'}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_invalid_missing_and_unrelated_history_ids(self):
        for change_id in (None, '', 'invalid', str(uuid.uuid4())):
            response = self.client.post(self.url + 'history/', {'change_id': change_id, 'base_revision': 0,
                                                              'request_id': 'undo'}, format='json')
            with self.subTest(change_id=change_id):
                self.assertEqual(response.status_code, 404 if change_id and len(change_id) == 36 else 400)
        other = WorkflowNode.objects.create(canvas=self.canvas, node_key='other', node_type='director',
                                            config_data={'directorScene': SCENE})
        saved = commit_scene(self.user, self.canvas.id, other.id, self.payload())
        response = self.client.post(self.url + 'history/', {'change_id': saved['change_id'], 'base_revision': 1,
                                                          'request_id': 'undo-unrelated'}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_undo_requires_change_revision(self):
        saved = commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        response = self.client.post(self.url + 'history/', {'change_id': saved['change_id'], 'base_revision': 0,
                                                          'request_id': 'undo'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_invalid_graph_scene_rolls_back_all_changes(self):
        payload = self.graph_payload()
        payload['nodes'][0]['title'] = 'Should not persist'
        payload['nodes'][0]['config_data']['directorScene']['exposure'] = 99
        response = self.client.patch(self.graph_url, payload, format='json')
        self.assertEqual(response.status_code, 400)
        self.node.refresh_from_db()
        self.assertNotEqual(self.node.title, 'Should not persist')
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_unprotected_legacy_graph_still_saves_without_version(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        payload = self.graph_payload()
        del payload['base_revision']
        del payload['request_id']
        response = self.client.patch(self.graph_url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['edit_revision'], 0)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_metadata_retry_does_not_advance_revision(self):
        url = f'/api/v1/workflows/canvases/{self.canvas.id}/'
        payload = {'name': 'Renamed', 'base_revision': 0, 'request_id': 'rename'}
        first = self.client.patch(url, payload, format='json')
        second = self.client.patch(url, payload, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(second.data, first.data)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_node_create_and_delete_use_versioned_receipts(self):
        payload = {'canvas': str(self.canvas.id), 'node_key': 'new-text', 'node_type': 'text',
                   'title': 'Draft', 'base_revision': 0, 'request_id': 'create-node'}
        created = self.client.post('/api/v1/workflows/nodes/', payload, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data['edit_revision'], 1)
        retry = self.client.post('/api/v1/workflows/nodes/', payload, format='json')
        self.assertEqual(retry.data, created.data)
        url = f"/api/v1/workflows/nodes/{created.data['id']}/"
        self.assertEqual(self.client.delete(url, {}, format='json').status_code, 400)
        deleted = self.client.delete(url, {'base_revision': 1, 'request_id': 'delete-node'}, format='json')
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(WorkflowStateChange.objects.count(), 2)
        self.assertFalse(self.canvas.nodes.filter(node_key='new-text').exists())

    def test_cannot_move_node_to_another_canvas(self):
        other = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Other')
        response = self.client.patch(f'/api/v1/workflows/nodes/{self.node.id}/',
            {'canvas': str(other.id), 'base_revision': 0, 'request_id': 'move'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.node.refresh_from_db()
        self.assertEqual(self.node.canvas_id, self.canvas.id)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_edge_create_rejects_foreign_canvas_endpoint(self):
        other = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Other')
        foreign_node = WorkflowNode.objects.create(canvas=other, node_key='outside', node_type='text')
        response = self.client.post('/api/v1/workflows/edges/', {
            'canvas': str(self.canvas.id), 'edge_key': 'edge', 'source_node': str(self.node.id),
            'target_node': str(foreign_node.id), 'base_revision': 0, 'request_id': 'edge-create',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.canvas.edges.exists())
        self.assertFalse(WorkflowStateChange.objects.exists())
