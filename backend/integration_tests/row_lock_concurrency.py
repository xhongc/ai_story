"""Explicit production-engine integration check; excluded from unit-test discovery."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.projects.models import Project
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowStateChange
from apps.workflows.state_service import commit_scene, StateConflict
from apps.workflows.tests.test_director_state import SCENE


class StateConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_two_connections_cannot_commit_the_same_base_revision(self):
        user = get_user_model().objects.create_user(username='state-concurrency')
        project = Project.objects.create(user=user, name='Concurrency', original_topic='Test')
        canvas = WorkflowCanvas.objects.create(project=project, created_by=user, name='Concurrent', state_revision_enforced=True)
        node = WorkflowNode.objects.create(canvas=canvas, node_key='director', node_type='director',
                                           config_data={'directorScene': deepcopy(SCENE)})
        start = Barrier(2)

        def submit(number):
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=user.pk)
                start.wait(timeout=10)
                try:
                    commit_scene(actor, canvas.pk, node.pk, {'base_revision': 0, 'request_id': f'parallel-{number}',
                                                           'scene': deepcopy(SCENE)})
                    return 'committed'
                except StateConflict:
                    return 'conflict'
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertCountEqual(results, ['committed', 'conflict'])
        canvas.refresh_from_db()
        self.assertEqual(canvas.edit_revision, 1)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)
