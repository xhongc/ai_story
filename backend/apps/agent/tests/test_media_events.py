from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.agent.models import WorkspaceGeneration, WorkspaceGenerationEvent, WorkspaceSession
from apps.agent.services.generation import session_token
from apps.agent.services.media_events import event_page, record_transition, update_generation
from apps.projects.models import Project
from apps.mcp.registry import call_tool
from apps.mcp.errors import MCPToolError


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class MediaEventsTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='events')
        self.other = get_user_model().objects.create_user(username='other-events')
        project = Project.objects.create(user=self.user, name='Events', original_topic='')
        self.session = WorkspaceSession.objects.create(user=self.user, project=project,
            payload={'running': True, 'run_id': 'run-1'})
        self.job = WorkspaceGeneration.objects.create(session=self.session, request_id='request',
            kind='text2image', run_id='run-1', status='queued', payload={'secret': 'hidden'})
        self.client.force_authenticate(self.user)
        self.url = f'/api/v1/agent/workspaces/{self.session.pk}/media-events/'

    def transition(self, **values):
        return update_generation(WorkspaceGeneration.objects.filter(pk=self.job.pk), **values)

    def test_atomic_edges_replay_and_no_duplicate_on_same_state(self):
        self.transition(status='running')
        self.transition(status='running')
        self.transition(status='succeeded', result={'path': 'image.png', 'secret': 'hidden'})
        first = event_page(self.session)
        self.assertEqual([row['status'] for row in first['events']], ['running', 'succeeded'])
        self.assertNotIn('hidden', str(first))
        self.assertEqual(event_page(self.session, first['next_cursor'])['events'], [])
        self.assertEqual(event_page(self.session), first)
        self.assertEqual(first['events'][-1]['request_id'], 'request')
        self.assertEqual(first['events'][-1]['result'], {'path': 'image.png'})
        try:
            with transaction.atomic():
                self.transition(status='failed')
                raise RuntimeError('rollback')
        except RuntimeError:
            pass
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'succeeded')
        self.assertEqual(WorkspaceGenerationEvent.objects.count(), 2)

    @override_settings(AGENT_MEDIA_EVENT_PUSH_ENABLED=True)
    def test_notification_failure_does_not_undo_commit(self):
        with patch('apps.agent.services.media_events.redis.from_url', side_effect=RuntimeError('offline')):
            with self.captureOnCommitCallbacks(execute=True):
                self.transition(status='failed')
        self.assertEqual(WorkspaceGenerationEvent.objects.count(), 1)

    def test_http_sse_and_json_replay_and_scope(self):
        self.transition(status='running')
        response = self.client.get(self.url)
        event = response.data['events'][0]
        with patch('apps.agent.media_event_views.MediaWakeup'):
            response = self.client.get(self.url, HTTP_ACCEPT='text/event-stream')
            stream = iter(response.streaming_content)
            self.assertIn(f"id: {event['id']}".encode(), next(stream))
            response.close()
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(self.url, {'after': '-1'}).status_code, 400)

    def test_tool_events_stay_with_original_run_and_wait_requires_live_run(self):
        self.transition(status='succeeded')
        token = session_token(self.session)
        args = {'session_token': token}
        result = call_tool('workspace.read_media_events', args)
        self.assertEqual(len(result['events']), 1)
        self.session.payload = {'running': True, 'run_id': 'run-2'}
        self.session.save()
        self.assertEqual(call_tool('workspace.read_media_events', {'session_token': session_token(self.session)})['events'], [])
        with self.assertRaises(MCPToolError):
            call_tool('workspace.wait_media_events', {**args, 'wait_seconds': 0})
        self.assertEqual(len(call_tool('workspace.read_media_events', args)['events']), 1)

    def test_sse_last_event_id_and_revocation(self):
        self.transition(status='running')
        cursor = event_page(self.session)['next_cursor']
        with patch('apps.agent.media_event_views.MediaWakeup'):
            response = self.client.get(self.url, HTTP_ACCEPT='text/event-stream', HTTP_LAST_EVENT_ID=cursor)
            stream = iter(response.streaming_content)
            self.assertEqual(next(stream), b': keep-alive\n\n')
            get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
            self.assertIn(b'access_revoked', next(stream))
            response.close()

    def test_wait_releases_subscription_when_run_stops(self):
        def stop(*args):
            self.session.payload['running'] = False
            self.session.save()

        with patch('apps.mcp.toolsets.workspace_events.MediaWakeup') as listener:
            listener.return_value.__enter__.return_value.wait.side_effect = stop
            with self.assertRaises(MCPToolError):
                call_tool('workspace.wait_media_events', {'session_token': session_token(self.session), 'wait_seconds': 20})
            listener.return_value.__exit__.assert_called_once()

    def test_event_write_failure_rolls_back_job(self):
        with patch.object(WorkspaceGenerationEvent.objects, 'create', side_effect=RuntimeError('unavailable')):
            with self.assertRaises(RuntimeError):
                self.transition(status='succeeded')
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'queued')
        self.assertEqual(WorkspaceGenerationEvent.objects.count(), 0)

    def test_head_is_a_scoped_starting_cursor_without_history_payloads(self):
        self.transition(status='running')
        response = self.client.get(self.url, {'head': '1'})
        self.assertEqual(response.data['events'], [])
        cursor = response.data['next_cursor']
        self.transition(status='succeeded')
        changes = self.client.get(self.url, {'after': cursor}).data['events']
        self.assertEqual([row['status'] for row in changes], ['succeeded'])
