"""Two physical connections, not SQLite's simulated select_for_update behavior."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, skipUnlessDBFeature, override_settings

from apps.content.models import Storyboard
from apps.projects.models import Project, StoryboardStateChange
from apps.projects.storyboard_state import read_storyboards, commit_storyboards
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowStateChange, WorkflowCompositionChange
from apps.workflows.state_service import StateConflict, commit_scene, edit_transaction
from apps.workflows.composition_service import save_composition
from .test_director_state import SCENE
from .test_compositions import DOCUMENT


@skipUnlessDBFeature('has_select_for_update')
class StateConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='race-owner')
        self.project = Project.objects.create(user=self.user, name='Race')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user,
            name='Race canvas', state_revision_enforced=True)
        self.node = WorkflowNode.objects.create(canvas=self.canvas, node_key='director', node_type='director',
            config_data={'type': 'director', 'directorScene': deepcopy(SCENE)})

    def race(self, callback):
        barrier = Barrier(2)

        def run(index):
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                return ('saved', callback(index))
            except StateConflict:
                return ('conflict', None)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, range(2)))

    def test_two_scene_edits_have_one_winner(self):
        def write(index):
            scene = deepcopy(SCENE); scene['cameras'][0]['fov'] = 60 + index
            return commit_scene(self.user, self.canvas.pk, self.node.pk,
                {'base_revision': 0, 'request_id': f'edit-{index}', 'scene': scene})
        results = self.race(write)
        self.assertCountEqual([state for state, _ in results], ['saved', 'conflict'])
        self.canvas.refresh_from_db(); self.assertEqual(self.canvas.edit_revision, 1)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_same_request_two_connections_returns_identical_receipt(self):
        payload = {'base_revision': 0, 'request_id': 'same', 'scene': deepcopy(SCENE)}
        results = self.race(lambda _: commit_scene(self.user, self.canvas.pk, self.node.pk, payload))
        self.assertEqual([status for status, _ in results], ['saved', 'saved'])
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_two_timeline_creates_cannot_duplicate_document_or_history(self):
        results = self.race(lambda index: save_composition(self.user, self.canvas.pk,
            {'schema_version': 1, 'base_revision': 0, 'request_id': f'create-{index}',
             'document': deepcopy(DOCUMENT)}, creating=True))
        self.assertCountEqual([state for state, _ in results], ['saved', 'conflict'])
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)

    def test_two_storyboard_edits_have_one_winner(self):
        Storyboard.objects.create(project=self.project, sequence_number=1,
                                  scene_description='room', narration_text='line', image_prompt='image')
        state = read_storyboards(self.user, self.project.pk)

        def write(index):
            document = deepcopy(state['document'])
            document['storyboards'][0]['narration_text'] = f'line {index}'
            return commit_storyboards(self.user, self.project.pk, {'schema_version': 1,
                'base_revision': state['revision'], 'request_id': f'shot-{index}', 'document': document})
        results = self.race(write)
        self.assertCountEqual([status for status, _ in results], ['saved', 'conflict'])
        self.assertEqual(StoryboardStateChange.objects.count(), 1)

    def test_system_structure_update_and_user_save_share_parent_lock(self):
        def write(index):
            if index == 0:
                with edit_transaction(self.canvas.pk, source='system', kind='materialization'):
                    WorkflowNode.objects.filter(pk=self.node.pk).update(title='System title')
                return {'system': True}
            scene = deepcopy(SCENE); scene['cameras'][0]['fov'] = 67
            return commit_scene(self.user, self.canvas.pk, self.node.pk,
                {'base_revision': 0, 'request_id': 'user-race', 'scene': scene})
        results = self.race(write)
        self.assertEqual(results[0][0], 'saved')
        self.node.refresh_from_db(); self.canvas.refresh_from_db()
        self.assertEqual(self.node.title, 'System title')
        expected = 2 if results[1][0] == 'saved' else 1
        self.assertEqual(self.canvas.edit_revision, expected)
        self.assertEqual(WorkflowStateChange.objects.count(), expected)

    @override_settings(AGENT_MAX_MEDIA_JOBS_PER_RUN=1)
    def test_concurrent_media_requests_cannot_both_pass_last_remaining_slot(self):
        from apps.agent.models import WorkspaceSession, WorkspaceGeneration
        from apps.agent.services.generation import session_token, submit_generation
        from apps.models.models import ModelProvider
        from apps.mcp.errors import MCPToolError
        provider = ModelProvider.objects.create(name='Concurrent model', provider_type='text2image', model_name='image')
        session = WorkspaceSession.objects.create(user=self.user, project=self.project,
            payload={'running': True, 'run_id': 'run', 'models': {'text2image': str(provider.pk)}})
        token = session_token(session)

        def submit(index):
            try:
                return submit_generation({'session_token': token, 'request_id': f'media-{index}',
                                          'prompt': 'a room'}, 'text2image')
            except MCPToolError:
                return {'limited': True}
        with patch('apps.agent.services.generation.app.send_task') as dispatch:
            results = self.race(submit)
        self.assertEqual(sum(bool(result.get('limited')) for _, result in results), 1)
        self.assertEqual(WorkspaceGeneration.objects.count(), 1)
        dispatch.assert_called_once()


@skipUnlessDBFeature('has_select_for_update')
class ExpansionConcurrencyTests(TransactionTestCase):
    from .test_expansion import ExpansionTests as _Fixtures
    setUp = _Fixtures.setUp
    race = StateConcurrencyTests.race

    def candidate(self):
        from apps.workflows.expansion_service import preview_expansion
        return preview_expansion(self.user,self.canvas.pk,self.node.pk,{'schema_version':1,'base_revision':0})

    def test_two_expansion_commits_have_one_winner(self):
        from apps.workflows.graph_state import commit_graph
        p=self.candidate()
        result=self.race(lambda i:commit_graph(self.user,self.canvas.pk,{'schema_version':1,
            'base_revision':0,'request_id':f'expansion-{i}','document':p['document'],'expansion':p['expansion']}))
        self.assertCountEqual([state for state,_ in result],['saved','conflict'])
        self.assertEqual(self.canvas.nodes.count(),6)
        self.assertEqual(self.canvas.edges.count(),4)
        self.assertEqual(WorkflowStateChange.objects.count(),1)

    def test_same_expansion_request_replays_one_receipt(self):
        from apps.workflows.graph_state import commit_graph
        p=self.candidate()
        payload={'schema_version':1,'base_revision':0,'request_id':'same-expansion','document':p['document'],'expansion':p['expansion']}
        result=self.race(lambda _:commit_graph(self.user,self.canvas.pk,payload))
        self.assertEqual([state for state,_ in result],['saved','saved'])
        self.assertEqual(result[0][1],result[1][1])
        self.assertEqual(WorkflowStateChange.objects.count(),1)
