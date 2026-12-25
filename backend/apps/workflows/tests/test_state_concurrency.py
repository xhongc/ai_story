"""Two physical connections, not SQLite's simulated select_for_update behavior."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier, Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, skipUnlessDBFeature, override_settings

from apps.content.models import ContentRewrite, ContentRewriteReceipt, Storyboard
from apps.content.rewrite_service import save_rewrite, submit_rewrite
from apps.projects.models import Project, StoryboardStateChange
from apps.projects.storyboard_state import read_storyboards, commit_storyboards
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowStateChange, WorkflowCompositionChange
from apps.workflows.state_service import StateConflict, commit_scene, edit_transaction
from apps.workflows.composition_service import save_composition
from apps.workflows.graph_state import read_graph_node_index
from .test_director_state import SCENE
from .test_compositions import DOCUMENT


@skipUnlessDBFeature('has_select_for_update')
class StateConcurrencyTests(TransactionTestCase):
    def test_rewrite_replays_concurrent_identical_submissions(self):
        ready = Barrier(2)
        payload = {'rewritten_text': 'Shared draft', 'base_revision': None, 'request_id': 'same-save'}

        def submit():
            try:
                ready.wait(timeout=5)
                return submit_rewrite(self.project, payload)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(submit)
            second = pool.submit(submit)
            receipt = first.result(timeout=10)
            self.assertEqual(second.result(timeout=10), receipt)

        row = ContentRewrite.objects.get(project=self.project)
        self.assertEqual(row.events.get().revision.isoformat(), receipt['updated_at'])
        self.assertEqual(ContentRewriteReceipt.objects.get(project=self.project).result, receipt)

    def test_rewrite_serializes_concurrent_initial_saves(self):
        ready = Barrier(2)

        def save(text):
            try:
                ready.wait(timeout=5)
                row = save_rewrite(self.project, {'original_text': 'Original', 'rewritten_text': text})
                return row.pk, row.updated_at, text
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = list(pool.map(save, ('First', 'Second')))

        row = ContentRewrite.objects.get(project=self.project)
        self.assertEqual({pk for pk, _, _ in writes}, {row.pk})
        revisions = list(row.events.order_by('pk').values_list('revision', flat=True))
        self.assertEqual(len(revisions), 2)
        self.assertCountEqual(revisions, [revision for _, revision, _ in writes])
        self.assertEqual(row.updated_at, revisions[-1])
        self.assertIn((row.pk, row.updated_at, row.rewritten_text), writes)

    def test_node_index_rejects_stale_page_after_concurrent_edit(self):
        WorkflowNode.objects.bulk_create([
            WorkflowNode(canvas=self.canvas, node_key=f'page-{index}', node_type='text')
            for index in range(1999)
        ], batch_size=200)
        first = read_graph_node_index(self.user, self.canvas.pk)
        target = self.canvas.nodes.order_by('pk').last()
        locking_read = Event()

        def observe(execute, sql, params, many, context):
            if 'FOR UPDATE' in sql.upper():
                locking_read.set()
            return execute(sql, params, many, context)

        def read_stale_page():
            try:
                with connections['default'].execute_wrapper(observe):
                    with self.assertRaises(StateConflict):
                        read_graph_node_index(self.user, self.canvas.pk, offset=1950,
                                              revision=first['revision'])
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with edit_transaction(self.canvas.pk, source='system'):
                WorkflowNode.objects.filter(pk=target.pk).update(title='Updated during pagination')
                reader = pool.submit(read_stale_page)
                self.assertTrue(locking_read.wait(5))
                self.assertFalse(reader.done())
            reader.result(timeout=5)

        latest = read_graph_node_index(self.user, self.canvas.pk)
        self.assertEqual(latest['revision'], first['revision'] + 1)
        last = read_graph_node_index(self.user, self.canvas.pk, offset=1950,
                                     revision=latest['revision'])
        self.assertEqual(last['items'][-1]['title'], 'Updated during pagination')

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
