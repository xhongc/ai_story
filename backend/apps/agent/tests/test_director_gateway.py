from unittest.mock import Mock, patch
from django.test import SimpleTestCase, override_settings
from apps.agent.services.gateway import AgentGateway


@override_settings(AGENT_MCP_DISCOVERY_ENABLED=False)
class DirectorGatewayTests(SimpleTestCase):
    def test_storyboard_prompt_uses_shared_impact_and_preserves_unknown_dependencies(self):
        prompt = AgentGateway()._build_system_prompt({'state_token': 'test'}, {})
        self.assertIn('validate_storyboards 查看 impact', prompt)
        self.assertIn('unknown 不能解释为没有影响', prompt)

    def test_state_tools_and_instructions_precede_user_prompt(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._runtime().request_v2 = Mock(side_effect=[None, None, [], {}, {'time': {'busy': 1, 'idle': 2}}, []])
        with patch.object(gateway, '_ensure_workspace_mcp') as register:
            events = list(gateway.stream_response(session={'agent_session_id': 's1'}, user_message='修改机位',
                context={'page_type': 'linknow_agent', 'scene': 'canvas_creation', 'state_token': 'short-lived-test'}))
        register.assert_called_once()
        calls = gateway._runtime().request_v2.call_args_list
        instruction = next(call for call in calls if '/instructions/entries/' in call.args[1])
        prompt = next(call for call in calls if call.args[1].endswith('/prompt'))
        self.assertLess(calls.index(instruction), calls.index(prompt))
        self.assertIn('基础版本', instruction.kwargs['json']['value'])
        self.assertEqual(events[-1]['type'], 'done')

    def test_legacy_runtime_fails_explicitly_for_state_editing(self):
        gateway = AgentGateway()
        gateway._v2 = False
        gateway.server_base_url = 'http://agent'
        with patch.object(gateway, 'ensure_remote_session') as create:
            events = list(gateway.stream_response(session={}, user_message='修改机位', context={'state_token': 'test'}))
        create.assert_not_called()
        self.assertEqual(events[0]['type'], 'error')
        self.assertIn('OpenCode v2', events[0]['message'])

    def test_missing_runtime_does_not_fall_back_to_fake_edit_result(self):
        gateway = AgentGateway()
        gateway.server_base_url = ''
        with patch.object(gateway.local_responder, 'stream_events') as fallback:
            events = list(gateway.stream_response(session={}, user_message='修改机位', context={'state_token': 'test'}))
        fallback.assert_not_called()
        self.assertEqual(events[0]['type'], 'error')
        self.assertNotIn('done', [event['type'] for event in events])

    def test_mcp_registration_failure_prevents_prompt_submission(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        with patch.object(gateway, '_ensure_workspace_mcp', side_effect=RuntimeError('MCP unavailable')):
            with patch.object(gateway._runtime(), 'request_v2') as request:
                with self.assertRaisesMessage(RuntimeError, 'MCP unavailable'):
                    list(gateway.stream_response(session={'agent_session_id': 's1'}, user_message='编辑',
                        context={'page_type': 'linknow_agent', 'scene': 'canvas_creation', 'state_token': 'test'}))
        request.assert_not_called()

    def test_rejected_state_instructions_prevent_prompt_submission(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        gateway._runtime().request_v2 = Mock(side_effect=[None, RuntimeError('instructions rejected')])
        with patch.object(gateway, '_ensure_workspace_mcp'):
            with self.assertRaisesMessage(RuntimeError, 'instructions rejected'):
                list(gateway.stream_response(session={'agent_session_id': 's1'}, user_message='编辑',
                    context={'page_type': 'linknow_agent', 'scene': 'canvas_creation', 'state_token': 'test'}))
        self.assertFalse(any(call.args[1].endswith('/prompt') for call in gateway._runtime().request_v2.call_args_list))
