from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.models.audit import ModelCall, attach_audit, audit_context, record_agent_message
from apps.models.models import ModelProvider, ModelUsageLog
from core.ai_client.base import AIResponse
from core.ai_client.image_service import ImageGenerationService
from core.ai_client.schemas import Text2ImageRequest


class FakeImageClient:
    def __init__(self, **kwargs):
        pass

    def generate_from_text2image_request(self, request):
        return self._generate_image(request.prompt)

    def _generate_image(self, prompt):
        return AIResponse(success=True, data=[{'url': '/api/v1/content/storage/image/test.png'}],
                          metadata={'usage': {'input_tokens': 12, 'output_tokens': 8, 'cost': '0.03', 'currency': 'USD'}})


class ModelAuditTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('audit-user')
        self.other = get_user_model().objects.create_user('other-audit-user')
        self.provider = ModelProvider.objects.create(name='Image', provider_type='text2image',
            model_name='test-image', api_url='https://example.com/api', api_key='secret-test-key',
            extra_config={'vendor': 'metaso'})

    def test_video_task_id_is_durable_before_supplier_poll(self):
        from core.ai_client.volcengine_image2video_client import VolcengineImage2VideoClient

        client = attach_audit(VolcengineImage2VideoClient(
            api_url='https://example.com/api', api_token='fixture', model='video-fixture',
        ), self.provider)

        def timeout_after_acceptance(*args, **kwargs):
            row = ModelUsageLog.objects.get(model_provider=self.provider)
            self.assertEqual(row.status, 'running')
            self.assertEqual(row.response_data['metadata'], {
                'task_id': 'vendor-task', 'provider_status': 'accepted',
                'request_url': 'https://example.com/api/contents/generations/tasks',
            })
            raise TimeoutError('poll timed out')

        with (
            patch.object(client, '_build_volc_payload', return_value={}),
            patch.object(client, '_create_volc_task', return_value='vendor-task'),
            patch.object(client, '_wait_volc_task', side_effect=timeout_after_acceptance) as poll,
        ):
            client._generate_video(prompt='Fixture')
        poll.assert_called_once()
        row = ModelUsageLog.objects.get(model_provider=self.provider)
        self.assertEqual(row.error_message, 'poll timed out')
        self.assertEqual(row.response_data['metadata']['task_id'], 'vendor-task')
        self.assertEqual(row.response_data['metadata']['provider_status'], 'unknown')
        self.assertIsNone(row.cost)

    def test_owner_can_refresh_metaso_image_and_record_reported_fee(self):
        from core.ai_client.metaso_image_client import MetasoImageClient

        supplier = MetasoImageClient(
            api_url='https://example.invalid/v2/image_generation',
            api_key='fixture', model_name='fixture',
        )
        self.provider.provider_type = 'text2image'
        self.provider.executor_class = 'core.ai_client.metaso_image_client.MetasoImageClient'
        self.provider.save()
        call = ModelCall(self.provider, {}, user_id=self.user.pk)
        call.finish({'metadata': {
            'task_id': 'vendor-task', 'outcome_unknown': True, 'request_url': supplier.api_url,
        }}, error='poll timeout')
        path = f'/api/v1/models/usage-logs/{call.row.pk}/refresh-provider-task/'
        client = APIClient()
        client.force_authenticate(self.user)
        with (
            patch('apps.models.provider_tasks.create_ai_client_for_user', return_value=supplier),
            patch('core.ai_client.metaso_image_client.requests.get') as poll,
            patch('core.ai_client.metaso_image_client.requests.post') as submit,
        ):
            poll.return_value.json.return_value = {
                'task_id': 'different-task', 'task': {'status': 'succeeded'},
            }
            self.assertEqual(client.post(path).status_code, 502)
            poll.return_value.json.return_value = {
                'task_id': 'vendor-task',
                'task': {'status': 'succeeded', 'usage': {'cost': '0.20', 'currency': 'USD'}},
            }
            response = client.post(path)
            self.assertEqual(response.status_code, 200, response.data)
            metadata = response.data['response_data']['metadata']
            self.assertEqual(metadata['provider_status'], 'succeeded')
            self.assertTrue(metadata['provider_status_confirmed'])
            self.assertEqual(response.data['cost_source'], 'reported')
            poll.assert_called_with(
                'https://example.invalid/v2/query/image_generation/vendor-task',
                headers={'Authorization': 'Bearer fixture'}, timeout=10,
            )
            submit.assert_not_called()

    def test_owner_can_refresh_provider_state_and_reported_fee(self):
        from core.ai_client.volcengine_image2video_client import VolcengineImage2VideoClient

        self.provider.provider_type = 'image2video'
        self.provider.executor_class = 'core.ai_client.volcengine_image2video_client.VolcengineImage2VideoClient'
        self.provider.save()
        supplier = VolcengineImage2VideoClient(
            api_url=self.provider.api_url, api_token='fixture', model=self.provider.model_name,
        )
        call = ModelCall(self.provider, {}, user_id=self.user.pk)
        call.finish({'metadata': {
            'task_id': 'vendor-task', 'provider_status': 'unknown',
            'request_url': supplier._build_create_task_url(),
        }}, error='poll timeout')
        path = f'/api/v1/models/usage-logs/{call.row.pk}/refresh-provider-task/'
        client = APIClient()
        with (
            patch('apps.models.provider_tasks.create_ai_client_for_user', return_value=supplier),
            patch.object(supplier, '_get_volc_task', return_value={
                'status': 'cancelled', 'usage': {'cost': '0.20', 'currency': 'USD'},
            }) as poll,
        ):
            client.force_authenticate(self.other)
            self.assertEqual(client.post(path).status_code, 404)
            poll.assert_not_called()
            client.force_authenticate(self.user)

            def finish_while_polling(*args, **kwargs):
                call.finish(error='local timeout during refresh')
                return {'status': 'expired'}

            poll.side_effect = finish_while_polling
            expired = client.post(path)
            self.assertEqual(expired.status_code, 200, expired.data)
            self.assertTrue(expired.data['response_data']['metadata']['provider_status_confirmed'])
            self.assertIsNone(expired.data['cost'])
            self.assertEqual(expired.data['error_message'], 'local timeout during refresh')
            poll.side_effect = None
            poll.reset_mock()
            poll.return_value = {'status': 'expired', 'usage': {'cost': '0.20', 'currency': 'USD'}}
            response = client.post(path)
            self.assertEqual(response.status_code, 200, response.data)
            poll.assert_called_once_with('vendor-task', timeout=10)
            poll.return_value = {'status': 'succeeded', 'usage': {'cost': '0.99', 'currency': 'USD'}}
            self.assertEqual(client.post(path).data, response.data)
            poll.return_value = {
                'id': 'another-task', 'status': 'expired',
                'usage': {'cost': '0.99', 'currency': 'USD'},
            }
            self.assertEqual(client.post(path).status_code, 502)
            self.assertEqual(client.get(path.replace('refresh-provider-task/', '')).data, response.data)
            poll.side_effect = requests.Timeout('fixture')
            self.assertEqual(client.post(path).status_code, 502)
            self.assertEqual(client.get(path.replace('refresh-provider-task/', '')).data, response.data)
        self.assertEqual(response.data['response_data']['metadata']['provider_status'], 'expired')
        self.assertTrue(response.data['can_refresh_provider_task'])
        self.assertEqual(response.data['cost'], '0.20000000')
        self.assertEqual(response.data['cost_source'], 'reported')
        self.assertEqual(response.data['error_message'], 'local timeout during refresh')
        call.row.response_data = {}
        call.finish({'metadata': {'task_id': 'vendor-task', 'provider_status': 'unknown',
                                  'provider_status_confirmed': False}}, error='late timeout')
        self.assertEqual(call.row.response_data['metadata']['provider_status'], 'expired')
        self.assertTrue(call.row.response_data['metadata']['provider_status_confirmed'])
        self.assertEqual(str(call.row.cost), '0.20000000')
        self.assertEqual(call.row.error_message, 'late timeout')

    def test_nested_image_methods_create_one_record_with_real_usage(self):
        client = attach_audit(FakeImageClient(), self.provider)
        client._audit_user_id = self.user.pk
        result = ImageGenerationService.generate(self.provider, Text2ImageRequest(prompt='cat'), client)
        self.assertTrue(result.success)
        row = ModelUsageLog.objects.get()
        self.assertEqual(row.user_id, self.user.pk)
        self.assertEqual(row.vendor, 'metaso')
        self.assertEqual(row.tokens_used, 20)
        self.assertEqual(str(row.cost), '0.03000000')
        self.assertEqual(row.usage['output_count'], 1)

    def test_network_exception_records_unknown_provider_outcome(self):
        class Interrupted:
            def _generate_image(self, **kwargs):
                raise requests.Timeout('fixture timeout')

        client = attach_audit(Interrupted(), self.provider)
        with self.assertRaises(requests.Timeout):
            client._generate_image(prompt='Fixture')
        row = ModelUsageLog.objects.get()
        self.assertEqual(row.status, 'failed')
        self.assertIsNone(row.cost)
        self.assertIs(row.response_data['metadata']['outcome_unknown'], True)

    def test_failure_and_unknown_cost_are_not_free(self):
        class Broken:
            def _generate_video(self, **kwargs):
                raise RuntimeError('request failed: secret-test-key')
        client = attach_audit(Broken(), self.provider)
        with self.assertRaises(RuntimeError):
            client._generate_video(
                prompt='cat', api_key='secret-test-key', image='data:image/png;base64,private',
                metadata={'State_Token': 'state-secret', 'budget_approval': 'approval-secret',
                         'agent_grant': {'run_id': 'private'}, 'request_id': 'original-request'},
            )
        row = ModelUsageLog.objects.get()
        self.assertEqual(row.status, 'failed')
        self.assertIsNone(row.cost)
        self.assertNotIn('secret-test-key', row.error_message)
        self.assertEqual(row.request_data['api_key'], '[redacted]')
        self.assertEqual(row.request_data['image'], '[inline media omitted]')
        self.assertEqual(row.request_data['metadata'], {
            'State_Token': '[redacted]', 'budget_approval': '[redacted]',
            'agent_grant': '[redacted]', 'request_id': 'original-request',
        })

    def test_stream_closing_records_cancellation(self):
        class Streaming:
            def generate_stream(self, **kwargs):
                yield {'type': 'token', 'content': 'a'}
                yield {'type': 'done', 'metadata': {'usage': {'total_tokens': 4}}}
        client = attach_audit(Streaming(), self.provider)
        stream = client.generate_stream(prompt='a')
        next(stream)
        stream.close()
        self.assertEqual(ModelUsageLog.objects.get().status, 'cancelled')

    def test_stream_usage_is_recorded_after_done(self):
        class Streaming:
            def generate_stream(self, **kwargs):
                yield {'type': 'token', 'content': 'a'}
                yield {'type': 'done', 'metadata': {'usage': {'total_tokens': 4}}}
        list(attach_audit(Streaming(), self.provider).generate_stream(prompt='a'))
        self.assertEqual(ModelUsageLog.objects.get().tokens_used, 4)

    @override_settings(MCP_ENABLE_LEGACY_UNSCOPED_TOOLS=True)
    def test_mcp_generation_is_recorded_without_frontend(self):
        from apps.mcp.registry import call_tool
        with patch('core.ai_client.factory.get_executor_class', return_value=FakeImageClient):
            call_tool('image.generate', {'prompt': 'cat', 'model': str(self.provider.pk)})
        self.assertEqual(ModelUsageLog.objects.get().source, 'mcp')

    @override_settings(MODEL_CONNECTION_TEST_BUDGET='{"unit":"USD","limit":"1","text2image":"0.60"}')
    def test_connection_test_budget_reserves_and_counts_reported_cost(self):
        from apps.models.services import ConnectionTestBudgetError, start_connection_test

        first = start_connection_test(self.provider, {}, self.user.pk)
        with self.assertRaisesMessage(ConnectionTestBudgetError, '超过今日预算'):
            start_connection_test(self.provider, {}, self.user.pk)
        first.finish({'usage': {'cost': '0.25', 'currency': 'USD'}})
        second = start_connection_test(self.provider, {}, self.user.pk)
        second.finish(error='timeout')
        with self.assertRaisesMessage(ConnectionTestBudgetError, '超过今日预算'):
            start_connection_test(self.provider, {}, self.user.pk)
        self.assertEqual(ModelUsageLog.objects.filter(source='test').count(), 2)

    def test_snapshot_survives_provider_deletion_and_users_are_isolated(self):
        with audit_context(user_id=self.user.pk, request_id='preview-request'):
            call = ModelCall(self.provider, {'prompt': 'cat'})
            call.finish({'success': True})
        self.provider.delete()
        row = ModelUsageLog.objects.get()
        self.assertIsNone(row.model_provider)
        self.assertEqual(row.model_name, 'test-image')
        client = APIClient()
        client.force_authenticate(self.other)
        self.assertEqual(client.get('/api/v1/models/usage-logs/').data['count'], 0)
        url = '/api/v1/models/usage-logs/'
        self.assertEqual(client.get(url, {'request_id': 'preview-request'}).data['count'], 0)
        self.assertEqual(client.get(f'/api/v1/models/usage-logs/{row.pk}/').status_code, 404)
        client.force_authenticate(self.user)
        self.assertEqual(client.get('/api/v1/models/usage-logs/').data['count'], 1)
        self.assertEqual(client.get(url, {'request_id': 'preview-request'}).data['count'], 1)
        self.assertEqual(client.get(url, {'request_id': 'preview'}).data['count'], 0)
        self.assertEqual(client.get('/api/v1/models/usage-logs/summary/').data['unknown_cost'], 1)

    def test_agent_tool_turns_are_deduplicated_and_keep_zero_cost(self):
        message = {'id': 'message-one', 'time': {'created': 100, 'completed': 150},
                   'model': {'id': 'external-model', 'providerID': 'opencode'}, 'cost': 0,
                   'tokens': {'input': 10, 'output': 3, 'cache': {'read': 20}}, 'content': []}
        for _ in range(2):
            record_agent_message(message, user_id=self.user.pk, session_id='remote', provider_id='opencode/free')
        row = ModelUsageLog.objects.get()
        self.assertEqual(row.source, 'agent')
        self.assertEqual(row.cost, 0)
        self.assertEqual(row.cost_unit, 'USD')
        self.assertEqual(row.usage['cache_read_tokens'], 20)

    def test_completed_stream_does_not_suppress_the_next_call(self):
        class Streaming:
            def generate_stream(self, **kwargs):
                yield {'type': 'done', 'metadata': {'usage': {'total_tokens': 1}}}
        client = attach_audit(Streaming(), self.provider)
        first = client.generate_stream(prompt='one')
        next(first)
        list(client.generate_stream(prompt='two'))
        first.close()
        self.assertEqual(ModelUsageLog.objects.count(), 2)

    def test_summary_keeps_units_separate_and_does_not_leak_other_users(self):
        with audit_context(user_id=self.user.pk):
            ModelCall(self.provider, {}).finish({'usage': {'cost': '0.25', 'currency': 'USD'}})
            ModelCall(self.provider, {}).finish({'usage': {'total_credits': 50}})
        with audit_context(user_id=self.other.pk):
            ModelCall(self.provider, {}).finish({'usage': {'cost': '999', 'currency': 'USD'}})
        client = APIClient()
        client.force_authenticate(self.user)
        data = client.get('/api/v1/models/usage-logs/summary/').data
        self.assertEqual(data['calls'], 2)
        costs = {item['cost_unit']: item['amount'] for item in data['costs']}
        self.assertEqual(costs['USD'], 0.25)
        self.assertEqual(costs['credits'], 50)
        self.assertEqual(client.get(f'/api/v1/models/providers/{self.provider.pk}/usage_logs/').data['count'], 2)

    @patch('apps.ai_proxy.views.requests.post')
    def test_chat_proxy_records_success_and_failure(self, post):
        self.provider.provider_type = 'llm'
        self.provider.save()
        client = APIClient()
        client.force_authenticate(self.user)
        post.return_value.status_code = 200
        post.return_value.json.return_value = {'choices': [], 'usage': {'total_tokens': 12}}
        payload = {'model': str(self.provider.pk), 'messages': [{'role': 'user', 'content': 'hello'}]}
        self.assertEqual(client.post('/api/v1/ai/chat/completions', payload, format='json').status_code, 200)
        post.return_value.status_code = 500
        self.assertEqual(client.post('/api/v1/ai/chat/completions', payload, format='json').status_code, 502)
        self.assertEqual(ModelUsageLog.objects.filter(source='api', user=self.user).count(), 2)
        self.assertEqual(ModelUsageLog.objects.filter(status='failed').count(), 1)

    def test_runtime_records_each_llm_tool_turn_once(self):
        from apps.agent.services.gateway import AgentGateway
        gateway = AgentGateway()
        messages = [
            {'id': key, 'time': {'created': 1, 'completed': 2},
             'model': {'id': 'runtime-model', 'providerID': 'runtime'},
             'tokens': {'input': 5, 'output': 2}, 'content': []}
            for key in ('third', 'second', 'previous', 'older')
        ]
        with patch.object(gateway._runtime(), 'assistant_messages', return_value=messages):
            for _ in range(2):
                gateway._audit_runtime_messages('session', 'previous', self.user.pk, '', str(self.provider.pk))
        self.assertEqual(ModelUsageLog.objects.count(), 2)
        self.assertEqual(set(ModelUsageLog.objects.values_list('model_name', flat=True)), {'runtime-model'})

    @patch('core.ai_client.metaso_h3_client.requests.get')
    def test_metaso_video_usage_keeps_reported_credits(self, get):
        from core.ai_client.metaso_h3_client import MetasoH3Client
        get.return_value.json.return_value = {'total_credits': 123}
        client = MetasoH3Client(api_url='https://metaso.cn/api/minimax/v2/video_generation', api_key='secret')
        task = {'content': {'url': 'https://example.com/video.mp4'}}
        client._extract_video_data_from_task_result(task, 'job')
        self.assertEqual(task['usage']['total_credits'], 123)
        with audit_context(user_id=self.user.pk):
            call = ModelCall(self.provider, {})
            call.finish({'metadata': {'usage': task['usage']}})
        self.assertEqual(ModelUsageLog.objects.get().cost_unit, 'credits')
