from unittest.mock import patch
from django.test import TestCase
from apps.mcp.tests import test_workspace_media as fixtures
from apps.mcp.registry import call_tool
from apps.agent.models import WorkspaceGenerationEvent
from apps.agent.services.generation import execute_generation


class MediaEventLifecycleTests(TestCase):
    setUp = fixtures.WorkspaceMediaTests.setUp
    generated_file = fixtures.WorkspaceMediaTests.generated_file

    def test_generation_has_durable_edges_and_retry_does_not_duplicate(self):
        response = call_tool('workspace.generate_image', self.arguments)
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation',
                   return_value={'normalized_output': {'image_url': self.generated_file('image')}}) as generate:
            execute_generation(response['job_id'])
            execute_generation(response['job_id'])
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(list(WorkspaceGenerationEvent.objects.order_by('id').values_list('status', flat=True)),
                         ['queued', 'running', 'succeeded'])
        self.assertEqual(call_tool('workspace.generate_image', self.arguments)['status'], 'succeeded')
        self.assertEqual(WorkspaceGenerationEvent.objects.count(), 3)
        events = call_tool('workspace.read_media_events', {'session_token': self.token})['events']
        self.assertTrue(events[-1]['result']['path'])
        self.assertEqual(events[-1]['request_id'], self.arguments['request_id'])

    def test_broker_failure_is_a_recorded_edge(self):
        self.send_task.side_effect = RuntimeError('offline')
        response = call_tool('workspace.generate_image', self.arguments)
        self.assertEqual(response['status'], 'failed')
        self.assertEqual(list(WorkspaceGenerationEvent.objects.order_by('id').values_list('status', flat=True)),
                         ['queued', 'failed'])
