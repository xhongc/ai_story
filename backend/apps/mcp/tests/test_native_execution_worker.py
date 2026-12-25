"""MCP -> shared worker -> persistence; only the model HTTP boundary is mocked."""

import json
from unittest.mock import Mock, patch

import requests
from django.test import TestCase

from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.workflows import state_auth
from apps.workflows.models import WorkflowNodeRun
from apps.workflows.tasks import execute_workflow_node_task
from apps.mcp.tests import test_node_execution as fixtures


class NativeExecutionWorkerTests(TestCase):
    # Reuse fixtures/helpers without inheriting and rerunning the original suite.
    issue = fixtures.NodeExecutionToolTests.issue
    payload = fixtures.NodeExecutionToolTests.payload
    execute = fixtures.NodeExecutionToolTests.execute

    def setUp(self):
        fixtures.NodeExecutionToolTests.setUp(self)
        self.post = self.enterContext(patch(
            'apps.workflows.node_executors.execute_rewrite.requests.post',
            side_effect=AssertionError('Unexpected model request'),
        ))

    def submit(self):
        previous_calls = self.post.call_count
        receipt = self.execute(nodes=[{
            'node_id': str(self.node.pk),
            'input_payload': {'model': str(self.provider.pk), 'instruction': '精简对白'},
        }])
        self.assertEqual(self.post.call_count, previous_calls)
        return receipt, WorkflowNodeRun.objects.get()

    def respond(self):
        self.post.side_effect = None
        response = Mock(status_code=200)
        response.iter_lines.return_value = iter([
            'data: ' + json.dumps({'choices': [{'delta': {'content': text}}]})
            for text in ('你好，', '世界。')
        ] + ['data: [DONE]'])
        self.post.return_value = response

    def read_receipt(self):
        return call_tool('workflow.read_execution_request', {
            'state_token': self.token, 'request_id': 'command',
        })

    def test_streamed_model_result_is_saved_and_visible_to_ui_and_agent(self):
        _, run = self.submit()
        self.respond()
        result = execute_workflow_node_task.run(str(run.pk))
        self.assertTrue(result['success'])
        run.refresh_from_db()
        self.node.refresh_from_db()
        self.assertEqual(run.status, 'completed')
        self.assertEqual(run.normalized_output['text'], '你好，世界。')
        self.assertEqual(self.node.latest_output['text'], '你好，世界。')
        self.assertIsNotNone(run.completed_at)
        self.post.assert_called_once()
        request = self.post.call_args.kwargs['json']
        self.assertEqual(request['model'], self.provider.model_name)
        self.assertIn('original', request['messages'][-1]['content'])
        self.assertIn('精简对白', request['messages'][-1]['content'])
        agent = self.read_receipt()
        http = self.client.get(
            f'/api/v1/workflows/canvases/{self.canvas.pk}/execution-request/',
            {'request_id': 'command'},
        )
        self.assertEqual(http.status_code, 200, http.data)
        self.assertEqual(agent['runs'], http.data['runs'])
        self.assertEqual(agent['runs'][0]['status'], 'completed')
        self.assertNotIn(self.provider.api_key, str(agent))
        self.assertNotIn(self.token, str(agent))

    def test_completed_command_and_worker_redelivery_do_not_call_model_again(self):
        _, run = self.submit()
        self.respond()
        execute_workflow_node_task.run(str(run.pk))
        self.assertTrue(execute_workflow_node_task.run(str(run.pk))['skipped'])
        replay, same_run = self.submit()
        self.assertTrue(replay['replayed'])
        self.assertEqual(same_run.pk, run.pk)
        self.post.assert_called_once()
        self.publish.assert_called_once()

    def test_model_http_failure_is_persisted_without_automatic_retry(self):
        _, run = self.submit()
        self.post.side_effect = None
        self.post.return_value = Mock(status_code=503)
        with self.assertRaisesMessage(RuntimeError, '503'):
            execute_workflow_node_task.run(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, 'failed')
        self.assertIn('503', run.error_message)
        self.assertEqual(run.normalized_output, {})
        self.assertEqual(self.read_receipt()['runs'][0]['status'], 'failed')
        self.assertTrue(execute_workflow_node_task.run(str(run.pk))['skipped'])
        self.post.assert_called_once()

    def test_model_timeout_preserves_previous_output(self):
        self.node.latest_output = {'text': 'previous successful result'}
        self.node.save(update_fields=['latest_output'])
        _, run = self.submit()
        self.post.side_effect = requests.Timeout('model timed out')
        with self.assertRaisesMessage(requests.Timeout, 'model timed out'):
            execute_workflow_node_task.run(str(run.pk))
        run.refresh_from_db()
        self.node.refresh_from_db()
        self.assertEqual(run.status, 'failed')
        self.assertEqual(self.node.latest_output, {'text': 'previous successful result'})
        self.assertIsNotNone(run.completed_at)
        self.post.assert_called_once()

    def test_revoked_run_is_cancelled_before_model_http_request(self):
        _, run = self.submit()
        state_auth.revoke(self.user.pk, self.scope, 'agent-run')
        self.assertTrue(execute_workflow_node_task.run(str(run.pk))['skipped'])
        run.refresh_from_db()
        self.assertEqual(run.status, 'cancelled')
        self.assertIsNone(run.started_at)
        self.post.assert_not_called()
        with self.assertRaises(MCPToolError):
            self.read_receipt()
