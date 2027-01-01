from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4
from django.db import DatabaseError
from rest_framework.test import APITestCase
from apps.mcp.registry import call_tool, list_tools
from apps.mcp.errors import MCPToolError
from apps.workflows.tests.test_compositions import CompositionTests
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowNodeRun, WorkflowStateChange
from apps.workflows.state_auth import activate, issue_token, revoke
from apps.content.models import Storyboard
from apps.projects.models import StoryboardStateChange
from apps.projects.storyboard_state import read_storyboards


class NativeStateTests(APITestCase):
    def setUp(self):
        CompositionTests.setUp(self)
        self.canvas.state_revision_enforced = True
        self.canvas.save()
        self.project = self.canvas.project
        self.node = WorkflowNode.objects.create(canvas=self.canvas, node_key='text', node_type='text',
            title='Text', config_data={'type': 'text', 'text': 'before'}, status='completed', latest_output={'text': 'fact'})
        self.story = Storyboard.objects.create(project=self.project, sequence_number=1,
            scene_description='first', narration_text='hello', image_prompt='room')
        self.second = Storyboard.objects.create(project=self.project, sequence_number=2,
            scene_description='second', narration_text='world', image_prompt='garden')
        self.scope = 'linknow:native-tests'
        activate(self.user.pk, self.scope, 'run')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.id, 'scope_key': self.scope, 'ui_context': {'canvas_id': str(self.canvas.pk)},
        }):
            self.token = issue_token(self.user, self.canvas.pk, self.scope, 'run')

    def call(self, tool_name, **kwargs):
        return call_tool('workflow.' + tool_name, {'state_token': self.token, **kwargs})

    def payload(self, kind):
        read = self.call('read_' + kind)
        return {'document': deepcopy(read['document']), 'schema_version': 1,
                'base_revision': read['revision'], 'request_id': str(uuid4())}

    def test_proposal_requires_user_acceptance_and_partial_accept_replays(self):
        payload = self.payload('canvas_graph')
        proposal_id = payload.pop('request_id')
        node = payload['document']['nodes'][0]
        node['title'] = 'Candidate'
        extra = {**node, 'id': str(uuid4()), 'node_key': 'extra'}
        payload['document']['nodes'].append(extra)
        proposal = self.call('propose_canvas_graph', proposal_id=proposal_id, **payload)
        self.assertEqual(proposal['status'], 'pending')
        self.node.refresh_from_db()
        self.assertEqual(self.node.title, 'Text')
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/proposals/{proposal_id}/'
        self.client.force_authenticate(self.user)
        decision = {'action': 'accept', 'selection': {'nodes': [str(self.node.pk)]}}
        first = self.client.post(endpoint, decision, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(self.client.post(endpoint, decision, format='json').data, first.data)
        self.node.refresh_from_db()
        self.assertEqual(self.node.title, 'Candidate')
        self.assertFalse(self.canvas.nodes.filter(pk=extra['id']).exists())

    def test_invalid_partial_proposal_rolls_back_and_can_be_rejected(self):
        payload = self.payload('canvas_graph')
        proposal_id = payload.pop('request_id')
        node = payload['document']['nodes'][0]
        extra = {**node, 'id': str(uuid4()), 'node_key': 'extra'}
        edge = {'id': str(uuid4()), 'edge_key': 'candidate', 'source_node': node['id'],
                'target_node': extra['id'], 'source_handle': '', 'target_handle': '',
                'metadata': {}, 'is_enabled': True}
        payload['document']['nodes'].append(extra)
        payload['document']['edges'].append(edge)
        self.call('propose_canvas_graph', proposal_id=proposal_id, **payload)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/proposals/{proposal_id}/'
        self.client.force_authenticate(self.user)
        rejected_partial = self.client.post(endpoint, {'action': 'accept', 'selection': {
            'edges': [edge['id']],
        }}, format='json')
        self.assertEqual(rejected_partial.status_code, 400, rejected_partial.data)
        self.assertEqual(self.client.get(endpoint).data['status'], 'pending')
        self.assertEqual(self.canvas.state_changes.count(), 0)
        response = self.client.post(endpoint, {'action': 'reject'}, format='json')
        self.assertEqual(response.data['status'], 'rejected')
        self.assertEqual(self.client.post(endpoint, {'action': 'accept'}, format='json').status_code, 409)

    def test_composition_proposal_uses_independent_revision_and_partial_settings(self):
        from apps.workflows.composition_service import save_composition

        document = {'name': 'Original', 'portrait': False, 'tracks': [], 'clips': [], 'assets': []}
        saved = save_composition(self.user, self.canvas.pk, {
            'schema_version': 1, 'base_revision': 0, 'request_id': 'original', 'document': document,
        }, creating=True)
        proposal_id = str(uuid4())
        result = self.call('propose_composition', proposal_id=proposal_id, schema_version=1,
                           base_revision=saved['revision'], document={**document, 'name': 'Review', 'portrait': True})
        self.assertEqual(result['status'], 'pending')
        self.client.force_authenticate(self.user)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/composition/proposals/{proposal_id}/'
        response = self.client.post(endpoint, {'action': 'accept', 'selection': {'settings': ['name']}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        current = self.call('read_composition')
        self.assertEqual(current['document'], {**document, 'name': 'Review'})
        self.assertEqual(current['revision'], saved['revision'] + 1)
        graph = self.call('read_canvas_graph')
        self.assertEqual(graph['revision'], self.canvas.edit_revision)
        self.assertEqual(graph['canvas'], {
            'name': self.canvas.name, 'description': self.canvas.description,
            'project_id': str(self.canvas.project_id), 'status': self.canvas.status,
        })

    def test_director_proposal_is_node_scoped_and_accepts_selected_camera(self):
        from apps.workflows.tests.test_director_state import SCENE

        self.node.node_type = 'director'
        self.node.config_data = {'type': 'director', 'directorScene': deepcopy(SCENE)}
        self.node.save(update_fields=['node_type', 'config_data'])
        state = self.call('read_director_scene', node_id=str(self.node.pk))
        candidate = deepcopy(state['scene'])
        camera = candidate['cameras'][0]
        second = {**camera, 'id': 'candidate-camera'}
        camera['fov'] = 68
        candidate['cameras'].append(second)
        candidate['activeCameraId'] = second['id']
        proposal_id = str(uuid4())
        result = self.call('propose_director_scene', node_id=str(self.node.pk), proposal_id=proposal_id,
                           schema_version=1, base_revision=state['revision'], scene=candidate)
        self.assertEqual(result['status'], 'pending')
        self.client.force_authenticate(self.user)
        base = f'/api/v1/workflows/canvases/{self.canvas.pk}/directors/'
        suffix = f'/proposals/{proposal_id}/'
        decision = {'action': 'accept', 'selection': {'cameras': [camera['id']]}}
        self.assertEqual(self.client.post(base + str(uuid4()) + suffix, decision, format='json').status_code, 404)
        receipt = self.client.post(base + str(self.node.pk) + suffix, decision, format='json')
        self.assertEqual(receipt.status_code, 200, receipt.data)
        after = self.call('read_director_scene', node_id=str(self.node.pk))
        self.assertEqual(after['scene']['cameras'], [camera])
        self.assertEqual(after['scene']['activeCameraId'], state['scene']['activeCameraId'])
        self.assertEqual(after['revision'], state['revision'] + 1)

    def test_storyboard_deletion_requires_proposal_acceptance(self):
        payload = self.payload('storyboards')
        removed = payload['document']['storyboards'].pop()['id']
        with self.assertRaises(MCPToolError):
            self.call('commit_storyboards', **payload)
        proposal_id = payload.pop('request_id')
        self.call('propose_storyboards', proposal_id=proposal_id, **payload)
        self.assertTrue(Storyboard.objects.filter(pk=removed).exists())
        self.client.force_authenticate(self.user)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/storyboards/proposals/{proposal_id}/'
        from apps.content.models import CameraMovement

        movement = CameraMovement.objects.create(storyboard_id=removed)
        blocked = self.client.post(endpoint, {'action': 'accept'}, format='json')
        self.assertEqual(blocked.status_code, 409, blocked.data)
        current = self.call('read_storyboards')
        with self.assertRaisesRegex(MCPToolError, '关联产物或运镜'):
            self.call('propose_storyboards', **{
                **payload, 'proposal_id': str(uuid4()), 'base_revision': current['revision'],
            })
        self.assertTrue(Storyboard.objects.filter(pk=removed).exists())
        movement.delete()
        response = self.client.post(endpoint, {'action': 'accept'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Storyboard.objects.filter(pk=removed).exists())

    def test_storyboard_proposal_revalidates_partial_sequence_swap(self):
        payload = self.payload('storyboards')
        proposal_id = payload.pop('request_id')
        first, second = payload['document']['storyboards']
        first['sequence_number'], second['sequence_number'] = second['sequence_number'], first['sequence_number']
        proposal = self.call('propose_storyboards', proposal_id=proposal_id, **payload)
        self.assertEqual(proposal['status'], 'pending')
        self.client.force_authenticate(self.user)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/storyboards/proposals/{proposal_id}/'
        response = self.client.post(endpoint, {'action': 'accept', 'selection': {'storyboards': [first['id']]}}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.client.get(endpoint).data['status'], 'pending')
        self.assertEqual(self.call('read_storyboards')['revision'], payload['base_revision'])
        response = self.client.post(endpoint, {'action': 'accept'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.call('read_storyboards')['document']['storyboards'][0]['id'], second['id'])

    def test_canvas_event_feed_replays_commits_once(self):
        from apps.workflows.composition_service import save_composition

        self.client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/events/'
        payload = self.payload('canvas_graph')
        payload['document']['nodes'][0]['title'] = 'Event title'
        receipt = self.call('commit_canvas_graph', **payload)
        self.assertEqual(self.call('commit_canvas_graph', **payload), receipt)
        page = self.client.get(url).data
        self.assertEqual(len(page['events']), 1)
        self.assertEqual(page['events'][0]['revision'], receipt['revision'])
        self.assertEqual(str(page['events'][0]['change_id']), receipt['change_id'])
        save_composition(self.user, self.canvas.pk, {
            'schema_version': 1, 'base_revision': 0, 'request_id': 'event-timeline',
            'document': {'name': 'Timeline', 'portrait': False, 'tracks': [], 'clips': [], 'assets': []},
        }, creating=True)
        following = self.client.get(url, {'after': page['next_cursor']}).data
        self.assertEqual([event['kind'] for event in following['events']], ['composition'])
        self.assertEqual(self.client.get(url, {'after': following['next_cursor']}).data['events'], [])
        self.assertEqual(self.client.get(url, {'after': '-1'}).status_code, 400)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_storyboard_event_feed_is_project_scoped_and_replays_once(self):
        payload = self.payload('storyboards')
        payload['document']['storyboards'][0]['scene_description'] = 'Event scene'
        receipt = self.call('commit_storyboards', **payload)
        self.assertEqual(self.call('commit_storyboards', **payload), receipt)
        sibling = WorkflowCanvas.objects.create(
            project=self.project, created_by=self.user, name='Sibling',
        )
        self.client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/storyboards/events/'
        sibling_url = f'/api/v1/workflows/canvases/{sibling.pk}/state/storyboards/events/'
        page = self.client.get(url).data
        self.assertEqual(len(page['events']), 1)
        self.assertEqual(page['events'][0]['revision'], receipt['revision'])
        self.assertEqual(self.client.get(sibling_url).data, page)
        self.assertEqual(self.client.get(url, {'after': page['next_cursor']}).data['events'], [])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_failed_canvas_event_rolls_back_graph_and_history(self):
        from apps.workflows.graph_state import commit_graph

        payload = self.payload('canvas_graph')
        payload['document']['nodes'][0]['title'] = 'Uncommitted title'
        with patch('apps.workflows.models.WorkflowCanvasEvent.objects.create', side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                commit_graph(self.user, self.canvas.pk, payload)
        self.node.refresh_from_db()
        self.canvas.refresh_from_db()
        self.assertEqual(self.node.title, 'Text')
        self.assertEqual(self.canvas.edit_revision, payload['base_revision'])
        self.assertFalse(self.canvas.state_changes.exists())

    def test_six_tools_registered(self):
        names = {tool['name'] for tool in list_tools()}
        for noun in ('canvas_graph', 'storyboards'):
            for verb in ('read', 'validate', 'commit'):
                self.assertIn(f'workflow.{verb}_{noun}', names)

    def test_node_capabilities_match_http_without_executing(self):
        from apps.models.models import ModelProvider

        enabled = ModelProvider.objects.create(name='Catalog fixture', model_name='catalog-active',
                                               provider_type='llm', api_key='fixture-secret')
        disabled = ModelProvider.objects.create(name='Disabled fixture', model_name='catalog-disabled',
                                                provider_type='llm', is_active=False)
        result = self.call('read_node_capabilities')
        marketplace = self.client.get('/api/v1/ai/models')
        self.assertEqual(marketplace.status_code, 200)
        marketplace_ids = {row['id'] for row in marketplace.data['chat']}
        models = {row['id']: row for row in result['models'] if row['provider_type'] == 'llm'}
        self.assertEqual(models.keys(), marketplace_ids)
        self.assertNotIn(str(disabled.pk), models)
        self.assertEqual(set(models[str(enabled.pk)]),
                         {'id', 'name', 'model_name', 'provider_type', 'capabilities', 'video_limits'})
        response = self.client.get(f'/api/v1/workflows/canvases/{self.canvas.pk}/node-capabilities/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(result, response.data)
        detail = self.call('read_node_capabilities', node_id=str(self.node.pk))
        self.assertEqual(detail['contract']['node_type'], 'rewrite')
        self.assertFalse(WorkflowNodeRun.objects.exists())

    def test_node_capability_read_respects_expired_grant(self):
        revoke(self.user.pk, self.scope, 'run')
        with self.assertRaises(MCPToolError):
            self.call('read_node_capabilities')

    def test_graph_node_index_paginates_without_document_and_checks_revision(self):
        WorkflowNode.objects.bulk_create([
            WorkflowNode(canvas=self.canvas, node_key=f'index-{i}', node_type='text', title=f'Node {i}')
            for i in range(50)
        ])
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/'
        first = self.call('read_canvas_graph', view='node_index')
        self.assertEqual(len(first['items']), 50)
        self.assertEqual(first['next_offset'], 50)
        self.assertNotIn('document', first)
        self.assertNotIn('config_data', first['items'][0])
        self.assertEqual(self.client.get(endpoint, {'view': 'node_index'}).data, first)
        continuation = {'view': 'node_index', 'offset': 50, 'revision': first['revision']}
        second = self.call('read_canvas_graph', **continuation)
        self.assertEqual(len(second['items']), 1)
        self.assertNotIn(second['items'][0]['id'], {node['id'] for node in first['items']})
        self.assertIsNone(second['next_offset'])
        self.assertEqual(self.client.get(endpoint, continuation).data, second)
        WorkflowCanvas.objects.filter(pk=self.canvas.pk).update(edit_revision=first['revision'] + 1)
        self.assertEqual(self.client.get(endpoint, continuation).status_code, 409)
        with self.assertRaises(MCPToolError):
            self.call('read_canvas_graph', **continuation)
        revoke(self.user.pk, self.scope, 'run')
        with self.assertRaises(MCPToolError):
            self.call('read_canvas_graph', view='node_index')

    def test_node_index_payload_stays_bounded_at_graph_capacity(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        WorkflowNode.objects.bulk_create([
            WorkflowNode(
                canvas=self.canvas, node_key=f'capacity-{i}', node_type='text',
                title=f'Node {i}', config_data={'text': 'fixture ' * 128},
            )
            for i in range(1999)
        ], batch_size=200)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/'
        full = self.client.get(endpoint)
        with CaptureQueriesContext(connection) as queries:
            first = self.client.get(endpoint, {'view': 'node_index'})
            last = self.client.get(endpoint, {
                'view': 'node_index', 'offset': 1950, 'revision': first.data['revision'],
            })
        table = WorkflowNode._meta.db_table
        node_queries = [query['sql'].upper() for query in queries if table in query['sql']]
        self.assertEqual(len(node_queries), 2)
        for sql in node_queries:
            self.assertIn('LIMIT 51', sql)
            self.assertNotIn('CONFIG_DATA', sql)
        self.assertIn('OFFSET 1950', node_queries[1])
        self.assertEqual((full.status_code, first.status_code, last.status_code), (200, 200, 200))
        self.assertEqual(len(full.data['document']['nodes']), 2000)
        self.assertEqual(len(first.data['items']), 50)
        self.assertEqual(len(last.data['items']), 50)
        self.assertIsNone(last.data['next_offset'])
        self.assertLess(len(first.content), len(full.content) / 100)
        self.assertLess(len(last.content), len(full.content) / 100)

    def test_graph_roundtrip_and_idempotent_receipt(self):
        payload = self.payload('canvas_graph')
        payload['document']['nodes'][0]['config_data']['text'] = 'after'
        self.assertTrue(self.call('validate_canvas_graph', **payload)['valid'])
        self.assertFalse(WorkflowStateChange.objects.exists())
        first = self.call('commit_canvas_graph', **payload)
        self.assertEqual(first['revision'], 1)
        self.assertEqual(self.call('commit_canvas_graph', **payload), first)
        self.node.refresh_from_db()
        self.assertEqual(self.node.config_data['text'], 'after')
        self.assertEqual(self.node.latest_output, {'text': 'fact'})
        self.assertEqual(WorkflowStateChange.objects.get().source, 'agent')

    def test_graph_stale_invalid_and_active_tasks_never_write(self):
        payload = self.payload('canvas_graph')
        for change in (lambda p: p.update(base_revision=99),
                       lambda p: p['document']['nodes'][0].update(status='completed'),
                       lambda p: p['document']['nodes'].append(deepcopy(p['document']['nodes'][0]))):
            candidate = deepcopy(payload); change(candidate)
            with self.assertRaises(MCPToolError):
                self.call('commit_canvas_graph', **candidate)
        run = WorkflowNodeRun.objects.create(canvas=self.canvas, node=self.node, node_type='text', status='queued')
        with self.assertRaises(MCPToolError):
            self.call('commit_canvas_graph', **payload)
        run.delete()
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_graph_can_add_rewire_and_reject_cycle(self):
        payload = self.payload('canvas_graph')
        new = deepcopy(payload['document']['nodes'][0]); new.update(id=str(uuid4()), node_key='second')
        payload['document']['nodes'].append(new)
        edge = {'id': str(uuid4()), 'edge_key': 'edge', 'source_node': str(self.node.id), 'target_node': new['id'],
                'source_handle': '', 'target_handle': '', 'metadata': {}, 'is_enabled': True}
        payload['document']['edges'].append(edge)
        self.call('commit_canvas_graph', **payload)
        self.assertEqual(self.canvas.nodes.count(), 2)
        payload = self.payload('canvas_graph')
        payload['document']['edges'].append({**edge, 'id': str(uuid4()), 'edge_key': 'cycle',
                                            'source_node': new['id'], 'target_node': str(self.node.id)})
        with self.assertRaises(MCPToolError):
            self.call('commit_canvas_graph', **payload)
        self.assertEqual(self.canvas.edges.count(), 1)

    def test_foreign_node_id_cannot_be_stolen(self):
        other = WorkflowCanvas.objects.create(project=self.project, created_by=self.other, name='other')
        node = WorkflowNode.objects.create(canvas=other, node_key='foreign', node_type='text')
        payload = self.payload('canvas_graph'); payload['document']['nodes'][0]['id'] = str(node.pk)
        with self.assertRaises(MCPToolError):
            self.call('commit_canvas_graph', **payload)
        self.assertTrue(other.nodes.filter(pk=node.pk).exists())

    def test_storyboard_reorder_preserves_ids_metadata_and_stage_output(self):
        self.story.generation_metadata = {'model': 'original'}; self.story.save()
        payload = self.payload('storyboards')
        payload['document']['storyboards'][0]['sequence_number'] = 2
        payload['document']['storyboards'][1]['sequence_number'] = 1
        payload['document']['storyboards'][0]['narration_text'] = 'new'
        self.assertTrue(self.call('validate_storyboards', **payload)['valid'])
        first = self.call('commit_storyboards', **payload)
        self.assertEqual(self.call('commit_storyboards', **payload), first)
        self.story.refresh_from_db()
        self.assertEqual(self.story.sequence_number, 2)
        self.assertEqual(self.story.narration_text, 'new')
        self.assertEqual(self.story.generation_metadata, {'model': 'original'})
        self.assertEqual(StoryboardStateChange.objects.get().source, 'agent')
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_add_storyboard_through_shared_candidate(self):
        payload = self.payload('storyboards')
        rows = payload['document']['storyboards']
        identity = str(uuid4())
        rows.append({**rows[0], 'id': identity, 'sequence_number': 3})
        self.assertTrue(self.call('validate_storyboards', **payload)['valid'])
        self.assertFalse(Storyboard.objects.filter(pk=identity).exists())
        committed = self.call('commit_storyboards', **payload)
        self.assertEqual(self.call('commit_storyboards', **payload), committed)
        self.assertEqual(Storyboard.objects.get(pk=identity).project_id, self.story.project_id)

    def test_system_or_legacy_updates_invalidate_storyboard_revision(self):
        payload = self.payload('storyboards')
        Storyboard.objects.filter(pk=self.story.pk).update(narration_text='system')
        with self.assertRaises(MCPToolError):
            self.call('commit_storyboards', **payload)
        self.assertFalse(StoryboardStateChange.objects.exists())

    def test_storyboard_candidate_rejects_deletion_bad_time_and_foreign_ids(self):
        for change in (lambda d: d['storyboards'].pop(),
                       lambda d: d['storyboards'][0].update(duration_seconds=-1),
                       lambda d: d['storyboards'][0].update(id=str(uuid4())),
                       lambda d: d['storyboards'][0].update(generation_metadata={'fake': True}),
                       lambda d: d['storyboards'][0].update(sequence_number=2)):
            payload = self.payload('storyboards'); change(payload['document'])
            with self.assertRaises(MCPToolError):
                self.call('commit_storyboards', **payload)
        self.assertFalse(StoryboardStateChange.objects.exists())

    def test_storyboard_history_failure_rolls_back_reorder(self):
        payload = self.payload('storyboards')
        payload['document']['storyboards'][0]['narration_text'] = 'rollback'
        with patch.object(StoryboardStateChange.objects, 'create', side_effect=DatabaseError('history')):
            with self.assertRaises(DatabaseError):
                self.call('commit_storyboards', **payload)
        self.story.refresh_from_db()
        self.assertEqual(self.story.narration_text, 'hello')
        self.assertEqual(self.story.sequence_number, 1)

    def test_all_tools_recheck_revocation(self):
        payloads = {noun: self.payload(noun) for noun in ('canvas_graph', 'storyboards')}
        revoke(self.user.pk, self.scope)
        for noun, payload in payloads.items():
            with self.assertRaises(MCPToolError):
                self.call(f'list_{noun}_history')
            for verb in ('read', 'validate', 'commit'):
                with self.assertRaises(MCPToolError):
                    self.call(verb + '_' + noun, **payload)

    def test_http_state_privacy_and_history(self):
        root = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/'
        graph = self.client.get(root + 'graph/')
        self.assertEqual(graph.status_code, 200)
        project = {'id': str(self.project.pk), 'name': self.project.name,
                   'description': self.project.description, 'status': self.project.status}
        self.assertEqual(graph.json()['project'], project)
        self.assertEqual(self.call('read_canvas_graph')['project'], project)
        self.call('commit_storyboards', **self.payload('storyboards'))
        self.call('commit_canvas_graph', **self.payload('canvas_graph'))
        for section, noun in [('graph', 'canvas_graph'), ('storyboards', 'storyboards')]:
            rows = self.client.get(root + f'{section}/history/').json()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows, self.call(f'list_{noun}_history')['changes'])
        self.client.force_authenticate(self.other)
        for path in ('graph/', 'storyboards/', 'capabilities/', 'storyboards/history/'):
            self.assertEqual(self.client.get(root + path).status_code, 404)

    def test_project_asset_binding_replacement_checks_revision_and_access(self):
        from apps.prompts.models import GlobalVariable

        asset = GlobalVariable.objects.create(key='owned', scope='user', created_by=self.user)
        private = GlobalVariable.objects.create(key='private', scope='user', created_by=self.other)
        url = f'/api/v1/projects/projects/{self.project.pk}/asset_bindings/'
        initial = self.client.get(url).json()
        payload = {'asset_ids': [str(asset.pk)] * 2, 'base_revision': initial['revision'],
                   'request_id': str(uuid4())}
        saved = self.client.patch(url, payload, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['count'], 1)
        self.assertEqual(self.client.patch(url, {'asset_ids': [], 'base_revision': initial['revision']},
                                           format='json').status_code, 409)
        self.assertEqual(self.client.patch(url, {'asset_ids': [str(private.pk)],
                                                 'base_revision': saved.data['revision']},
                                           format='json').status_code, 400)
        self.assertEqual(self.client.get(url).json(), saved.json())
        self.assertEqual(self.client.patch(url, {'asset_ids': []}, format='json').status_code, 200)
        rebound = self.client.patch(url, {'asset_ids': [str(asset.pk)]}, format='json').json()
        self.assertNotEqual(rebound['revision'], saved.data['revision'])
        self.assertEqual(self.client.patch(url, payload, format='json').json(), saved.json())
        self.assertEqual(self.client.patch(url, {**payload, 'asset_ids': []}, format='json').status_code, 409)
        self.assertEqual(self.client.get(url).json(), rebound)

    def test_agent_asset_binding_commit_preserves_inaccessible_bindings(self):
        from apps.projects.models import ProjectAssetBinding
        from apps.prompts.models import GlobalVariable

        private = GlobalVariable.objects.create(key='private', scope='user', created_by=self.other)
        asset = GlobalVariable.objects.create(key='owned', scope='user', created_by=self.user)
        ProjectAssetBinding.objects.create(project=self.project, asset=private)
        payload = {'base_revision': self.call('list_project_assets')['revision'],
                   'request_id': str(uuid4()), 'asset_ids': [str(asset.pk)]}
        with self.assertRaises(MCPToolError):
            self.call('commit_project_asset_bindings', **payload)
        with self.assertRaises(MCPToolError):
            self.call('list_project_assets', bound_only=False)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.pk, 'scope_key': self.scope, 'project_asset_bindings_authorized': True,
            'ui_context': {'canvas_id': str(self.canvas.pk)},
        }):
            self.token = issue_token(self.user, self.canvas.pk, self.scope, 'run')
        available = self.call('list_project_assets', bound_only=False)
        candidates = {row['id']: row for row in available['results']}
        self.assertNotIn(str(private.pk), candidates)
        self.assertFalse(candidates[str(asset.pk)]['is_bound'])
        self.assertEqual(available['revision'], payload['base_revision'])
        saved = self.call('commit_project_asset_bindings', **payload)
        self.assertEqual(self.call('commit_project_asset_bindings', **payload), saved)
        self.assertEqual(self.call('list_project_assets')['revision'], saved['revision'])
        self.assertCountEqual(self.project.asset_bindings.values_list('asset_id', flat=True), [private.pk, asset.pk])
        revoke(self.user.pk, self.scope)
        with self.assertRaises(MCPToolError):
            self.call('commit_project_asset_bindings', **payload)

    def test_project_asset_catalog_is_scoped_to_authorized_bindings(self):
        from apps.projects.models import ProjectAssetBinding
        from apps.prompts.models import GlobalVariable

        asset = GlobalVariable.objects.create(key='bound', scope='user', created_by=self.user)
        private = GlobalVariable.objects.create(key='private', scope='user', created_by=self.other)
        GlobalVariable.objects.create(key='unbound', scope='user', created_by=self.user)
        for row in (asset, private):
            ProjectAssetBinding.objects.create(project=self.project, asset=row)
        catalog = self.call('list_project_assets')
        self.assertEqual([row['id'] for row in catalog['results']], [str(asset.pk)])
        self.assertTrue(catalog['results'][0]['is_bound'])
        self.assertEqual(self.call('list_project_assets', offset=1)['results'], [])
        endpoint = f'/api/v1/projects/projects/{self.project.pk}/available_assets/'
        http = self.client.get(endpoint, {'bound_only': 'true'}).json()
        self.assertEqual([row['id'] for row in http['results']], [str(asset.pk)])
        revoke(self.user.pk, self.scope)
        with self.assertRaises(MCPToolError):
            self.call('list_project_assets')

    def test_project_delete_proposal_requires_current_owner_approval(self):
        from apps.projects.models import Project

        root = '/api/v1/projects/projects/'
        proposal_id = str(uuid4())
        endpoint = f'{root}delete-proposals/{proposal_id}/'
        metadata = self.call('read_project_metadata')
        proposal = self.call('propose_project_delete', proposal_id=proposal_id,
                             base_revision=metadata['revision'])
        self.assertEqual(proposal['status'], 'pending')
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(endpoint, {'action': 'accept'}, format='json').status_code, 404)
        self.client.force_authenticate(self.user)
        self.project.name = 'Changed before approval'
        self.project.save()
        self.assertEqual(self.client.post(endpoint, {'action': 'accept'}, format='json').status_code, 409)
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        proposal_id = str(uuid4())
        self.call('propose_project_delete', proposal_id=proposal_id,
                  base_revision=self.call('read_project_metadata')['revision'])
        endpoint = f'{root}delete-proposals/{proposal_id}/'
        approved = self.client.post(endpoint, {'action': 'accept'}, format='json')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['status'], 'accepted')
        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())
        self.assertEqual(self.client.post(endpoint, {'action': 'accept'}, format='json').data, approved.data)

    def test_project_delete_replays_receipt_after_removal(self):
        endpoint = f'/api/v1/projects/projects/{self.project.pk}/'
        revision = self.client.get(endpoint + 'metadata/').json()['revision']
        payload = {'base_revision': revision, 'request_id': str(uuid4())}
        stale = {**payload, 'base_revision': 'stale'}
        self.assertEqual(self.client.delete(endpoint, stale, format='json').status_code, 409)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').status_code, 204)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').status_code, 204)
        self.assertEqual(self.client.delete(endpoint, stale, format='json').status_code, 409)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').status_code, 404)

    def test_project_create_replays_original_receipt(self):
        from apps.projects.models import Project

        endpoint = '/api/v1/projects/projects/'
        payload = {'name': 'New project', 'original_topic': 'Example', 'request_id': str(uuid4())}
        first = self.client.post(endpoint, payload, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        second = self.client.post(endpoint, payload, format='json')
        self.assertEqual(first.json(), second.json())
        self.assertEqual(Project.objects.filter(user=self.user, name=payload['name']).count(), 1)
        self.assertEqual(self.client.post(endpoint, {**payload, 'name': 'Other'}, format='json').status_code, 409)
        Project.objects.get(pk=first.data['id']).delete()
        self.assertEqual(self.client.post(endpoint, payload, format='json').status_code, 409)

    def test_project_metadata_checks_revision_and_replays_receipt(self):
        endpoint = f'/api/v1/projects/projects/{self.project.pk}/metadata/'
        before = self.client.get(endpoint).json()
        payload = {'base_revision': before['revision'], 'request_id': str(uuid4()),
                   'document': {'name': 'Renamed project', 'description': 'Updated description'}}
        saved = self.client.put(endpoint, payload, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['name'], 'Renamed project')
        self.assertEqual(self.client.put(endpoint, payload, format='json').json(), saved.json())
        stale = {**payload, 'request_id': str(uuid4())}
        self.assertEqual(self.client.put(endpoint, stale, format='json').status_code, 409)
        self.assertEqual(self.client.get(endpoint).json(), saved.json())
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.put(endpoint, payload, format='json').status_code, 404)

    def test_project_metadata_mcp_requires_explicit_grant(self):
        before = self.call('read_project_metadata')
        payload = {'base_revision': before['revision'], 'request_id': str(uuid4()),
                   'document': {'name': 'Agent project name', 'description': 'Agent description'}}
        with self.assertRaises(MCPToolError):
            self.call('commit_project_metadata', **payload)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.pk, 'scope_key': self.scope, 'project_metadata_authorized': True,
            'ui_context': {'canvas_id': str(self.canvas.pk)},
        }):
            self.token = issue_token(self.user, self.canvas.pk, self.scope, 'run')
        saved = self.call('commit_project_metadata', **payload)
        self.assertEqual(self.call('commit_project_metadata', **payload), saved)
        endpoint = f'/api/v1/projects/projects/{self.project.pk}/metadata/'
        self.assertEqual(self.client.get(endpoint).json(), saved)
        events = self.client.get(endpoint + 'events/').json()
        self.assertEqual([event['kind'] for event in events['events']], ['project_metadata'])
        self.assertEqual(self.client.get(endpoint + 'events/', {'after': events['next_cursor']}).json()['events'], [])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(endpoint + 'events/').status_code, 404)
        revoke(self.user.pk, self.scope)
        with self.assertRaises(MCPToolError):
            self.call('commit_project_metadata', **payload)

    def test_canvas_metadata_uses_shared_versioned_commit(self):
        payload = self.payload('canvas_graph')
        payload['canvas_metadata'] = {'name': 'Renamed canvas', 'description': 'Updated description'}
        self.assertTrue(self.call('validate_canvas_graph', **payload)['valid'])
        committed = self.call('commit_canvas_graph', **payload)
        self.assertEqual(committed['document'], payload['document'])
        self.assertEqual(self.call('commit_canvas_graph', **payload), committed)
        root = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/'
        self.assertEqual(self.client.get(root).data['canvas']['name'], 'Renamed canvas')
        stale = {**payload, 'request_id': str(uuid4())}
        self.assertEqual(self.client.put(root, stale, format='json').status_code, 409)
        fresh = {**stale, 'base_revision': committed['revision'],
                 'canvas_metadata': {'name': 'HTTP rename', 'description': ''}}
        self.assertEqual(self.client.put(root, fresh, format='json').status_code, 200)
        self.assertEqual(self.call('read_canvas_graph')['canvas']['name'], 'HTTP rename')
        rename = {'name': '  Linknow rename  ', 'base_revision': committed['revision'] + 1,
                  'request_id': str(uuid4())}
        endpoint = root.removesuffix('state/graph/')
        response = self.client.patch(endpoint, rename, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.patch(endpoint, rename, format='json').data, response.data)
        self.assertEqual(self.call('read_canvas_graph')['canvas']['name'], 'Linknow rename')

    def test_canvas_create_request_can_be_retried_without_recreating(self):
        endpoint = '/api/v1/workflows/canvases/'
        payload = {'project': str(self.project.pk), 'name': 'New canvas', 'request_id': str(uuid4())}
        created = self.client.post(endpoint, payload, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        identity = created.data['id']
        self.assertEqual(self.client.post(endpoint, payload, format='json').data['id'], identity)
        self.assertEqual(self.client.post(endpoint, {**payload, 'name': 'Other'}, format='json').status_code, 409)
        WorkflowCanvas.objects.get(pk=identity).delete()
        self.assertEqual(self.client.post(endpoint, payload, format='json').status_code, 409)

    def test_canvas_delete_proposal_requires_owner_approval(self):
        proposal_id = str(uuid4())
        proposal = self.call('propose_canvas_delete', proposal_id=proposal_id,
                             base_revision=self.canvas.edit_revision)
        self.assertEqual(proposal['status'], 'pending')
        self.assertTrue(WorkflowCanvas.objects.filter(pk=self.canvas.pk).exists())
        endpoint = f'/api/v1/workflows/canvas-delete-proposals/{proposal_id}/'
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(endpoint, {'action': 'accept'}, format='json').status_code, 404)
        self.client.force_authenticate(self.user)
        approved = self.client.post(endpoint, {'action': 'accept'}, format='json')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['status'], 'accepted')
        self.assertFalse(WorkflowCanvas.objects.filter(pk=self.canvas.pk).exists())
        self.assertEqual(self.client.post(endpoint, {'action': 'accept'}, format='json').data, approved.data)

    def test_canvas_delete_replays_receipt_after_removal(self):
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/'
        payload = {'base_revision': self.canvas.edit_revision, 'request_id': str(uuid4())}
        stale = {**payload, 'base_revision': self.canvas.edit_revision + 1}
        self.assertEqual(self.client.delete(endpoint, stale, format='json').status_code, 409)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').status_code, 204)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').status_code, 204)
        self.assertEqual(self.client.delete(endpoint, stale, format='json').status_code, 409)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').status_code, 404)

    def test_agent_can_create_one_project_per_explicit_grant(self):
        from apps.projects.models import Project

        arguments = {'name': 'Agent project', 'original_topic': 'Example'}
        with self.assertRaises(MCPToolError):
            self.call('create_project', **arguments)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.pk, 'scope_key': self.scope,
            'ui_context': {'canvas_id': str(self.canvas.pk)}, 'project_create_request_id': uuid4().hex,
        }):
            self.token = issue_token(self.user, self.canvas.pk, self.scope, 'run')
        result = self.call('create_project', **arguments)
        self.assertEqual(self.call('create_project', **arguments), result)
        self.assertEqual(Project.objects.get(pk=result['id']).user_id, self.user.pk)
        with self.assertRaises(MCPToolError):
            self.call('create_project', **{**arguments, 'name': 'Second'})
        revoke(self.user.pk, self.scope)
        with self.assertRaises(MCPToolError):
            self.call('create_project', **arguments)

    def test_agent_can_create_one_canvas_per_explicit_grant(self):
        with self.assertRaises(MCPToolError):
            self.call('create_canvas', name='New')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.pk, 'scope_key': self.scope,
            'ui_context': {'canvas_id': str(self.canvas.pk)}, 'canvas_create_request_id': uuid4().hex,
        }):
            self.token = issue_token(self.user, self.canvas.pk, self.scope, 'run')
        result = self.call('create_canvas', name='New')
        self.assertEqual(self.call('create_canvas', name='New'), result)
        self.assertEqual(WorkflowCanvas.objects.get(pk=result['id']).project_id, self.canvas.project_id)
        with self.assertRaises(MCPToolError):
            self.call('create_canvas', name='Other')
        revoke(self.user.pk, self.scope)
        with self.assertRaises(MCPToolError):
            self.call('create_canvas', name='New')

    def test_legacy_ui_requires_revision_once_storyboards_enabled(self):
        self.project.storyboard_state_enforced = True; self.project.save()
        url = f'/api/v1/projects/projects/{self.project.pk}/update_storyboard/'
        body = {'storyboard_id': str(self.story.pk), 'narration_text': 'ui'}
        self.assertEqual(self.client.patch(url, body, format='json').status_code, 409)
        body['base_revision'] = read_storyboards(self.user, self.project.pk)['revision']
        body['request_id'] = str(uuid4())
        response = self.client.patch(url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.story.refresh_from_db(); self.assertEqual(self.story.narration_text, 'ui')
        newer = {**body, 'base_revision': response.data['revision'], 'request_id': str(uuid4()),
                 'narration_text': 'newer edit'}
        self.assertEqual(self.client.patch(url, newer, format='json').status_code, 200)
        replay = self.client.patch(url, body, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json(), response.json())
        self.assertEqual(self.client.patch(url, {**body, 'narration_text': 'different'},
                                           format='json').status_code, 409)
        self.story.refresh_from_db()
        self.assertEqual(self.story.narration_text, 'newer edit')
        self.assertEqual(self.project.storyboard_changes.count(), 2)
        self.story.delete()
        self.assertEqual(self.client.patch(url, body, format='json').json(), response.json())

    def test_graph_rejects_nonfinite_coordinates_and_bad_dimensions(self):
        for changes in ({'position_x': float('nan')}, {'width': -1}, {'height': True}, {'node_type': []}):
            payload = self.payload('canvas_graph'); payload['document']['nodes'][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(MCPToolError):
                self.call('commit_canvas_graph', **payload)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_graph_failure_rolls_back_nodes_and_revision(self):
        payload = self.payload('canvas_graph'); payload['document']['nodes'][0]['title'] = 'not saved'
        with patch.object(WorkflowStateChange.objects, 'create', side_effect=DatabaseError('history')):
            with self.assertRaises(DatabaseError):
                self.call('commit_canvas_graph', **payload)
        self.node.refresh_from_db(); self.canvas.refresh_from_db()
        self.assertEqual(self.node.title, 'Text'); self.assertEqual(self.canvas.edit_revision, 0)

    def test_ui_graph_write_conflicts_with_agent_snapshot(self):
        payload = self.payload('canvas_graph')
        body = {**payload['document'], 'base_revision': 0, 'request_id': 'ui-graph'}
        response = self.client.patch(f'/api/v1/workflows/canvases/{self.canvas.pk}/graph/', body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        with self.assertRaises(MCPToolError):
            self.call('commit_canvas_graph', **payload)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_graph_deletion_keeps_timeline_document_independent(self):
        from apps.workflows.models import WorkflowComposition
        composition = WorkflowComposition.objects.create(canvas=self.canvas, document={'name': 'retained'})
        payload = self.payload('canvas_graph'); payload['document'] = {'nodes': [], 'edges': []}
        self.call('commit_canvas_graph', **payload)
        self.assertFalse(self.canvas.nodes.exists())
        composition.refresh_from_db(); self.assertEqual(composition.document, {'name': 'retained'})

    def test_storyboard_invalid_integer_and_nan_rejected(self):
        for changes in ({'sequence_number': 1.5}, {'sequence_number': True}, {'sequence_number': -1},
                        {'duration_seconds': float('nan')}, {'duration_seconds': True}):
            payload = self.payload('storyboards'); payload['document']['storyboards'][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(MCPToolError):
                self.call('commit_storyboards', **payload)
        self.assertFalse(StoryboardStateChange.objects.exists())

    def test_generation_and_stage_processing_block_storyboard_edit(self):
        from apps.projects.models import ProjectStage
        payload = self.payload('storyboards')
        stage = ProjectStage.objects.create(project=self.project, stage_type='storyboard', status='processing')
        with self.assertRaises(MCPToolError):
            self.call('commit_storyboards', **payload)
        stage.delete()
        WorkflowNodeRun.objects.create(canvas=self.canvas, node=self.node, node_type='storyboard', status='running')
        with self.assertRaises(MCPToolError):
            self.call('validate_storyboards', **payload)
        self.assertFalse(StoryboardStateChange.objects.exists())

    def test_new_system_storyboard_invalidates_existing_collection(self):
        payload = self.payload('storyboards')
        Storyboard.objects.update_or_create(project=self.project, sequence_number=3,
            defaults={'scene_description': 'system', 'narration_text': '', 'image_prompt': ''})
        with self.assertRaises(MCPToolError):
            self.call('commit_storyboards', **payload)

    def test_media_links_and_stage_output_remain_unchanged(self):
        from apps.content.models import GeneratedImage
        from apps.projects.models import ProjectStage
        stage = ProjectStage.objects.create(project=self.project, stage_type='storyboard', output_data={'raw': 'original'})
        image = GeneratedImage.objects.create(storyboard=self.story, image_url='https://example.com/image.png')
        payload = self.payload('storyboards'); payload['document']['storyboards'][0]['image_prompt'] = 'new prompt'
        self.call('commit_storyboards', **payload)
        stage.refresh_from_db(); image.refresh_from_db()
        self.assertEqual(stage.output_data, {'raw': 'original'})
        self.assertEqual(image.storyboard_id, self.story.pk)
        self.assertEqual(image.image_url, 'https://example.com/image.png')

    def test_storyboard_request_id_reuse_rejected_and_newer_receipt_preserved(self):
        first = self.payload('storyboards')
        receipt = self.call('commit_storyboards', **first)
        second = self.payload('storyboards'); second['document']['storyboards'][0]['scene_description'] = 'later'
        self.call('commit_storyboards', **second)
        self.assertEqual(self.call('commit_storyboards', **first), receipt)
        first['document']['storyboards'][0]['scene_description'] = 'different'
        with self.assertRaises(MCPToolError):
            self.call('commit_storyboards', **first)
        self.assertEqual(StoryboardStateChange.objects.count(), 2)

    def test_storyboard_stage_serializer_exposes_matching_revision(self):
        from apps.projects.models import ProjectStage
        from apps.projects.serializers import ProjectStageSerializer
        stage = ProjectStage.objects.create(project=self.project, stage_type='storyboard')
        data = ProjectStageSerializer(stage).data['domain_data']
        self.assertEqual(data['state_revision'], self.call('read_storyboards')['revision'])
        self.assertEqual(data['storyboards'][0]['id'], str(self.story.pk))

    def test_default_storyboard_access_automatically_protects_legacy_writes(self):
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/'
        self.project.refresh_from_db()
        self.assertTrue(self.project.storyboard_state_enforced)
        self.assertTrue(self.client.get(url + 'capabilities/').data['storyboard'])
        response = self.client.post(url + 'capabilities/', {'capability': 'storyboard', 'enabled': False}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.client.post(url + 'capabilities/', {'capability': 'storyboard', 'enabled': True}, format='json').data['storyboard'])

    def test_model_cannot_move_storyboards_to_another_project(self):
        from apps.projects.models import Project
        from django.core.exceptions import ValidationError
        other = Project.objects.create(user=self.other, name='other')
        with self.assertRaises(ValidationError):
            Storyboard.objects.filter(pk=self.story.pk).update(project=other)
        self.story.project = other
        with self.assertRaises(ValidationError):
            self.story.save()

    def test_existing_grant_cannot_follow_canvas_to_another_project(self):
        from apps.projects.models import Project
        project = Project.objects.create(user=self.user, name='new project')
        self.canvas.project = project; self.canvas.save()
        with self.assertRaises(MCPToolError):
            self.call('read_storyboards')

    def test_default_canvas_chat_can_commit_without_enabling_any_capability(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value={
            'user_id': self.user.id, 'scope_key': self.scope, 'ui_context': {'canvas_id': str(self.canvas.pk)},
        }):
            self.token = issue_token(self.user, self.canvas.pk, self.scope, 'run')
        payload = self.payload('canvas_graph')
        payload['document']['nodes'][0]['title'] = 'default edit'
        receipt = self.call('commit_canvas_graph', **payload)
        self.assertEqual(receipt['revision'], 1)
        self.node.refresh_from_db(); self.assertEqual(self.node.title, 'default edit')
        self.assertEqual(self.call('read_storyboards')['project_id'], str(self.project.pk))

    def test_graph_prepare_is_idempotent_version_protected_and_private(self):
        root = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/'
        self.canvas.state_revision_enforced = False; self.canvas.save()
        response = self.client.post(root + 'prepare/', {'base_revision': 99}, format='json')
        self.assertEqual(response.status_code, 409)
        self.canvas.refresh_from_db(); self.assertFalse(self.canvas.state_revision_enforced)
        for _ in range(2):
            response = self.client.post(root + 'prepare/', {'base_revision': 0}, format='json')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, {'revision': 0, 'state_revision_enforced': True})
        self.assertTrue(self.client.get(root + 'capabilities/').data['graph'])
        self.assertEqual(self.client.post(root + 'capabilities/', {'capability': 'graph', 'enabled': False}, format='json').status_code, 400)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(root + 'prepare/', {'base_revision': 0}, format='json').status_code, 404)

    def test_default_editor_token_commits_director_and_timeline_on_same_canvas(self):
        from apps.workflows.tests.test_director_state import SCENE
        director = WorkflowNode.objects.create(canvas=self.canvas, node_key='default-director',
            node_type='director', config_data={'type': 'director', 'directorScene': deepcopy(SCENE)})
        scene = deepcopy(SCENE); scene['exposure'] = 1.5
        result = self.call('commit_director_scene', node_id=str(director.pk), scene=scene,
                           base_revision=0, request_id='default-director-edit')
        self.assertEqual(result['revision'], 1)
        timeline = {'name': 'Default timeline', 'portrait': False, 'tracks': [], 'assets': [], 'clips': []}
        result = self.call('commit_composition', document=timeline, schema_version=1,
                           base_revision=0, request_id='default-timeline-edit')
        self.assertEqual(result['revision'], 1)
        self.canvas.refresh_from_db(); self.assertEqual(self.canvas.edit_revision, 1)

    def test_preexisting_token_does_not_implicitly_gain_editor_capabilities(self):
        from apps.workflows.state_auth import SALT
        from django.core import signing
        claims = signing.loads(self.token, salt=SALT)
        claims['capabilities'] = ['graph']
        with patch('apps.workflows.state_auth.signing.loads', return_value=claims):
            for tool in ('list_director_scenes', 'read_composition', 'read_storyboards'):
                with self.subTest(tool=tool), self.assertRaises(MCPToolError):
                    self.call(tool)

    def test_first_state_editor_save_protects_legacy_storyboard_writes(self):
        self.project.storyboard_state_enforced = False
        self.project.save(update_fields=['storyboard_state_enforced'])
        payload = self.payload('storyboards')
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/storyboards/'
        response = self.client.put(url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.project.refresh_from_db()
        self.assertTrue(self.project.storyboard_state_enforced)
        legacy = f'/api/v1/projects/projects/{self.project.pk}/update_storyboard/'
        response = self.client.patch(legacy, {'storyboard_id': str(self.story.pk), 'narration_text': 'stale'}, format='json')
        self.assertEqual(response.status_code, 409)
        self.story.refresh_from_db()
        self.assertEqual(self.story.narration_text, 'hello')

    def test_state_audit_correlates_commits_and_failures_without_grants_or_documents(self):
        import json
        payload = self.payload('canvas_graph')
        payload['document']['nodes'][0]['config_data']['text'] = 'private creative content'
        with self.assertLogs('apps.workflows.state_audit', level='INFO') as captured:
            receipt = self.call('commit_canvas_graph', **payload)
            with self.assertRaises(MCPToolError):
                self.call('commit_canvas_graph', **{**payload, 'request_id': 'stale-copy'})
        text = '\n'.join(captured.output)
        self.assertNotIn(self.token, text)
        self.assertNotIn('private creative content', text)
        events = [json.loads(line.split('state_tool ', 1)[1]) for line in captured.output]
        self.assertEqual(events[0]['run_id'], 'run')
        self.assertEqual(events[0]['change_id'], receipt['change_id'])
        self.assertEqual(events[0]['request_id'], payload['request_id'])
        self.assertEqual(events[1]['outcome'], 'request_failed')
        self.assertEqual(events[1]['http_status'], 409)
