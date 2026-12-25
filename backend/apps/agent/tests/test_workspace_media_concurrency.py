from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agent.models import WorkspaceGeneration, WorkspaceSession
from apps.agent.services.generation import GENERATION_TIMEOUT, execute_generation, refresh_generation
from apps.models.audit import ModelCall
from apps.models.models import ModelProvider


@skipUnlessDBFeature('has_select_for_update')
class WorkspaceMediaConcurrencyTests(TransactionTestCase):
    def test_late_worker_preserves_budget_settled_by_another_connection(self):
        owner = get_user_model().objects.create_user(username='late-media-owner')
        session = WorkspaceSession.objects.create(user=owner, payload={'running': True, 'run_id': 'late'})
        provider = ModelProvider.objects.create(name='Fixture', provider_type='text2image', model_name='fixture')
        job = WorkspaceGeneration.objects.create(
            session=session, request_id='late', run_id='late', kind='text2image',
            payload={'model': str(provider.pk), 'reference_paths': [],
                     'budget': {'unit': 'USD', 'amount': '1', 'state': 'reserved'}},
        )
        reported, reconciled = Event(), Event()

        def supply(payload, user_id):
            ModelCall(provider, payload, user_id=user_id).finish({'usage': {'cost': '0.40', 'currency': 'USD'}})
            reported.set()
            if not reconciled.wait(10):
                raise RuntimeError('Reconciliation did not finish')
            raise TimeoutError('Fixture timed out after reporting cost')

        def run_worker():
            try:
                execute_generation(job.pk)
            finally:
                connections.close_all()

        with (
            patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation', side_effect=supply),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            worker = pool.submit(run_worker)
            try:
                self.assertTrue(reported.wait(5))
                WorkspaceGeneration.objects.filter(pk=job.pk).update(
                    updated_at=timezone.now() - GENERATION_TIMEOUT - timedelta(seconds=1),
                )
                job.refresh_from_db()
                refresh_generation(job)
                self.assertEqual(job.status, 'unknown')
                budget = job.result['budget']
                self.assertEqual(budget['state'], 'settled')
            finally:
                reconciled.set()
            worker.result(timeout=10)

        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIn('MODEL_TIMEOUT', job.error)
        self.assertEqual(job.result['budget'], budget)

    def test_cancel_and_worker_claim_have_one_winner(self):
        owner = get_user_model().objects.create_user(username='media-race-owner')
        session = WorkspaceSession.objects.create(
            user=owner, payload={'running': True, 'run_id': 'race'},
        )
        provider = ModelProvider.objects.create(name='Fixture', provider_type='text2image', model_name='fixture')
        job = WorkspaceGeneration.objects.create(
            session=session, request_id='race', run_id='race', kind='text2image',
            payload={'model': str(provider.pk), 'reference_paths': [],
                     'budget': {'unit': 'USD', 'amount': '1', 'state': 'reserved'}},
        )
        endpoint = f'/api/v1/agent/workspaces/{session.pk}/queued-media/{job.pk}/cancel/'
        ready = Barrier(2)

        def cancel():
            try:
                client = APIClient()
                client.force_authenticate(owner)
                ready.wait(timeout=5)
                return client.post(endpoint).status_code
            finally:
                connections.close_all()

        def claim():
            try:
                ready.wait(timeout=5)
                execute_generation(job.pk)
            finally:
                connections.close_all()

        with (
            patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation',
                  side_effect=RuntimeError('fixture supplier failure')) as supplier,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            cancellation = pool.submit(cancel)
            worker = pool.submit(claim)
            status = cancellation.result(timeout=10)
            worker.result(timeout=10)

        job.refresh_from_db()
        self.assertIn(status, (200, 409))
        if status == 200:
            self.assertEqual(job.status, 'cancelled')
            self.assertEqual(job.result['budget']['state'], 'released')
            supplier.assert_not_called()
        else:
            self.assertEqual(job.status, 'failed')
            self.assertEqual(job.result['budget']['state'], 'unknown')
            supplier.assert_called_once()
