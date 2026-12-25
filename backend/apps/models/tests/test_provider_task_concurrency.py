from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.db import close_old_connections, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.models.audit import ModelCall
from apps.models.models import ModelProvider
from apps.models.provider_tasks import refresh_provider_task
from core.ai_client.volcengine_image2video_client import VolcengineImage2VideoClient


@skipUnlessDBFeature('has_select_for_update')
class ProviderTaskConcurrencyTests(TransactionTestCase):
    def test_late_finish_preserves_concurrent_provider_refresh(self):
        provider = ModelProvider.objects.create(
            name='Video fixture', provider_type='image2video', model_name='fixture',
            api_url='https://example.com/api',
            executor_class='core.ai_client.volcengine_image2video_client.VolcengineImage2VideoClient',
        )
        client = VolcengineImage2VideoClient(
            api_url=provider.api_url, api_token='fixture', model=provider.model_name,
        )
        call = ModelCall(provider, {})
        row = type(call.row).objects.get(pk=call.row.pk)
        row.response_data = {'metadata': {
            'task_id': 'fixture-task', 'request_url': client._build_create_task_url(),
        }}
        row.save(update_fields=['response_data'])
        locking_read_started = Event()

        def observe_lock(execute, sql, params, many, context):
            if 'FOR UPDATE' in sql.upper():
                locking_read_started.set()
            return execute(sql, params, many, context)

        def finish():
            close_old_connections()
            try:
                with connections['default'].execute_wrapper(observe_lock):
                    call.finish({'metadata': {'outcome_unknown': True}}, error='late timeout')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with (
                transaction.atomic(),
                patch('apps.models.provider_tasks.create_ai_client_for_user', return_value=client),
                patch.object(client, '_get_volc_task', return_value={
                    'status': 'expired', 'usage': {'cost': '0.25', 'currency': 'USD'},
                }),
            ):
                refresh_provider_task(row)
                future = pool.submit(finish)
                self.assertTrue(locking_read_started.wait(5))
                self.assertFalse(future.done())
            future.result(timeout=5)

        row.refresh_from_db()
        self.assertEqual(row.error_message, 'late timeout')
        self.assertEqual(row.response_data['metadata']['provider_status'], 'expired')
        self.assertTrue(row.response_data['metadata']['provider_status_confirmed'])
        self.assertNotIn('outcome_unknown', row.response_data['metadata'])
        self.assertEqual(str(row.cost), '0.25000000')
