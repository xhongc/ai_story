from unittest.mock import Mock, patch
from django.test import SimpleTestCase, override_settings
from apps.agent.services.gateway import AgentGateway


class GatewayV2Tests(SimpleTestCase):
    def test_legacy_interrupt_during_prompt_submission_aborts_remote_execution(self):
        gateway = AgentGateway()
        gateway.server_base_url = 'http://agent'
        response = Mock()
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._submit_prompt = Mock()
        gateway._iter_sse_events = Mock()
        manager = Mock()
        manager.workspace_run_active.side_effect = [True, False]
        with patch.object(gateway, '_is_v2', return_value=False), patch.object(gateway, 'abort_session') as abort:
            events = list(gateway.stream_response(
                session={'agent_session_id': 's1', 'run_id': 'r1'},
                user_message='hi', context={}, manager=manager, user_id=1, scope_key='canvas',
            ))
        self.assertEqual(events, [])
        gateway._submit_prompt.assert_called_once()
        abort.assert_called_once_with('s1')
        response.close.assert_called_once()
        gateway._iter_sse_events.assert_not_called()

    def test_remote_interruption_does_not_publish_success_or_ui_intents(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.execution.interrupted', 'data': {'sessionID': 's1'}},
        ]))
        gateway._runtime().request_v2 = Mock(side_effect=[None, [], {}])
        events = list(gateway.stream_response(
            session={'agent_session_id': 's1'}, user_message='hi', context={},
        ))
        self.assertEqual(events, [{'type': 'connected'}, {'type': 'done', 'status': 'interrupted'}])
        response.close.assert_called_once()

    def test_reasoning_tools_and_forms_are_forwarded_without_interrupting(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        form = {'id': 'form_1', 'sessionID': 's1', 'title': '故事方向',
                'fields': [{'key': 'genre', 'type': 'string', 'required': True}]}
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.reasoning.delta', 'data': {'sessionID': 'other', 'delta': 'private'}},
            {'type': 'session.reasoning.delta', 'data': {'sessionID': 's1', 'assistantMessageID': 'm1', 'ordinal': 0, 'delta': '先确认'}},
            {'type': 'session.reasoning.ended', 'data': {'sessionID': 's1', 'assistantMessageID': 'm1', 'ordinal': 0, 'text': '先确认方向'}},
            {'type': 'session.tool.input.started', 'data': {'sessionID': 's1', 'id': 't1', 'name': 'question'}},
            {'type': 'form.created', 'data': {'form': form}},
            {'type': 'form.replied', 'data': {'sessionID': 's1', 'id': 'form_1', 'answer': {'genre': '悬疑'}}},
            {'type': 'session.tool.success', 'data': {'sessionID': 's1', 'id': 't1', 'content': [{'type': 'text', 'text': '悬疑'}]}},
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._runtime().request_v2 = Mock(side_effect=[None, [], {}, {'time': {'busy': 1, 'idle': 2}}, []])
        with patch.object(gateway, 'abort_session') as abort:
            events = list(gateway.stream_response(session={'agent_session_id': 's1'}, user_message='创作', context={}))
        abort.assert_not_called()
        self.assertEqual(''.join(e['content'] for e in events if e['type'] == 'reasoning'), '先确认方向')
        forms = [e['form'] for e in events if e['type'] == 'form']
        self.assertEqual(forms[0]['fields'], form['fields'])
        self.assertEqual(forms[1]['state'], {'status': 'answered', 'answer': {'genre': '悬疑'}})
        tools = [e for e in events if e['type'] == 'tool_call']
        self.assertEqual([e['part']['id'] for e in tools], ['t1', 't1'])
        self.assertEqual(tools[-1]['status'], 'completed')
        self.assertEqual(events[-1]['type'], 'done')

    def test_comic_prompt_is_attached_before_sending_user_message(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._runtime().request_v2 = Mock(side_effect=[
            None, None, [], {}, {'time': {'busy': 1, 'idle': 2}}, [],
        ])
        with patch.object(gateway, '_ensure_workspace_mcp'):
            list(gateway.stream_response(
                session={'agent_session_id': 's1'}, user_message='生成首帧',
                context={'page_type': 'comic_workspace', 'media_session_token': 'test-session-token'},
            ))
        calls = gateway._runtime().request_v2.call_args_list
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
        gateway._runtime().request_v2 = Mock(side_effect=[None, RuntimeError('instruction rejected')])
        with patch.object(gateway, '_ensure_workspace_mcp'), self.assertRaisesRegex(RuntimeError, 'instruction rejected'):
            list(gateway.stream_response(
                session={'agent_session_id': 's1'}, user_message='生成首帧',
                context={'page_type': 'comic_workspace'},
            ))
        self.assertFalse(any(call.args[1].endswith('/prompt') for call in gateway._runtime().request_v2.call_args_list))

    @override_settings(AGENT_MCP_DISCOVERY_ENABLED=False, MCP_ACCESS_TOKEN='mcp-test', AGENT_MCP_SERVER_URL='http://backend/mcp/')
    def test_workspace_registers_mcp_in_its_own_location(self):
        gateway = AgentGateway()
        gateway.project_directory = '/workspace/one'
        with patch.object(gateway._runtime(), 'request_v2') as request:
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
        gateway._runtime().request_v2 = Mock(side_effect=[None, [{'id': 'old'}],
            {}, {'time': {'busy': 1, 'idle': 2}}, [{'id': 'new', 'content': [{'type': 'text', 'text': 'new'}]}]])
        events = list(gateway.stream_response(session={'agent_session_id': 's1'}, user_message='hi', context={}))
        self.assertEqual(events[-2]['content'], 'new')
        self.assertEqual(events[-1]['type'], 'done')
        self.assertTrue(any(call.args[1] == '/api/session/s1/prompt' for call in gateway._runtime().request_v2.call_args_list))
        response.close.assert_called_once()

    def test_interrupt_uses_v2_endpoint(self):
        gateway = AgentGateway()
        gateway.server_base_url = 'http://agent'
        gateway._v2 = True
        with patch.object(gateway._runtime(), 'request_v2', return_value={'interrupted': True}) as request:
            self.assertTrue(gateway.abort_session('s1'))
            request.assert_called_once_with('POST', '/api/session/s1/interrupt')
            request.return_value = {'interrupted': False}
            self.assertFalse(gateway.abort_session('s1'))

    def test_large_image_event_and_following_completion_are_read(self):
        import json
        image = 'data:image/jpeg;base64,' + 'A' * 1400000
        events = [
            {'type': 'session.tool.success', 'data': {'content': [{'type': 'file', 'uri': image}]}},
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]
        wire = ''.join('data: ' + json.dumps(event) + '\r\n\r\n' for event in events).encode()
        response = Mock()
        response.iter_content.return_value = (wire[index:index + 8192] for index in range(0, len(wire), 8192))
        self.assertEqual(list(AgentGateway()._iter_sse_events(response)), events)
        response.iter_content.assert_called_once_with(chunk_size=None, decode_unicode=False)
        preview = AgentGateway._tool_output_for_ui(events[0]['data']['content'])
        self.assertNotIn('AAAA', str(preview))
        self.assertEqual(preview[0]['type'], 'file')

    def test_sse_yields_small_event_without_waiting_for_next_chunk(self):
        response = Mock()
        def chunks():
            yield b'data: {"type":"token","text":"hello"}\n\n'
            raise AssertionError('Should yield before reading another chunk')
        response.iter_content.return_value = chunks()
        stream = AgentGateway()._iter_sse_events(response)
        self.assertEqual(next(stream), {'type': 'token', 'text': 'hello'})
        stream.close()


    def test_canvas_agent_instructions_and_scene_action_are_forwarded(self):
        import json
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        action = {'intent': 'create_director_scene', 'params': {'name': '双人对话', 'scene': {
            'version': 2, 'objects': [{'id': 'person', 'assetId': 'actor_male'}],
            'cameras': [{'id': 'camera'}], 'activeCameraId': 'camera',
        }}}
        text = '场景已准备好。\n```agent-ui\n' + json.dumps({'ui_intents': [action]}) + '\n```'
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.text.delta', 'data': {'sessionID': 's1', 'delta': text}},
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._runtime().request_v2 = Mock(side_effect=[None, None, [], {}, {'time': {'busy': 1, 'idle': 2}}, []])
        events = list(gateway.stream_response(
            session={'agent_session_id': 's1'}, user_message='创建一个双人对话场景',
            context={'page_type': 'linknow_agent', 'scene': 'canvas_creation'},
            ui_context={'allowed_ui_actions': ['create_director_scene'], 'director_scene_contract': {'version': 2}},
        ))
        calls = gateway._runtime().request_v2.call_args_list
        instruction = next(call for call in calls if call.args[1].endswith('/ai-story.canvas'))
        prompt = next(call for call in calls if call.args[1].endswith('/prompt'))
        self.assertLess(calls.index(instruction), calls.index(prompt))
        self.assertIn('create_director_scene', instruction.kwargs['json']['value'])
        self.assertIn('director_scene_contract', instruction.kwargs['json']['value'])
        intent = next(event for event in events if event['type'] == 'ui_intent')
        self.assertEqual(intent['params'], action['params'])
        self.assertEqual(events[-3]['content'], '场景已准备好。')
        self.assertEqual(events[-1]['type'], 'done')
        response.close.assert_called_once()


    def test_v1_canvas_prompt_contains_contract_without_changing_other_page_prompts(self):
        gateway = AgentGateway()
        with patch.object(gateway, '_resolve_model_target', return_value={'provider_id': 'test', 'model_id': 'test', 'variant': ''}), patch.object(gateway, '_assert_runtime_model_available'):
            payload = gateway._build_prompt_payload('搭景', {'page_type': 'linknow_agent', 'scene': 'canvas_creation'}, {'director_scene_contract': {'version': 2}})
            self.assertIn('create_director_scene', payload['system'])
            other = gateway._build_prompt_payload('你好', {'page_type': 'generic'}, {})
            self.assertNotIn('system', other)
        self.assertNotIn('director_scene_contract', gateway._build_system_prompt({'page_type': 'generic'}, {}))


    def test_comic_followup_after_form_keeps_final_suggestion(self):
        gateway = AgentGateway()
        gateway._v2 = True
        gateway.server_base_url = 'http://agent'
        response = Mock(headers={'Content-Type': 'text/event-stream'})
        gateway._session = Mock(return_value=Mock(get=Mock(return_value=response)))
        gateway._iter_sse_events = Mock(return_value=iter([
            {'type': 'session.text.delta', 'data': {'sessionID': 's1', 'delta': '先确认方向。'}},
            {'type': 'form.created', 'data': {'form': {'id': 'f1', 'sessionID': 's1', 'fields': []}}},
            {'type': 'form.replied', 'data': {'sessionID': 's1', 'id': 'f1', 'answer': {}}},
            {'type': 'session.execution.succeeded', 'data': {'sessionID': 's1'}},
        ]))
        gateway._runtime().request_v2 = Mock(side_effect=[None, None, [{'id': 'previous-round'}], {},
            {'time': {'busy': 1, 'idle': 2}}, [{'id': 'current-round', 'content': [{'type': 'text',
                'text': '已按选择整理。\n<next-user-message>继续细化下一镜。</next-user-message>'}]}]])
        with patch.object(gateway, '_ensure_workspace_mcp'):
            events = list(gateway.stream_response(session={'agent_session_id': 's1'},
                user_message='按照刚才的选择继续', context={'page_type': 'comic_workspace'}))
        message = next(event for event in events if event['type'] == 'message')
        self.assertEqual(message['next_message_suggestion'], '继续细化下一镜。')
        self.assertNotIn('<next-user-message>', message['content'])
        self.assertIn('先确认方向', message['content'])
