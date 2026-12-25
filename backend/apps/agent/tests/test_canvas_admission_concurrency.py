from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from rest_framework.test import APIClient

from apps.agent.models import CanvasAgentRun
from apps.projects.models import Project
from apps.workflows.models import WorkflowCanvas


@skipUnlessDBFeature('has_select_for_update')
@override_settings(AGENT_CANVAS_BACKGROUND=True, AGENT_CANVAS_MAX_ACTIVE_PER_USER=1)
class CanvasAdmissionConcurrencyTests(TransactionTestCase):
    def test_parallel_canvas_submissions_share_account_capacity(self):
        user = get_user_model().objects.create_user('canvas-capacity-owner')
        project = Project.objects.create(user=user, name='Capacity', original_topic='')
        canvases = [
            WorkflowCanvas.objects.create(project=project, created_by=user, name=name)
            for name in ('First', 'Second')
        ]
        ready = Barrier(2)

        def submit(canvas):
            client = APIClient()
            client.force_authenticate(user)
            scope = f'linknow:studio_chat:{project.pk}:{canvas.pk}'
            try:
                ready.wait(timeout=5)
                return client.post(f'/api/v1/agent/session/{scope}/message/', {
                    'text': 'Capacity fixture',
                    'working_context': {
                        'schema_version': 1, 'surface': 'canvas', 'project_id': str(project.pk),
                        'canvas_id': str(canvas.pk), 'revision': 0,
                    },
                }, format='json').status_code
            finally:
                connections.close_all()

        with (
            patch('apps.agent.views._service_expired', return_value=False),
            patch('config.celery_app.app.send_task') as dispatch,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(submit, canvases))
            dispatch.assert_called_once()

        self.assertCountEqual(results, [200, 429])
        self.assertEqual(CanvasAgentRun.objects.filter(user=user, status='queued').count(), 1)
