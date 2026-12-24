import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature

from apps.agent.models import WorkspaceGeneration, WorkspaceSession
from apps.agent.services import workspace
from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.models.models import ModelProvider


@skipUnlessDBFeature('has_select_for_update')
class WorkspaceConcurrencyTests(TransactionTestCase):
    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1","text2image":"0.60"}')
    def test_parallel_media_submissions_share_run_budget(self):
        user = get_user_model().objects.create_user(username='workspace-budget-owner')
        provider = ModelProvider.objects.create(name='Budget fixture', provider_type='text2image', model_name='fixture')
        row = WorkspaceSession.objects.create(user=user, payload={
            'running': True, 'run_id': 'current', 'models': {'text2image': str(provider.pk)},
        })
        token = session_token(row)
        ready = Barrier(2)

        def submit(request_id):
            try:
                ready.wait(timeout=5)
                return call_tool('workspace.generate_image', {
                    'session_token': token, 'request_id': request_id, 'prompt': 'Budget fixture',
                })
            finally:
                connections.close_all()

        with patch('apps.agent.services.generation.app.send_task') as dispatch:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(submit, str(uuid4())) for _ in range(2)]
                jobs = [future.result(timeout=10) for future in futures]
        self.assertCountEqual([job['status'] for job in jobs], ['queued', 'pending_approval'])
        self.assertCountEqual(
            WorkspaceGeneration.objects.filter(session=row).values_list('payload__budget__state', flat=True),
            ['reserved', 'awaiting_approval'],
        )
        queued = next(job for job in jobs if job['status'] == 'queued')
        dispatch.assert_called_once_with('apps.agent.tasks.generate_workspace_media',
                                         args=[queued['job_id']], task_id=queued['job_id'], retry=False)

    def test_stop_commits_before_waiting_text_replacement(self):
        user = get_user_model().objects.create_user(username='workspace-lock-owner')
        row = WorkspaceSession.objects.create(user=user, payload={
            'running': True, 'run_id': 'current', 'run': {'status': 'running'},
        })
        args = {
            'session_token': session_token(row, salt=TEXT_TOKEN_SALT),
            'path': 'script.txt', 'content': 'new text',
            'expected_version': '', 'request_id': str(uuid4()),
        }
        replacement_waiting = Event()
        stop_has_lock = Event()

        def observe_lock(execute, sql, params, many, context):
            if 'FOR UPDATE' in sql.upper() and WorkspaceSession._meta.db_table in sql:
                replacement_waiting.set()
                if not stop_has_lock.wait(timeout=5):
                    raise AssertionError('Stop did not acquire the session lock')
            return execute(sql, params, many, context)

        def submit():
            try:
                with connection.execute_wrapper(observe_lock):
                    return call_tool('workspace.commit_text', args)
            finally:
                connections.close_all()

        with tempfile.TemporaryDirectory() as directory, override_settings(AGENT_WORKSPACE_ROOT=directory):
            with ThreadPoolExecutor(max_workers=1) as pool:
                submission = pool.submit(submit)
                self.assertTrue(replacement_waiting.wait(timeout=5))
                with transaction.atomic():
                    stopped = WorkspaceSession.objects.select_for_update().get(pk=row.pk)
                    stopped.payload['run']['status'] = 'stopping'
                    stopped.save(update_fields=['payload'])
                    stop_has_lock.set()
                    self.assertFalse(submission.done())
                with self.assertRaises(MCPToolError):
                    submission.result(timeout=5)
            self.assertEqual(workspace.list_entries(row), [])
