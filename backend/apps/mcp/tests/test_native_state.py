from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4
from django.db import DatabaseError
from rest_framework.test import APITestCase
from apps.mcp.registry import call_tool, list_tools
from apps.mcp.errors import MCPToolError
from apps.workflows.tests.test_compositions import CompositionTests
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowEdge, WorkflowNodeRun, WorkflowStateChange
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

    def call(self, name, **kwargs):
        return call_tool('workflow.' + name, {'state_token': self.token, **kwargs})

    def payload(self, kind):
        read = self.call('read_' + kind)
        return {'document': deepcopy(read['document']), 'schema_version': 1,
                'base_revision': read['revision'], 'request_id': str(uuid4())}

    def test_six_tools_registered(self):
        names = {tool['name'] for tool in list_tools()}
        for noun in ('canvas_graph', 'storyboards'):
            for verb in ('read', 'validate', 'commit'):
                self.assertIn(f'workflow.{verb}_{noun}', names)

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
            for verb in ('read', 'validate', 'commit'):
                with self.assertRaises(MCPToolError):
                    self.call(verb + '_' + noun, **payload)

    def test_http_state_privacy_and_history(self):
        root = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/'
        self.assertEqual(self.client.get(root + 'graph/').status_code, 200)
        self.call('commit_storyboards', **self.payload('storyboards'))
        self.assertEqual(len(self.client.get(root + 'storyboards/history/').data), 1)
        self.client.force_authenticate(self.other)
        for path in ('graph/', 'storyboards/', 'capabilities/', 'storyboards/history/'):
            self.assertEqual(self.client.get(root + path).status_code, 404)

    def test_legacy_ui_requires_revision_once_storyboards_enabled(self):
        self.project.storyboard_state_enforced = True; self.project.save()
        url = f'/api/v1/projects/projects/{self.project.pk}/update_storyboard/'
        body = {'storyboard_id': str(self.story.pk), 'narration_text': 'ui'}
        self.assertEqual(self.client.patch(url, body, format='json').status_code, 409)
        body['base_revision'] = read_storyboards(self.user, self.project.pk)['revision']
        response = self.client.patch(url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.story.refresh_from_db(); self.assertEqual(self.story.narration_text, 'ui')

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
