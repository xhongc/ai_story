from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from apps.projects.models import EpisodeTaskQueue, Project, Series
from apps.projects.pause_service import finish_project_pause


@skipUnlessDBFeature('has_select_for_update')
class PauseConcurrencyTest(TransactionTestCase):
    def test_two_recoveries_release_once(self):
        user = get_user_model().objects.create_user(username='pause-race')
        series = Series.objects.create(user=user, name='Pause race')
        project = Project.objects.create(
            user=user, series=series, name='Episode',
            status='processing', pause_requested_at=timezone.now(),
        )
        row = EpisodeTaskQueue.objects.create(
            project=project, series=series, created_by=user, task_type='pipeline',
            status='running', celery_task_id='confirmed-task',
        )
        ready = Barrier(2)

        def confirmed(_project_id):
            ready.wait(timeout=5)
            return [], [], [], ['confirmed-task']

        def recover():
            try:
                return finish_project_pause(project.pk)
            finally:
                connections.close_all()

        with (
            patch('apps.projects.pause_service.revoke_project_tasks', side_effect=confirmed),
            patch('apps.projects.queue_service.dispatch_next_episode_task') as dispatch,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(recover) for _ in range(2)]
            outcomes = [future.result(timeout=10) for future in futures]
            dispatch.assert_called_once_with(series.pk)

        self.assertEqual(sum(outcome is not None for outcome in outcomes), 1)
        row.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual((row.status, project.status), ('cancelled', 'paused'))
        self.assertIsNone(project.pause_requested_at)
