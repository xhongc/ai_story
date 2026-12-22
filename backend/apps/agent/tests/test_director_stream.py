"""Exercise the HTTP stream lifecycle around short-lived state authorization."""
import json
from unittest.mock import patch

from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.agent.services.session_manager import AgentSessionManager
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
