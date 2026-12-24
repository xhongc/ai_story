from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature

from apps.models.models import ModelProvider, ModelUsageLog
from apps.models.services import ConnectionTestBudgetError, start_connection_test


@skipUnlessDBFeature('has_select_for_update')
@override_settings(MODEL_CONNECTION_TEST_BUDGET='{"unit":"USD","limit":"1","text2image":"0.60"}')
class ConnectionBudgetConcurrencyTests(TransactionTestCase):
    def test_parallel_requests_share_one_daily_budget(self):
        user = get_user_model().objects.create_user(username='connection-budget')
        provider = ModelProvider.objects.create(
            name='Connection budget fixture', provider_type='text2image', model_name='fixture',
        )
        ready = Barrier(2)

        def reserve():
            try:
                ready.wait(timeout=5)
                try:
                    start_connection_test(provider, {}, user.pk)
                except ConnectionTestBudgetError as exc:
                    self.assertIn('超过今日预算', str(exc))
                    return 'rejected'
                return 'reserved'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(reserve) for _ in range(2)]
            self.assertCountEqual([attempt.result(timeout=10) for attempt in attempts], ['reserved', 'rejected'])
        self.assertEqual(ModelUsageLog.objects.filter(user=user, source='test', status='running').count(), 1)
