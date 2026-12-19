from unittest.mock import Mock, patch
from django.test import SimpleTestCase, override_settings
from apps.agent.services.gateway import AgentGateway


class GatewayV2Tests(SimpleTestCase):
    def test_comic_prompt_is_attached_before_sending_user_message(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._v2_request = Mock(side_effect=[
            None, None, [], {}, {'time': {'busy': 1, 'idle': 2}}, [],
        ])
        with patch.object(gateway, '_ensure_workspace_mcp'):
            list(gateway.stream_response(
                session={'agent_session_id': 's1'}, user_message='生成首帧',
                context={'page_type': 'comic_workspace', 'media_session_token': 'test-session-token'},
            ))
        calls = gateway._v2_request.call_args_list
        instruction = next(call for call in calls if '/instructions/entries/' in call.args[1])
        prompt = next(call for call in calls if call.args[1].endswith('/prompt'))
        self.assertLess(calls.index(instruction), calls.index(prompt))
        self.assertEqual(instruction.args, ('PUT', '/api/experimental/session/s1/instructions/entries/ai-story.comic'))
        self.assertIn('name: comic-production', instruction.kwargs['json']['value'])
        self.assertIn('workspace.generate_image', instruction.kwargs['json']['value'])
        self.assertIn('workspace.generate_video', instruction.kwargs['json']['value'])
        self.assertIn('test-session-token', instruction.kwargs['json']['value'])
        response.close.assert_called_once()

    def test_rejected_comic_instructions_prevent_generation(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        gateway._v2_request = Mock(side_effect=[None, RuntimeError('instruction rejected')])
        with patch.object(gateway, '_ensure_workspace_mcp'), self.assertRaisesRegex(RuntimeError, 'instruction rejected'):
            list(gateway.stream_response(
                session={'agent_session_id': 's1'}, user_message='生成首帧',
                context={'page_type': 'comic_workspace'},
            ))
        self.assertFalse(any(call.args[1].endswith('/prompt') for call in gateway._v2_request.call_args_list))

    @override_settings(MCP_ACCESS_TOKEN='mcp-test', AGENT_MCP_SERVER_URL='http://backend/mcp/')
    def test_workspace_registers_mcp_in_its_own_location(self):
        gateway = AgentGateway()
        gateway.project_directory = '/workspace/one'
        with patch.object(gateway, '_v2_request') as request:
            gateway._ensure_workspace_mcp()
        self.assertEqual(request.call_args_list[0].kwargs['params'], {'location[directory]': '/workspace/one'})
        config = request.call_args_list[0].kwargs['json']['config']
        self.assertEqual(config['url'], 'http://backend/mcp/')
        self.assertEqual(config['headers']['Authorization'], 'Bearer mcp-test')
        self.assertEqual(request.call_args_list[1].args, ('POST', '/api/experimental/mcp/ai-story-workspace/connect'))

    def test_stream_uses_v2_and_current_message(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.text.delta', 'data': {'sessionID': 's1', 'delta': 'new'}},
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._v2_request = Mock(side_effect=[None, [{'id': 'old'}],
            {}, {'time': {'busy': 1, 'idle': 2}}, [{'id': 'new', 'content': [{'type': 'text', 'text': 'new'}]}]])
        events = list(gateway.stream_response(session={'agent_session_id': 's1'}, user_message='hi', context={}))
        self.assertEqual(events[-2]['content'], 'new')
        self.assertEqual(events[-1]['type'], 'done')
        self.assertTrue(any(call.args[1] == '/api/session/s1/prompt' for call in gateway._v2_request.call_args_list))
        response.close.assert_called_once()

    def test_interrupt_uses_v2_endpoint(self):
        gateway = AgentGateway()
        gateway.server_base_url = 'http://agent'
        gateway._v2 = True
        with patch.object(gateway, '_v2_request') as request:
            self.assertTrue(gateway.abort_session('s1'))
            request.assert_called_once_with('POST', '/api/session/s1/interrupt')
