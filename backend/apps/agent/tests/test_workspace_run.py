from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError, connection
from django.test import TransactionTestCase

from apps.agent.models import WorkspaceSession
from apps.agent.services.workspace_run import save_run


class SaveRunTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='run-writer')
        self.row = WorkspaceSession.objects.create(user=self.user, payload={
            'running': True, 'messages': [],
            'run': {'id': 'run-1', 'status': 'running', 'request': {'text': 'hello'}},
        })
        self.message = {'content': 'reply', 'forms': [], 'processParts': [], 'reasoning': ''}

    def save(self, **kwargs):
        return save_run(self.user.pk, self.row.scope_key, 'run-1', self.message,
                        '1-0', 'completed', terminal=True, **kwargs)

    def test_lock_retry_rolls_back_and_commits_terminal_message_once(self):
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite lock recovery')
        original = WorkspaceSession.save
        calls = []

        def fail_once(row, *args, **kwargs):
            calls.append(row)
            original(row, *args, **kwargs)
            if len(calls) == 1:
                raise OperationalError('database is locked')

        with patch.object(WorkspaceSession, 'save', fail_once), patch(
                'apps.agent.services.workspace_run.time.sleep') as sleep:
            self.assertTrue(self.save())
        sleep.assert_called_once()
        self.assertEqual(len(calls), 2)
        self.row.refresh_from_db()
        self.assertEqual(len(self.row.payload['messages']), 1)
        self.assertEqual(self.row.payload['run']['event_id'], '1-0')
        self.assertFalse(self.row.payload['running'])
        self.assertFalse(self.save())

    def test_retry_rereads_stop_request(self):
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite lock recovery')

        def stop(_delay):
            self.row.payload['run']['status'] = 'stopping'
            self.row.save()

        original = WorkspaceSession.save
        attempts = []

        def fail_once(row, *args, **kwargs):
            attempts.append(row)
            if len(attempts) == 1:
                raise OperationalError('database is locked')
            return original(row, *args, **kwargs)

        with patch.object(WorkspaceSession, 'save', fail_once), patch(
                'apps.agent.services.workspace_run.time.sleep', side_effect=stop):
            self.assertFalse(self.save())
        self.row.refresh_from_db()
        self.assertEqual(self.row.payload['run']['status'], 'stopping')
        self.assertEqual(self.row.payload['messages'], [])

    def test_unrelated_database_errors_are_not_retried(self):
        with patch.object(WorkspaceSession, 'save', side_effect=OperationalError('no such table')), patch(
                'apps.agent.services.workspace_run.time.sleep') as sleep:
            with self.assertRaisesMessage(OperationalError, 'no such table'):
                self.save()
        sleep.assert_not_called()

    def test_lock_retries_are_bounded(self):
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite lock recovery')
        with patch.object(WorkspaceSession, 'save', side_effect=OperationalError('database is locked')) as save, patch(
                'apps.agent.services.workspace_run.time.sleep') as sleep:
            with self.assertRaisesMessage(OperationalError, 'database is locked'):
                self.save()
        self.assertEqual(save.call_count, 6)
        self.assertEqual(sleep.call_count, 5)
