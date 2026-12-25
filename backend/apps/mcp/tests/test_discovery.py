from unittest.mock import patch
from django.test import SimpleTestCase, override_settings
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool, list_tools
from apps.mcp.rpc import MCPServerView
from apps.agent.services.gateway import AgentGateway


class DiscoveryTests(SimpleTestCase):
    def test_small_prefix_and_group_pagination(self):
        self.assertEqual({row['name'] for row in list_tools(profile='discovery')}, {'tools.discover', 'tools.invoke'})
        groups = call_tool('tools.discover')['groups']
        self.assertNotIn('discovery', {row['key'] for row in groups})
        page = call_tool('tools.discover', {'group': 'native_state'})
        self.assertEqual(len(page['tools']), 10)
        self.assertEqual(page['next_offset'], 10)
        self.assertIn('inputSchema', page['tools'][0])
        for args in ({'group': 'missing'}, {'group': 'native_state', 'offset': -1}):
            with self.assertRaises(MCPToolError):
                call_tool('tools.discover', args)

    def test_invocation_preserves_arguments_and_business_checks(self):
        from apps.mcp.registry import TOOLS_BY_NAME
        tool = TOOLS_BY_NAME['workflow.read_work_overview']
        with patch.dict(tool, handler=lambda args: args):
            self.assertEqual(call_tool('tools.invoke', {'name': tool['name'], 'arguments': {'x': 1}}), {'x': 1})
        with self.assertRaises(MCPToolError):
            call_tool('tools.invoke', {'name': tool['name'], 'arguments': {'state_token': 'invalid'}})
        with self.assertRaises(MCPToolError):
            call_tool('tools.invoke', {'name': 'tools.invoke', 'arguments': {}})

    def test_rpc_profile_is_optional(self):
        request = {'id': 1, 'method': 'tools/list'}
        view = MCPServerView()
        self.assertEqual(len(view._handle_request(request, profile='discovery')['result']['tools']), 2)
        self.assertGreater(len(view._handle_request(request)['result']['tools']), 2)

    @override_settings(AGENT_MCP_DISCOVERY_ENABLED=True, AGENT_MCP_SERVER_URL='http://backend/mcp/?existing=1', MCP_ACCESS_TOKEN='token')
    def test_gateway_uses_small_prefix_and_short_prompt(self):
        gateway = AgentGateway()
        with patch.object(gateway, '_v2_request') as request:
            gateway._ensure_workspace_mcp()
        self.assertIn('profile=discovery', request.call_args_list[0].kwargs['json']['config']['url'])
        prompt = gateway._build_system_prompt({'state_token': 'run-token'}, {})
        self.assertIn('tools.invoke', prompt)
        self.assertIn('工作概览', prompt)
        self.assertNotIn('先从 list_project_assets 读取全部分页', prompt)

    @override_settings(MCP_ACCESS_TOKEN='test-token')
    def test_sse_keeps_the_discovery_profile_on_its_session(self):
        import json
        from urllib.parse import urlsplit
        auth = {'HTTP_AUTHORIZATION': 'Bearer test-token'}
        response = self.client.get('/mcp/?profile=discovery', HTTP_ACCEPT='text/event-stream', **auth)
        stream = iter(response.streaming_content)
        endpoint = next(stream).decode().split('data: ', 1)[1].strip()
        target = urlsplit(endpoint)
        self.client.post(target.path + '?' + target.query,
                         data=json.dumps({'id': 1, 'method': 'tools/list'}),
                         content_type='application/json', **auth)
        event = json.loads(next(stream).decode().split('data: ', 1)[1])
        response.close()
        self.assertEqual(len(event['result']['tools']), 2)
