import json
from unittest.mock import patch
from django.test import SimpleTestCase
from rest_framework.exceptions import PermissionDenied
from apps.mcp.errors import MCPToolError
from apps.mcp.response_guidance import with_guidance
from apps.mcp.rpc import MCPServerView
from apps.workflows.state_service import StateConflict


class ResponseGuidanceTests(SimpleTestCase):
    def call(self, result=None, error=None):
        with patch('apps.mcp.rpc.call_tool', return_value=result, side_effect=error):
            return MCPServerView()._handle_request({
                'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
                'params': {'name': 'workflow.test', 'arguments': {}},
            })['result']

    def test_wrapped_conflict(self):
        error = MCPToolError('版本变化')
        error.__cause__ = StateConflict('版本变化')
        result = self.call(error=error)
        self.assertTrue(result['isError'])
        data = result['structuredContent']
        self.assertEqual(data['error'], '版本变化')
        self.assertEqual(data['error_code'], 'state_conflict')
        self.assertIn('不要强制覆盖', data['guidance']['next_steps'][0])
        self.assertEqual(json.loads(result['content'][0]['text']), data)

    def test_authorization(self):
        result = self.call(error=PermissionDenied('授权失效'))
        self.assertEqual(result['structuredContent']['error_code'], 'authorization_required')

    def test_internal_error_is_sanitized(self):
        result = self.call(error=RuntimeError('secret-provider-key'))
        self.assertNotIn('secret-provider-key', json.dumps(result))
        self.assertEqual(result['structuredContent']['error_code'], 'internal_error')

    def test_queue_receipt_preserved(self):
        original = {'status': 'queued', 'job_id': 'job-1'}
        result = self.call(result=original)
        self.assertFalse(result['isError'])
        self.assertEqual(result['structuredContent']['job_id'], 'job-1')
        self.assertIn('不要重复提交', result['structuredContent']['guidance']['next_steps'][0])
        self.assertNotIn('guidance', original)

    def test_validation_does_not_mean_saved(self):
        self.assertIn('尚未保存', with_guidance({'valid': True})['guidance']['next_steps'][0])

    def test_preserves_domain_guidance_and_other_results(self):
        for result in ({'document': {}}, {'status': 'running', 'guidance': {'custom': True}}):
            self.assertIs(with_guidance(result), result)
