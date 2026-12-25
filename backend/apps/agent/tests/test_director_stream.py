"""Exercise the HTTP stream lifecycle around short-lived state authorization."""
import json
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.agent.services.session_manager import AgentSessionManager
from apps.workflows.models import WorkflowCanvas, WorkflowComposition
from apps.workflows.state_auth import activate, authorize
from apps.workflows.tests import test_director_state as fixtures


class DirectorStreamTests(APITestCase):
    def setUp(self):
        fixtures.DirectorStateTests.setUp(self)
        expired = patch('apps.agent.views._service_expired', return_value=False)
        expired.start()
        self.addCleanup(expired.stop)
        self.scope = 'linknow:canvas:stream'
        self.run_id = 'stream-run'
        self.ui = {'app': 'linknow', 'scene': 'canvas_creation', 'canvas_id': str(self.canvas.id)}
        self.manager = AgentSessionManager()
        self.manager.init_session(self.user.id, self.scope, route_name='LinknowAgent', ui_context=self.ui)
        self.manager.save_stream_payload(self.run_id, {'scope_key': self.scope, 'user_id': self.user.id,
            'run_id': self.run_id, 'text': '调整机位', 'ui_context': self.ui})
        activate(self.user.id, self.scope, self.run_id)
        self.url = f'/api/v1/agent/session/{self.scope}/stream/?stream_token={self.run_id}'
        authenticated = patch('apps.agent.views.AgentSessionStreamView._authenticate_stream_user', return_value=self.user)
        authenticated.start()
        self.addCleanup(authenticated.stop)

    def open_stream(self, responder):
        stream = patch('apps.agent.views.AgentGateway.stream_response', side_effect=responder)
        stream.start()
        self.addCleanup(stream.stop)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response

    def test_duplicate_observer_does_not_start_or_revoke_claimed_run(self):
        tokens = []

        def respond(**kwargs):
            tokens.append(kwargs['context']['state_token'])
            yield {'type': 'token', 'content': 'first'}
            yield {'type': 'message', 'content': 'finished'}

        first = self.open_stream(respond)
        stream = iter(first.streaming_content)
        self.assertIn(b'first', next(stream))
        duplicate = self.client.get(self.url)
        self.assertIn('已由另一个连接启动', b''.join(duplicate.streaming_content).decode())
        self.assertEqual(len(tokens), 1)
        authorize(tokens[0], capability='graph')
        self.assertIn(b'finished', b''.join(stream))
        with self.assertRaises(ValidationError):
            authorize(tokens[0], capability='graph')

    def test_versioned_run_replays_terminal_message_without_resubmitting(self):
        from apps.agent.models import CanvasAgentRun

        scope, accepted = self.submit_context()
        self.assertEqual(accepted.status_code, 200)
        run_id = accepted.data['stream_token']
        url = f'/api/v1/agent/session/{scope}/stream/?stream_token={run_id}'
        events = iter([{'type': 'message', 'content': 'Saved result'}, {'type': 'done'}])
        with patch('apps.agent.views.AgentGateway.stream_response', return_value=events) as gateway:
            first = self.client.get(url)
            self.assertIn(b'Saved result', b''.join(first.streaming_content))
            self.assertIsNone(self.manager.get_stream_payload(run_id))
            run = CanvasAgentRun.objects.get(pk=run_id)
            self.assertEqual(run.status, 'completed')
            replay = self.client.get(url)
            self.assertIn(b'Saved result', b''.join(replay.streaming_content))
            gateway.assert_called_once()

    def submit_context(self, **changes):
        scope = f'linknow:studio_chat:{self.project.id}:{self.canvas.id}'
        context = {'schema_version': 1, 'surface': 'director', 'project_id': str(self.project.id),
                   'canvas_id': str(self.canvas.id), 'director_node_id': str(self.node.id),
                   'revision': 0, 'browser': {'selection': ['actor-1', 'missing']}, **changes}
        return scope, self.client.post(f'/api/v1/agent/session/{scope}/message/', {
            'text': '调整选中的对象', 'working_context': context,
            'ui_context': {'canvas_id': 'forged', 'image_batch_authorization': {'count': 4}},
            'route_params': {'canvas_id': 'forged'},
        }, format='json')

    @override_settings(AGENT_CANVAS_BACKGROUND=True, AGENT_CANVAS_MAX_ACTIVE_PER_USER=1)
    def test_publish_failure_replays_error_and_releases_capacity(self):
        from apps.agent.models import CanvasAgentRun
        from apps.workflows.state_auth import run_active

        with patch('config.celery_app.app.send_task', side_effect=[OSError('queue unavailable'), None]):
            scope, rejected = self.submit_context()
            self.assertEqual(rejected.status_code, 503)
            failed = CanvasAgentRun.objects.get()
            self.assertEqual(failed.status, 'failed')
            self.assertFalse(run_active(self.user.pk, scope, failed.pk))
            stream = self.client.get(f'/api/v1/agent/session/{scope}/stream/?stream_token={failed.pk}')
            output = b''.join(stream.streaming_content).decode()
            self.assertIn(rejected.data['error'], output)
            self.assertIn('"status": "failed"', output)
            self.assertEqual(self.submit_context()[1].status_code, 200)

    @override_settings(AGENT_CANVAS_BACKGROUND=True, AGENT_CANVAS_MAX_ACTIVE_PER_USER=1)
    def test_background_admission_preserves_active_run_when_capacity_is_full(self):
        from apps.agent.models import CanvasAgentRun
        from apps.workflows.state_auth import run_active

        with patch('config.celery_app.app.send_task') as dispatch:
            scope, accepted = self.submit_context()
            self.assertEqual(accepted.status_code, 200)
            run_id = accepted.data['run_id']
            self.assertEqual(self.submit_context()[1].status_code, 429)
            other_canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Other')
            other_scope = f'linknow:studio_chat:{self.project.pk}:{other_canvas.pk}'
            limited = self.client.post(f'/api/v1/agent/session/{other_scope}/message/', {
                'text': 'Another run', 'working_context': {
                    'schema_version': 1, 'surface': 'canvas', 'canvas_id': str(other_canvas.pk),
                    'project_id': str(self.project.pk), 'revision': 0,
                },
            }, format='json')
            self.assertEqual(limited.status_code, 429, limited.data)
            self.assertTrue(run_active(self.user.pk, scope, run_id))
            self.assertEqual(CanvasAgentRun.objects.count(), 1)
            dispatch.assert_called_once()

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_expired_background_runs_are_interrupted_without_reexecution(self):
        from apps.agent.models import CanvasAgentRun
        from apps.agent.services.canvas_run import QUEUE_TIMEOUT, RUN_EXPIRY, execute_background_run
        from apps.agent.tasks import expire_canvas_agent_runs
        from apps.workflows.state_auth import run_active

        for status, timeout in [('queued', QUEUE_TIMEOUT), ('running', RUN_EXPIRY)]:
            with self.subTest(status=status):
                with patch('config.celery_app.app.send_task'):
                    scope, accepted = self.submit_context()
                run_id = accepted.data['run_id']
                CanvasAgentRun.objects.filter(pk=run_id).update(
                    status=status, updated_at=timezone.now() - timeout,
                )
                with patch('apps.agent.services.gateway.AgentGateway.stream_response') as gateway:
                    expire_canvas_agent_runs()
                    execute_background_run(run_id)
                    gateway.assert_not_called()
                self.assertFalse(run_active(self.user.id, scope, run_id))
                run = CanvasAgentRun.objects.get(pk=run_id)
                self.assertEqual(run.status, 'interrupted')
                self.assertEqual(run.events.count(), 1)
                url = f'/api/v1/agent/session/{scope}/stream/?stream_token={run_id}'
                replay = b''.join(self.client.get(url).streaming_content)
                self.assertIn(b'"type": "error"', replay)
                self.assertIn(b'"status": "interrupted"', replay)

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_background_runs_bind_separate_remote_sessions(self):
        from apps.agent.models import CanvasAgentRun
        from apps.agent.services.canvas_run import execute_background_run
        from apps.agent.services.gateway import AgentGateway

        def stream(gateway, *, session, manager, user_id, scope_key, **kwargs):
            gateway.ensure_remote_session(
                session=session, manager=manager, user_id=user_id, scope_key=scope_key,
            )
            yield {'type': 'done'}

        with (
            patch('config.celery_app.app.send_task'),
            patch.object(AgentGateway, 'stream_response', autospec=True, side_effect=stream),
            patch.object(AgentGateway, '_is_v2', return_value=True),
            patch.object(AgentGateway, '_v2_request', side_effect=[{'id': 'remote-one'}, {'id': 'remote-two'}]),
        ):
            scope, first = self.submit_context()
            self.assertEqual(first.status_code, 200)
            self.manager.update_session(self.user.id, scope, agent_session_id='shared-legacy')
            execute_background_run(first.data['run_id'])
            _, second = self.submit_context()
            self.assertEqual(second.status_code, 200)
            execute_background_run(second.data['run_id'])

        for response, remote in [(first, 'remote-one'), (second, 'remote-two')]:
            run = CanvasAgentRun.objects.get(pk=response.data['run_id'])
            self.assertEqual(run.remote_session_id, remote)
            self.assertEqual(run.status, 'completed')
        self.assertEqual(self.manager.snapshot_session(self.user.id, scope)['agent_session_id'], 'shared-legacy')

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_background_worker_records_remote_interruption_after_revocation(self):
        from apps.agent.models import CanvasAgentRun
        from apps.agent.services.canvas_run import execute_background_run
        from apps.workflows.state_auth import revoke

        with patch('config.celery_app.app.send_task'):
            scope, accepted = self.submit_context()
        run_id = accepted.data['run_id']

        def events(**kwargs):
            yield {'type': 'token', 'content': 'before stop'}
            revoke(self.user.id, scope, run_id)
            yield {'type': 'token', 'content': 'after stop'}
            yield {'type': 'done', 'status': 'interrupted'}

        with patch('apps.agent.services.gateway.AgentGateway.stream_response', side_effect=events):
            execute_background_run(run_id)
        run = CanvasAgentRun.objects.get(pk=run_id)
        self.assertEqual(run.status, 'interrupted')
        self.assertEqual(list(run.events.values_list('payload', flat=True)), [
            {'type': 'token', 'content': 'before stop'},
        ])

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_background_worker_finishes_stop_after_late_done(self):
        from apps.agent.models import CanvasAgentRun
        from apps.agent.services.canvas_run import execute_background_run

        with patch('config.celery_app.app.send_task'):
            scope, accepted = self.submit_context()
        run_id = accepted.data['run_id']

        def events(**kwargs):
            response = self.client.post(f'/api/v1/agent/session/{scope}/abort/', {
                'run_id': run_id,
            }, format='json')
            self.assertEqual(response.data['status'], 'stop_requested')
            yield {'type': 'done'}

        with patch('apps.agent.services.gateway.AgentGateway.stream_response', side_effect=events):
            execute_background_run(run_id)
        self.assertEqual(CanvasAgentRun.objects.get(pk=run_id).status, 'stopped')

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_running_background_stop_reports_remote_acceptance(self):
        from apps.agent.models import CanvasAgentRun
        from apps.workflows.state_auth import run_active

        with patch('config.celery_app.app.send_task'):
            scope, accepted = self.submit_context()
        run_id = accepted.data['run_id']
        CanvasAgentRun.objects.filter(pk=run_id).update(status='running', remote_session_id='remote')
        self.manager.update_session(self.user.id, scope, agent_session_id='different-remote')
        url = f'/api/v1/agent/session/{scope}/abort/'
        with patch('apps.agent.views.AgentGateway.abort_session', return_value=False):
            self.assertEqual(self.client.post(url).status_code, 503)
        self.assertFalse(run_active(self.user.id, scope, run_id))
        with patch('apps.agent.views.AgentGateway.abort_session', return_value=True):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data['status'], 'stop_requested')
        self.assertEqual(CanvasAgentRun.objects.get(pk=run_id).status, 'stop_requested')

        def finish_before_abort_returns(*args):
            CanvasAgentRun.objects.filter(pk=run_id).update(status='stopped')
            return False

        with patch('apps.agent.views.AgentGateway.abort_session', side_effect=finish_before_abort_returns) as abort:
            response = self.client.post(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['status'], 'stopped')
            repeated = self.client.post(url)
            self.assertEqual(repeated.data['status'], 'stopped')
            abort.assert_called_once_with('remote')

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_stale_stop_does_not_revoke_current_run(self):
        from apps.workflows.state_auth import run_active

        with patch('config.celery_app.app.send_task'):
            scope, first = self.submit_context()
            _, second = self.submit_context()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        with patch('apps.agent.views.AgentGateway.abort_session') as abort:
            response = self.client.post(f'/api/v1/agent/session/{scope}/abort/', {
                'run_id': first.data['run_id'],
            }, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertTrue(run_active(self.user.id, scope, second.data['run_id']))
        abort.assert_not_called()

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_stop_queued_background_run_prevents_worker_execution(self):
        from apps.agent.services.canvas_run import execute_background_run
        from apps.workflows.state_auth import run_active

        with patch('config.celery_app.app.send_task'):
            scope, accepted = self.submit_context()
        self.assertEqual(accepted.status_code, 200)
        run_id = accepted.data['run_id']
        base = f'/api/v1/agent/session/{scope}'
        stopped = self.client.post(f'{base}/abort/', {'run_id': run_id}, format='json')
        self.assertEqual(stopped.data['status'], 'stopped')
        self.assertFalse(run_active(self.user.id, scope, run_id))
        with patch('apps.agent.services.gateway.AgentGateway.stream_response') as gateway:
            execute_background_run(run_id)
            gateway.assert_not_called()
        replay = self.client.get(f'{base}/stream/?stream_token={run_id}')
        self.assertIn(b'"status": "stopped"', b''.join(replay.streaming_content))

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_recovery_prefers_newer_submission_over_late_completion(self):
        from apps.agent.models import CanvasAgentRun

        with patch('config.celery_app.app.send_task'):
            scope, first = self.submit_context()
            _, second = self.submit_context()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        CanvasAgentRun.objects.filter(pk=first.data['run_id']).update(
            status='completed', updated_at=timezone.now(),
        )
        recovered = self.client.post('/api/v1/agent/session/init/', {
            'scope_key': scope, 'recover_only': True,
        }, format='json')
        self.assertEqual(recovered.data['active_run']['id'], second.data['run_id'])

    @override_settings(AGENT_CANVAS_BACKGROUND=True)
    def test_background_worker_runs_without_observer_and_replays_from_cursor(self):
        from apps.agent.models import CanvasAgentRun
        from apps.agent.services.canvas_run import execute_background_run

        with patch('config.celery_app.app.send_task') as dispatch:
            scope, accepted = self.submit_context()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        run_id = accepted.data['run_id']
        dispatch.assert_called_once_with('apps.agent.tasks.execute_canvas_agent',
                                         args=[run_id], task_id=run_id, queue='agent', retry=False)
        run = CanvasAgentRun.objects.get(pk=run_id)
        self.assertEqual(run.status, 'queued')
        init_url = '/api/v1/agent/session/init/'
        restored = self.client.post(init_url, {'scope_key': scope, 'recover_only': True}, format='json')
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.data['active_run']['id'], run_id)
        self.assertEqual(restored.data['active_run']['surface'], 'director')
        other = self.client.post(init_url, {'scope_key': f'{scope}-other', 'recover_only': True}, format='json')
        self.assertIsNone(other.data['active_run'])
        events = iter([{'type': 'token', 'content': 'partial'},
                       {'type': 'message', 'content': 'finished'}, {'type': 'done'}])
        with patch('apps.agent.services.gateway.AgentGateway.stream_response', return_value=events) as gateway:
            execute_background_run(run_id)
            execute_background_run(run_id)
            gateway.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.status, 'completed')
        self.assertEqual(run.events.count(), 2)

        url = f'/api/v1/agent/session/{scope}/stream/?stream_token={run_id}'
        first = self.client.get(url)
        cursor = run.events.order_by('pk').first().pk
        self.assertIn(f'id: {cursor}'.encode(), next(iter(first.streaming_content)))
        first.close()
        resumed = self.client.get(url, HTTP_LAST_EVENT_ID=str(cursor))
        replay = b''.join(resumed.streaming_content)
        self.assertNotIn(b'partial', replay)
        self.assertIn(b'finished', replay)
        self.assertIn(b'"status": "completed"', replay)
        self.assertEqual(self.client.get(url, HTTP_LAST_EVENT_ID='invalid').status_code, 400)
        from django.core.cache import cache
        cache.clear()
        recovered = self.client.post(init_url, {'scope_key': scope, 'recover_only': True}, format='json')
        self.assertEqual(recovered.data['active_run']['id'], run_id)
        self.assertEqual(recovered.data['active_run']['status'], 'completed')
        self.assertEqual(self.client.post(f'/api/v1/agent/session/{scope}/clear/').status_code, 200)
        cleared = self.client.post(init_url, {'scope_key': scope, 'recover_only': True}, format='json')
        self.assertIsNone(cleared.data['active_run'])

    def test_versioned_context_freezes_target_and_sanitizes_browser_selection(self):
        scope, response = self.submit_context()
        self.assertEqual(response.status_code, 200, response.data)
        token = response.data['stream_token']
        self.url = f'/api/v1/agent/session/{scope}/stream/?stream_token={token}'
        self.manager.init_session(self.user.id, scope, ui_context={'canvas_id': 'other-tab'})

        def respond(**kwargs):
            context = kwargs['context']
            self.assertEqual(context['working_context']['browser']['selection'], ['actor-1'])
            self.assertEqual(context['working_context']['director_node_id'], str(self.node.id))
            self.assertEqual(context['entities']['canvas_id'], str(self.canvas.id))
            self.assertRegex(context['state_token'], r'^st_[0-9a-f]{32}$')
            self.assertEqual(authorize(context['state_token'])[1].pk, self.canvas.pk)
            self.assertIsNone(context.get('image_batch_authorization'))
            yield {'type': 'message', 'content': 'working context received'}

        output = b''.join(self.open_stream(respond).streaming_content)
        self.assertIn(b'working context received', output)

    def test_revision_change_after_acceptance_prevents_gateway_call(self):
        scope, response = self.submit_context()
        self.assertEqual(response.status_code, 200, response.data)
        self.url = f"/api/v1/agent/session/{scope}/stream/?stream_token={response.data['stream_token']}"
        WorkflowCanvas.objects.filter(pk=self.canvas.id).update(edit_revision=1)
        gateway = patch('apps.agent.views.AgentGateway.stream_response').start()
        self.addCleanup(patch.stopall)
        stream = self.client.get(self.url)
        self.assertIn('当前编辑版本已变化', b''.join(stream.streaming_content).decode())
        gateway.assert_not_called()

    def test_out_of_scope_target_and_stale_revision_are_rejected(self):
        canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Another canvas')
        self.assertEqual(self.submit_context(canvas_id=str(canvas.id))[1].status_code, 404)
        self.assertEqual(self.submit_context(director_node_id=str(canvas.id))[1].status_code, 404)
        self.assertEqual(self.submit_context(revision=1)[1].status_code, 409)
        self.assertEqual(self.submit_context(schema_version=True)[1].status_code, 400)

    def test_composition_uses_its_own_revision_and_server_clip_range(self):
        WorkflowComposition.objects.create(canvas=self.canvas, revision=7, document={
            'clips': [{'id': 'clip-one', 'start': 4, 'in': 1, 'out': 3}],
        })
        _, rejected = self.submit_context(surface='composition', revision=7,
                                          referenced_node_ids=[str(self.canvas.id)])
        self.assertEqual(rejected.status_code, 404)
        _, response = self.submit_context(surface='composition', revision=7,
                                          referenced_node_ids=[str(self.node.id)], browser={
            'selection': ['clip-one', 'missing'], 'playhead_seconds': 5,
            'selection_range_seconds': [0, 999], 'filters': {'asset_kind': 'audio'},
        })
        self.assertEqual(response.status_code, 200, response.data)
        snapshot = response.data['working_context']
        self.assertEqual(snapshot['revision'], 7)
        self.assertEqual(snapshot['referenced_node_ids'], [str(self.node.id)])
        self.assertEqual(snapshot['browser']['selection_range_seconds'], [4, 6])

    def test_draft_round_trip_and_explicit_sharing(self):
        from uuid import uuid4

        draft_id = str(uuid4())
        draft_path = f'/api/v1/workflows/canvases/{self.canvas.id}/drafts/{draft_id}/'
        draft = {'schema_version': 1, 'surface': 'director', 'target_id': str(self.node.id),
                 'base_revision': 0, 'document': self.node.config_data['directorScene']}
        draft['document'] = {**draft['document'], 'cameras': [
            {**draft['document']['cameras'][0], 'fov': 60},
        ]}
        created = self.client.put(draft_path, draft, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(self.client.put(draft_path, draft, format='json').data, created.data)
        self.assertEqual(self.client.put(draft_path, {**draft, 'base_revision': 1}, format='json').status_code, 409)
        self.assertEqual(self.client.get(draft_path).data, created.data)
        self.node.refresh_from_db()
        self.assertEqual(self.node.config_data['directorScene']['cameras'][0]['fov'], 50)
        self.assertEqual(self.submit_context(surface='canvas', browser={}, draft_id=draft_id)[1].status_code, 404)
        scope, accepted = self.submit_context(draft_id=draft_id)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertNotIn('document', accepted.data['working_context']['shared_draft'])
        self.url = f"/api/v1/agent/session/{scope}/stream/?stream_token={accepted.data['stream_token']}"

        def respond(**kwargs):
            self.assertEqual(kwargs['context']['shared_draft'], created.data)
            yield {'type': 'message', 'content': 'draft received'}

        self.assertIn(b'draft received', b''.join(self.open_stream(respond).streaming_content))
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(draft_path).status_code, 404)

    def test_canvas_draft_preserves_fields_omitted_by_editor_on_retry(self):
        from uuid import uuid4
        from apps.workflows.graph_state import document_for

        self.node.input_mapping = {'source': 'original'}
        self.node.output_schema = {'type': 'string'}
        self.node.save(update_fields=['input_mapping', 'output_schema'])
        document = document_for(self.canvas)
        del document['nodes'][0]['input_mapping']
        del document['nodes'][0]['output_schema']
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.id}/drafts/{uuid4()}/'
        body = {'schema_version': 1, 'surface': 'canvas', 'base_revision': 0, 'document': document}
        first = self.client.put(endpoint, body, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data['document']['nodes'][0]['input_mapping'], {'source': 'original'})
        self.assertEqual(first.data['document']['nodes'][0]['output_schema'], {'type': 'string'})
        self.node.input_mapping = {'source': 'new'}
        self.node.save(update_fields=['input_mapping'])
        self.assertEqual(self.client.put(endpoint, body, format='json').data, first.data)

    def test_completed_stream_redacts_grant_and_revokes_before_history_is_saved(self):
        grants = []

        def respond(**kwargs):
            token = kwargs['context']['state_token']
            grants.append(token)
            self.assertEqual(authorize(token)[1].pk, self.canvas.pk)
            yield {'type': 'tool_call', 'tool': 'workflow.read_director_scene',
                   'part': {'id': 'tool-1', 'input': {'state_token': token}}}
            yield {'type': 'message', 'content': f'已保存 {token}'}
            yield {'type': 'done'}

        response = self.open_stream(respond)
        output = b''.join(response.streaming_content).decode()
        self.assertNotIn(grants[0], output)
        self.assertIn('[状态授权已省略]', output)
        history = json.dumps(self.manager.get_session(self.user.id, self.scope)['messages'], ensure_ascii=False)
        self.assertNotIn(grants[0], history)
        with self.assertRaises(ValidationError):
            authorize(grants[0])
        self.assertIsNone(self.manager.get_stream_payload(self.run_id))

    def test_runtime_failure_revokes_grant_and_emits_error(self):
        grants = []

        def respond(**kwargs):
            grants.append(kwargs['context']['state_token'])
            raise RuntimeError('Runtime disconnected')
            yield  # Keep this a streaming generator.

        response = self.open_stream(respond)
        output = b''.join(response.streaming_content).decode()
        self.assertIn('Runtime disconnected', output)
        with self.assertRaises(ValidationError):
            authorize(grants[0])
        self.assertIsNone(self.manager.get_stream_payload(self.run_id))

    def test_client_disconnect_closes_generator_and_revokes_grant(self):
        grants = []

        def respond(**kwargs):
            grants.append(kwargs['context']['state_token'])
            yield {'type': 'connected'}
            yield {'type': 'message', 'content': 'later'}

        response = self.open_stream(respond)
        next(iter(response.streaming_content))
        self.assertEqual(authorize(grants[0])[1].pk, self.canvas.pk)
        response.close()
        with self.assertRaises(ValidationError):
            authorize(grants[0])

    def test_history_persistence_failure_still_revokes_grant(self):
        grants = []

        def respond(**kwargs):
            grants.append(kwargs['context']['state_token'])
            yield {'type': 'message', 'content': 'saved'}

        response = self.open_stream(respond)
        with patch.object(AgentSessionManager, 'append_message', side_effect=RuntimeError('History unavailable')):
            with self.assertRaisesMessage(RuntimeError, 'History unavailable'):
                b''.join(response.streaming_content)
        with self.assertRaises(ValidationError):
            authorize(grants[0])

    def test_canvas_receives_default_editor_grants(self):
        self.canvas.save()

        def respond(**kwargs):
            token = kwargs['context']['state_token']
            self.assertEqual(authorize(token, capability='graph')[1].pk, self.canvas.pk)
            self.assertEqual(authorize(token, capability='director')[1].pk, self.canvas.pk)
            self.assertEqual(authorize(token, capability='composition')[1].pk, self.canvas.pk)
            yield {'type': 'message', 'content': '普通页面助手'}
            yield {'type': 'done'}

        output = b''.join(self.open_stream(respond).streaming_content).decode()
        self.assertIn('普通页面助手', output)

    def test_composition_only_stream_commits_and_revokes_its_scope(self):
        from apps.mcp.registry import call_tool
        from apps.workflows.models import WorkflowCompositionChange
        self.canvas.save()
        grants = []

        def respond(**kwargs):
            token = kwargs['context']['state_token']
            grants.append(token)
            state = call_tool('workflow.read_composition', {'state_token': token})
            result = call_tool('workflow.commit_composition', {
                'state_token': token, 'schema_version': 1, 'base_revision': state['revision'],
                'request_id': 'stream-composition', 'document': {
                    'name': 'Stream edit', 'portrait': False, 'tracks': [], 'clips': [], 'assets': []},
            })
            yield {'type': 'message', 'content': f"已保存剪辑版本 {result['revision']}"}
            yield {'type': 'done'}

        output = b''.join(self.open_stream(respond).streaming_content).decode()
        self.assertIn('已保存剪辑版本 1', output)
        self.assertEqual(WorkflowCompositionChange.objects.get().origin, 'agent')
        self.assertNotIn(grants[0], output)
        with self.assertRaises(ValidationError):
            authorize(grants[0], capability='composition')

    def test_graph_and_storyboard_only_grants_reach_real_state_tools(self):
        from apps.mcp.registry import call_tool
        from apps.content.models import Storyboard
        self.canvas.save()
        story = Storyboard.objects.create(project=self.canvas.project, sequence_number=1,
            scene_description='old', narration_text='', image_prompt='')
        grants = []

        def respond(**kwargs):
            token = kwargs['context']['state_token']; grants.append(token)
            graph = call_tool('workflow.read_canvas_graph', {'state_token': token})
            self.assertEqual(graph['canvas_id'], str(self.canvas.pk))
            state = call_tool('workflow.read_storyboards', {'state_token': token})
            state['document']['storyboards'][0]['scene_description'] = 'new'
            result = call_tool('workflow.commit_storyboards', {'state_token': token, 'schema_version': 1,
                'base_revision': state['revision'], 'request_id': 'story-stream', 'document': state['document']})
            yield {'type': 'message', 'content': '已保存分镜 ' + result['revision']}
            yield {'type': 'done'}

        output = b''.join(self.open_stream(respond).streaming_content).decode()
        self.assertIn('已保存分镜', output)
        story.refresh_from_db(); self.assertEqual(story.scene_description, 'new')
        for kind in ('graph', 'storyboard'):
            with self.assertRaises(ValidationError):
                authorize(grants[0], capability=kind)
