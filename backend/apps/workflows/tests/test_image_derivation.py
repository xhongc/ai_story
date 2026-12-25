from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.models.models import ModelProvider, ModelUsageLog
from apps.projects.models import Project
from apps.workflows.image_derivation import derive_images, retry_batch_image
from apps.workflows.models import WorkflowCanvas, WorkflowNodeDispatch, WorkflowNodeRun
from apps.workflows.state_service import StateConflict


class ImageDerivationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='batch-owner')
        project = Project.objects.create(user=self.user, name='Batch')
        self.canvas = WorkflowCanvas.objects.create(
            project=project, created_by=self.user, name='Batch', state_revision_enforced=True,
        )
        self.node = self.canvas.nodes.create(node_type='image_generation', node_key='source')
        self.body = dict(operation='batch', node_id=str(self.node.pk), request_id='one',
                         base_revision=0, count=2, input_payload={'prompt': 'Rain'})

    def test_batch_atomically_creates_graph_and_replays_receipt(self):
        ModelProvider.objects.create(name='Image', provider_type='text2image',
                                     model_name='test', api_url='https://example.invalid', api_key='test')
        client = APIClient()
        client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/derive-images/'
        first = client.post(url, self.body, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(client.post(url, self.body, format='json').data, first.data)
        self.assertEqual(self.canvas.nodes.count(), 3)
        self.assertEqual(WorkflowNodeRun.objects.filter(canvas=self.canvas).count(), 2)
        response = client.get(f'/api/v1/workflows/canvases/{self.canvas.pk}/execution-request/',
                              {'request_id': first.data['execution_request_id']})
        self.assertEqual({str(run['node']) for run in response.data['runs']}, set(first.data['node_ids']))

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"1","per_image":"0.60"}')
    def test_over_budget_batch_leaves_graph_and_queue_unchanged(self):
        with self.assertRaisesMessage(ValidationError, '超过单批预算'):
            derive_images(self.user, self.canvas.pk, self.body)
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)
        self.assertEqual(self.canvas.nodes.count(), 1)
        self.assertFalse(self.canvas.state_changes.exists())
        self.assertFalse(WorkflowNodeDispatch.objects.filter(node_run__canvas=self.canvas).exists())

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"2","per_image":"0.60","daily_limit":"1.50"}')
    def test_daily_budget_counts_each_batch_once(self):
        ModelProvider.objects.create(name='Image', provider_type='text2image',
                                     model_name='test', api_url='https://example.invalid', api_key='test')
        first = derive_images(self.user, self.canvas.pk, self.body)
        self.assertEqual(derive_images(self.user, self.canvas.pk, self.body), first)
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.post(f'/api/v1/workflows/canvases/{self.canvas.pk}/derive-images/', {
            **self.body, 'request_id': 'two', 'base_revision': first['revision'], 'count': 1,
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'image_batch_budget_exceeded')
        self.assertEqual(response.data['budget'], {
            'scope': 'canvas_daily', 'unit': 'USD', 'amount': '0.60', 'limit': '1.50', 'used': '1.20',
        })
        command = self.canvas.execution_requests.get()
        self.assertEqual(command.payload['image_batch_budget'], {
            'unit': 'USD', 'amount': '1.20', 'state': 'reserved',
        })
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, first['revision'])
        self.assertEqual(self.canvas.node_runs.count(), 2)

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"1","per_image":"0.60"}')
    def test_owner_can_confirm_exact_batch_quote_once(self):
        ModelProvider.objects.create(name='Image', provider_type='text2image', model_name='fixture')
        client = APIClient()
        client.force_authenticate(self.user)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/derive-images/'
        quote = client.post(endpoint, self.body, format='json')
        self.assertEqual(quote.status_code, 400)
        self.assertEqual(self.canvas.node_runs.count(), 0)
        approved = {**self.body, 'budget_approval': quote.data['budget_approval']}
        self.assertEqual(client.post(endpoint, {**approved, 'count': 1}, format='json').status_code, 400)
        from unittest.mock import patch
        import time

        expired_at = time.time() + 301
        with patch('django.core.signing.time.time', return_value=expired_at):
            expired = client.post(endpoint, approved, format='json')
        self.assertEqual(expired.status_code, 400)
        self.assertEqual(self.canvas.node_runs.count(), 0)
        result = client.post(endpoint, approved, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        with patch('django.core.signing.time.time', return_value=expired_at):
            replay = client.post(endpoint, approved, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data, result.data)
        self.assertEqual(self.canvas.node_runs.count(), 2)
        self.assertEqual(self.canvas.execution_requests.count(), 1)

    def test_invalid_execution_rolls_back_graph_and_history(self):
        self.body['input_payload']['model'] = 'missing'
        with self.assertRaises(ValidationError):
            derive_images(self.user, self.canvas.pk, self.body)
        self.assertEqual(self.canvas.nodes.count(), 1)
        self.assertFalse(self.canvas.state_changes.exists())
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"2","per_image":"0.60","daily_limit":"1.50"}')
    def test_daily_budget_uses_reported_batch_cost_after_all_children_finish(self):
        ModelProvider.objects.create(name='Image', provider_type='text2image',
                                     model_name='test', api_url='https://example.invalid', api_key='test')
        first = derive_images(self.user, self.canvas.pk, self.body)
        command = self.canvas.execution_requests.get()
        self.canvas.node_runs.filter(pk__in=command.run_ids).update(status='completed')
        client = APIClient()
        client.force_authenticate(self.user)
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/execution-request/'
        query = {'request_id': command.request_id}
        for index, run_id in enumerate(command.run_ids):
            log = ModelUsageLog.objects.create(
                user=self.user, project_id=self.canvas.project_id, source='workflow',
                cost='1.25' if index == 0 else '0.25', cost_unit='USD',
                cost_source='reported', status='success' if index == 0 else 'running',
                request_data={'context': {'node_run_id': run_id}},
            )
            if index == 0:
                budget = client.get(endpoint, query).data['budget']
                self.assertEqual(budget['state'], 'unknown')
                self.assertEqual(budget['amount'], '1.85000000')
                with self.assertRaises(ValidationError) as exceeded:
                    derive_images(self.user, self.canvas.pk, {
                        **self.body, 'request_id': 'two', 'base_revision': first['revision'], 'count': 1,
                    })
                self.assertEqual(exceeded.exception.detail['code'], 'image_batch_budget_exceeded')
                log.cost = '0.25'
                log.save(update_fields=['cost'])
        self.assertEqual(client.get(endpoint, query).data['budget']['state'], 'unknown')
        log.response_data = {'metadata': {'provider_status_confirmed': True}}
        log.save(update_fields=['response_data'])
        self.assertEqual(client.get(endpoint, query).data['budget'], {
            'unit': 'USD', 'state': 'settled', 'amount': '0.50000000', 'reserved_amount': '1.20',
        })
        second = derive_images(self.user, self.canvas.pk, {
            **self.body, 'request_id': 'two', 'base_revision': first['revision'], 'count': 1,
        })
        self.assertEqual(len(second['node_ids']), 1)
        from apps.workflows.image_derivation import _daily_settlements, image_batch_settlement

        commands = self.canvas.execution_requests.order_by('pk')
        expected = [image_batch_settlement(command) for command in commands]
        with self.assertNumQueries(3):
            self.assertEqual(list(_daily_settlements(self.canvas, commands)), expected)

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"2","per_image":"0.60","daily_limit":"1.50"}')
    def test_cancelled_before_claim_releases_batch_budget(self):
        from django.utils import timezone
        from apps.workflows.image_derivation import image_batch_settlement

        ModelProvider.objects.create(name='Image', provider_type='text2image', model_name='fixture')
        first = derive_images(self.user, self.canvas.pk, self.body)
        command = self.canvas.execution_requests.get()
        runs = self.canvas.node_runs.filter(pk__in=command.run_ids)
        runs.filter(pk=command.run_ids[0]).update(status='cancelled')
        self.assertEqual(image_batch_settlement(command), {
            'unit': 'USD', 'state': 'reserved', 'amount': '0.60', 'reserved_amount': '1.20',
        })
        runs.update(status='cancelled')
        runs.filter(pk=command.run_ids[0]).update(started_at=timezone.now())
        self.assertEqual(image_batch_settlement(command), {
            'unit': 'USD', 'state': 'unknown', 'amount': '0.60', 'reserved_amount': '1.20',
        })
        runs.update(started_at=None)
        self.assertEqual(image_batch_settlement(command)['state'], 'released')
        self.assertEqual(len(derive_images(self.user, self.canvas.pk, {
            **self.body, 'request_id': 'two', 'base_revision': first['revision'],
        })['node_ids']), 2)

    def test_retry_only_failed_image_and_replay_original_retry(self):
        ModelProvider.objects.create(name='Image', provider_type='text2image',
                                     model_name='test', api_url='https://example.invalid', api_key='test')
        receipt = derive_images(self.user, self.canvas.pk, self.body)
        failed, succeeded = [self.canvas.node_runs.get(node_id=node_id) for node_id in receipt['node_ids']]
        failed.status = 'failed'
        failed.save(update_fields=['status'])
        succeeded.status = 'completed'
        succeeded.save(update_fields=['status'])
        WorkflowNodeDispatch.objects.filter(node_run=failed).update(status='unknown')
        with self.assertRaises(StateConflict):
            retry_batch_image(self.user, self.canvas.pk, failed.pk)
        WorkflowNodeDispatch.objects.filter(node_run=failed).update(status='sent')
        with self.assertRaises(StateConflict):
            retry_batch_image(self.user, self.canvas.pk, succeeded.pk)
        client = APIClient()
        client.force_authenticate(self.user)
        url = f'/api/v1/workflows/node-runs/{failed.pk}/retry-image/'
        first = client.post(url, {}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(client.post(url, {}, format='json').data['id'], first.data['id'])
        self.assertEqual(first.data['node'], failed.node_id)
        self.assertEqual(self.canvas.nodes.count(), 3)
        self.assertEqual(self.canvas.node_runs.count(), 3)

    def test_split_publication_is_once_per_run_without_execution(self):
        run = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.node, node_key='source', node_type='image_generation',
            status='completed', input_payload={'operation': 'grid_split'},
            normalized_output={'tiles': [
                {'row_index': 0, 'col_index': 0, 'tile_image_url': '/storage/tile.png'},
            ]},
        )
        body = dict(operation='tiles', node_id=str(self.node.pk), run_id=str(run.pk),
                    base_revision=0, request_id='tile-publication')
        first = derive_images(self.user, self.canvas.pk, body)
        child = self.canvas.nodes.get(pk=first['node_ids'][0])
        child.title = '手工调整'
        child.save(update_fields=['title'])
        self.assertEqual(derive_images(self.user, self.canvas.pk, {
            **body, 'base_revision': 1, 'request_id': 'another-tab',
        }), first)
        self.assertEqual(self.canvas.nodes.get(pk=child.pk).title, '手工调整')
        self.assertEqual(child.latest_output, {})
        self.assertEqual(WorkflowNodeRun.objects.filter(canvas=self.canvas).count(), 1)
