from unittest.mock import Mock, patch
from django.test import SimpleTestCase
from apps.agent.services.gateway import AgentGateway


class GatewayV2Tests(SimpleTestCase):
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
