import base64
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, transaction
from django.test import override_settings, skipUnlessDBFeature
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from apps.content.processors.text2image_stage import Text2ImageStageProcessor
from apps.models.models import ModelProvider
from apps.projects.models import Project, ProjectAssetBinding, ProjectStage, Series
from apps.prompts.models import GlobalVariable, PromptTemplate, PromptTemplateSet
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowNodeRun


User = get_user_model()

TINY_PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9pG2N3sAAAAASUVORK5CYII='
)


@skipUnlessDBFeature('has_select_for_update')
class AssetPreviewConfirmationConcurrencyTest(APITransactionTestCase):
    def test_preview_writeback_waits_for_project_transfer(self):
        user = User.objects.create_user(username='preview-lock-owner')
        new_owner = User.objects.create_user(username='preview-lock-new-owner')
        project = Project.objects.create(user=user, name='Preview transfer')
        output = {'items': [{'temp_id': 'hero'}]}
        stage, _ = ProjectStage.objects.update_or_create(
            project=project, stage_type='asset_extraction', defaults={'output_data': output},
        )
        provider = ModelProvider.objects.create(name='Fixture', provider_type='text2image')
        generating, release, locking = Event(), Event(), Event()
        endpoint = reverse('project-asset-extraction-generate-image', args=[project.pk])

        def generate(**kwargs):
            generating.set()
            self.assertTrue(release.wait(timeout=10))
            return SimpleNamespace(success=True, data=[{'url': 'https://example.invalid/preview.png'}])

        def observe(execute, sql, params, many, context):
            if release.is_set() and Project._meta.db_table in sql and 'FOR UPDATE' in sql.upper():
                locking.set()
            return execute(sql, params, many, context)

        def submit():
            try:
                client = APIClient()
                client.force_authenticate(user)
                with connection.execute_wrapper(observe):
                    return client.post(endpoint, {
                        'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4()),
                    }, format='json')
            finally:
                connections.close_all()

        with (
            patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=provider),
            patch('apps.projects.views.create_ai_client_for_user') as create_client,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            create_client.return_value.generate.side_effect = generate
            future = pool.submit(submit)
            try:
                self.assertTrue(generating.wait(timeout=10))
                with transaction.atomic():
                    Project.objects.filter(pk=project.pk).update(user=new_owner)
                    release.set()
                    self.assertTrue(locking.wait(timeout=10))
                    self.assertFalse(future.done())
            finally:
                release.set()
            response = future.result(timeout=10)
        self.assertEqual(response.status_code, 404, response.data)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, output)

    def test_concurrent_preview_reconciliation_claims_once(self):
        from django.utils import timezone

        from apps.models.models import ModelUsageLog
        from apps.projects.asset_preview import reconcile_pending_previews
        from apps.projects.models import ProjectAssetBindingChange

        user = User.objects.create_user(username='preview-reconcile-race')
        project = Project.objects.create(user=user, name='Preview reconciliation')
        provider = ModelProvider.objects.create(name='Metaso fixture', provider_type='text2image')
        receipt = ProjectAssetBindingChange.objects.create(
            project=project, request_id=uuid4(), fingerprint='fixture', result={},
            preview_context={'user_id': str(user.pk), 'provider_id': str(provider.pk)},
            preview_check_at=timezone.now(),
        )
        call = ModelUsageLog.objects.create(
            user=user, project_id=project.pk, model_provider=provider, provider_type='text2image',
            source='api', stage_type='asset_extraction', status='failed',
            response_data={'metadata': {'task_id': 'supplier-task'}},
            request_data={'context': {'request_id': str(receipt.request_id)}},
        )
        contenders = Barrier(2)

        def observe_claim(execute, sql, params, many, context):
            if sql.startswith('UPDATE') and ProjectAssetBindingChange._meta.db_table in sql:
                contenders.wait(timeout=10)
            return execute(sql, params, many, context)

        def reconcile():
            try:
                with connection.execute_wrapper(observe_claim):
                    reconcile_pending_previews()
            finally:
                connections.close_all()

        with (
            patch('apps.models.provider_tasks.can_refresh_provider_task', return_value=True),
            patch('apps.models.provider_tasks.refresh_provider_task') as refresh,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            tasks = [pool.submit(reconcile) for _ in range(2)]
            for task in tasks:
                task.result(timeout=15)
            refresh.assert_called_once_with(call)
        receipt.refresh_from_db()
        self.assertGreater(receipt.preview_check_at, timezone.now())

    def test_concurrent_confirmation_saves_one_asset_and_receipt(self):
        user = User.objects.create_user(username='asset-confirm-replay')
        project = Project.objects.create(user=user, name='Confirmation replay')
        ProjectStage.objects.update_or_create(
            project=project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{
                'temp_id': 'hero', 'key': 'confirmed-hero',
                'generated_image_preview': {'url': 'https://example.invalid/hero.png'},
            }]}},
        )
        receipt_id = str(uuid4())
        url = reverse('project-asset-extraction-confirm-image', args=[project.pk])
        ready = Barrier(2, timeout=10)

        def download(_url):
            ready.wait()
            return SimpleUploadedFile('hero.png', TINY_PNG_BYTES, content_type='image/png')

        def confirm():
            try:
                client = APIClient()
                client.force_authenticate(user)
                return client.post(url, {'temp_id': 'hero', 'request_id': receipt_id}, format='json')
            finally:
                connections.close_all()

        with (
            TemporaryDirectory() as media_root,
            override_settings(MEDIA_ROOT=media_root),
            patch('apps.projects.views.ProjectViewSet._build_image_asset_file', side_effect=download),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(confirm) for _ in range(2)]
            first, second = [future.result(timeout=20) for future in futures]
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(second.status_code, 200, second.data)
            self.assertEqual(first.json(), second.json())
            asset = GlobalVariable.objects.get(created_by=user, key='confirmed-hero')
            self.assertTrue(asset.image_file.storage.exists(asset.image_file.name))
            stored_files = [path for path in Path(media_root).rglob('*') if path.is_file()]
            self.assertEqual(stored_files, [Path(media_root) / asset.image_file.name])
        self.assertEqual(project.asset_bindings.get().asset_id, asset.pk)
        self.client.force_authenticate(user)
        receipt = self.client.get(
            reverse('project-asset-request-receipt', args=[project.pk]), {'request_id': receipt_id},
        )
        self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(receipt.json()['result'], first.json())

    def test_preview_retry_while_supplier_call_is_in_flight(self):
        user = User.objects.create_user(username='asset-preview-race')
        project = Project.objects.create(user=user, name='Preview race')
        ProjectStage.objects.update_or_create(
            project=project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero'}]}},
        )
        provider = ModelProvider.objects.create(name='Fixture', provider_type='text2image')
        url = reverse('project-asset-extraction-generate-image', args=[project.pk])
        payload = {'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4())}
        receipt_url = reverse('project-asset-request-receipt', args=[project.pk])
        query = {'request_id': payload['request_id']}
        started = Event()
        release = Event()

        def generate(**kwargs):
            started.set()
            self.assertTrue(release.wait(timeout=10))
            return SimpleNamespace(success=True, data=[{'url': 'https://example.invalid/hero.png'}])

        def submit():
            try:
                client = APIClient()
                client.force_authenticate(user)
                return client.post(url, payload, format='json')
            finally:
                connections.close_all()

        self.client.force_authenticate(user)
        with (
            patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=provider),
            patch('apps.projects.views.create_ai_client_for_user') as create_client,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            create_client.return_value.generate.side_effect = generate
            future = pool.submit(submit)
            try:
                self.assertTrue(started.wait(timeout=10))
                receipt = self.client.get(receipt_url, query)
                self.assertEqual(receipt.status_code, 200, receipt.data)
                self.assertEqual(receipt.data['status'], 'pending')
                self.assertIsNone(receipt.data['result'])
                pending = self.client.post(url, payload, format='json')
                self.assertEqual(pending.status_code, 409, pending.data)
            finally:
                release.set()
            first = future.result(timeout=10)
            self.assertEqual(first.status_code, 200, first.data)
            receipt = self.client.get(receipt_url, query)
            self.assertEqual(receipt.status_code, 200, receipt.data)
            self.assertEqual(receipt.data['status'], 'completed')
            self.assertEqual(receipt.data['http_status'], first.status_code)
            self.assertEqual(receipt.json()['result'], first.json())
            replay = self.client.post(url, payload, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.json(), first.json())
            create_client.return_value.generate.assert_called_once()

    def test_backfill_checks_stage_after_waiting_for_edit(self):
        self._check_backfill_after_stage_write(apply_assets=False)

    def test_backfill_checks_stage_after_waiting_for_asset_application(self):
        self._check_backfill_after_stage_write(apply_assets=True)

    def test_backfill_checks_stage_after_waiting_for_generic_stage_patch(self):
        self._check_backfill_after_stage_write(apply_assets=False, generic_patch=True)

    def _check_backfill_after_stage_write(self, *, apply_assets, generic_patch=False):
        user = User.objects.create_user(username='asset-backfill-race')
        project = Project.objects.create(user=user, name='Asset backfill')
        canvas = WorkflowCanvas.objects.create(project=project, created_by=user, name='Canvas')
        node = WorkflowNode.objects.create(canvas=canvas, node_key='asset', node_type='asset_extraction')
        stage, _ = ProjectStage.objects.update_or_create(
            project=project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero', 'label': 'Original'}]}},
        )
        self.client.force_authenticate(user)
        created = self.client.post(reverse('workflow-node-run-list'), {
            'node': str(node.pk), 'node_key': node.node_key, 'node_type': node.node_type,
            'status': 'completed', 'normalized_output': {'items': [{'temp_id': 'hero', 'label': 'Late'}]},
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        locking = Event()
        locked_table = Project._meta.db_table
        apply_url = reverse('project-apply-asset-extraction', args=[project.pk])
        apply_payload = {
            'request_id': str(uuid4()),
            'items': [{'temp_id': 'hero', 'action': 'create_new',
                       'asset': {'key': 'backfill-race-hero', 'value': 'Edited'}}],
        }
        if apply_assets:
            stage_response = self.client.get(reverse('stage-detail', args=[stage.pk]))
            self.assertEqual(stage_response.status_code, 200, stage_response.data)
            apply_payload['base_revision'] = stage_response.data['output_revision']

        def observe(execute, sql, params, many, context):
            if locked_table in sql and 'FOR UPDATE' in sql.upper():
                locking.set()
            return execute(sql, params, many, context)

        def backfill():
            try:
                client = APIClient()
                client.force_authenticate(user)
                with connection.execute_wrapper(observe):
                    return client.post(reverse('workflow-node-run-apply', args=[created.data['id']]), {}, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                if apply_assets:
                    edited = self.client.post(apply_url, apply_payload, format='json')
                elif generic_patch:
                    stage_response = self.client.get(reverse('stage-detail', args=[stage.pk]))
                    self.assertEqual(stage_response.status_code, 200, stage_response.data)
                    edited = self.client.patch(
                        reverse('project-update-stage-data', args=[project.pk]),
                        {
                            'stage_name': 'asset_extraction',
                            'base_revision': stage_response.data['output_revision'],
                            'output_data': {'items': [{'temp_id': 'hero', 'label': 'Edited'}]},
                        },
                        format='json',
                    )
                else:
                    edited = self.client.patch(
                        reverse('project-asset-extraction-item', args=[project.pk]),
                        {'temp_id': 'hero', 'label': 'Edited'}, format='json',
                    )
                self.assertEqual(edited.status_code, 200, edited.data)
                future = pool.submit(backfill)
                self.assertTrue(locking.wait(timeout=10))
                self.assertFalse(future.done())
            response = future.result(timeout=10)
        self.assertEqual(response.status_code, 409, response.data)
        stage.refresh_from_db()
        item = stage.output_data['items'][0]
        if apply_assets:
            replay = self.client.post(apply_url, apply_payload, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.json(), edited.json())
            binding = project.asset_bindings.get()
            self.assertEqual(binding.asset.key, 'backfill-race-hero')
            self.assertEqual(item['selected_asset_id'], str(binding.asset_id))
        else:
            self.assertEqual(item['label'], 'Edited')
        self.assertFalse(WorkflowNodeRun.objects.get(pk=created.data['id']).bindings.exists())

    def test_edit_committed_during_download_prevents_confirmation(self):
        user = User.objects.create_user(username='asset-confirm-race')
        project = Project.objects.create(user=user, name='Asset confirmation')
        stage, _ = ProjectStage.objects.update_or_create(
            project=project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{
                'temp_id': 'hero', 'key': 'race-hero',
                'generated_image_preview': {'url': 'https://example.invalid/hero.png'},
            }]}},
        )
        downloading = Event()
        edited = Event()

        def download(url):
            downloading.set()
            self.assertTrue(edited.wait(timeout=10))
            return SimpleUploadedFile('hero.png', TINY_PNG_BYTES, content_type='image/png')

        def confirm():
            try:
                client = APIClient()
                client.force_authenticate(user)
                return client.post(
                    reverse('project-asset-extraction-confirm-image', args=[project.pk]),
                    {'temp_id': 'hero'}, format='json',
                )
            finally:
                connections.close_all()

        self.client.force_authenticate(user)
        with (
            patch('apps.projects.views.ProjectViewSet._build_image_asset_file', side_effect=download),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(confirm)
            try:
                self.assertTrue(downloading.wait(timeout=10))
                response = self.client.patch(
                    reverse('project-asset-extraction-item', args=[project.pk]),
                    {'temp_id': 'hero', 'label': 'Updated during download'}, format='json',
                )
                self.assertEqual(response.status_code, 200, response.data)
            finally:
                edited.set()
            response = future.result(timeout=10)
        self.assertEqual(response.status_code, 409, response.data)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data['items'][0]['label'], 'Updated during download')
        self.assertFalse(GlobalVariable.objects.filter(created_by=user, key='race-hero').exists())
        self.assertFalse(project.asset_bindings.exists())


class Text2ImageAssetPromptTestCase(APITestCase):
    def test_historical_preview_without_supplier_task_leaves_automatic_schedule(self):
        from django.utils import timezone

        from apps.projects.asset_preview import reconcile_pending_previews
        from apps.projects.models import ProjectAssetBindingChange

        receipt = ProjectAssetBindingChange.objects.create(
            project=self.project, request_id=uuid4(), fingerprint='fixture', result={},
            preview_context={'user_id': str(self.user.pk), 'provider_id': str(self.provider.pk)},
            preview_check_at=timezone.now(),
        )
        with patch('apps.models.provider_tasks.refresh_provider_task') as refresh:
            reconcile_pending_previews()
            refresh.assert_not_called()
        receipt.refresh_from_db()
        self.assertIsNone(receipt.preview_check_at)
        self.assertEqual(receipt.result, {})

    def test_metaso_records_task_before_polling_and_exposes_it_in_pending_receipt(self):
        self._check_metaso_preview_recovery('cancelled', 400)

    def test_metaso_recovers_successful_preview(self):
        self._check_metaso_preview_recovery('succeeded', 200, automatic_status='running')

    def test_metaso_recovers_preview_after_audit_success(self):
        self._check_metaso_preview_recovery('succeeded', 200, automatic_status='success')

    def test_metaso_recovery_preserves_later_edit(self):
        self._check_metaso_preview_recovery('succeeded', 409)

    def test_metaso_late_timeout_replays_recovered_preview(self):
        self._check_metaso_preview_recovery('succeeded', 200, refresh_during_poll=True)

    def test_metaso_recovery_rechecks_project_owner_after_query(self):
        self._check_metaso_preview_recovery('succeeded', 200, transfer_during_refresh=True)

    def test_metaso_recovery_rechecks_account_status_after_query(self):
        self._check_metaso_preview_recovery('succeeded', 200, deactivate_during_refresh=True)

    def _check_metaso_preview_recovery(
        self, terminal_status, expected_status, *, automatic_status=None, refresh_during_poll=False,
        transfer_during_refresh=False, deactivate_during_refresh=False,
    ):
        from requests.exceptions import Timeout

        from apps.models.audit import attach_audit
        from core.ai_client.metaso_image_client import MetasoImageClient

        self.client.force_authenticate(self.user)
        ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero'}]}},
        )
        payload = {'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4())}
        url = reverse('project-asset-extraction-generate-image', args=[self.project.pk])
        receipt_url = reverse('project-asset-request-receipt', args=[self.project.pk])
        client = MetasoImageClient(
            api_url='https://example.invalid/image_generation', api_key='fixture', model_name='fixture',
        )
        attach_audit(client, self.provider)
        self.provider.executor_class = 'core.ai_client.metaso_image_client.MetasoImageClient'
        self.provider.save(update_fields=['executor_class'])
        image_url = 'https://example.invalid/preview.png'

        def poll(*args, **kwargs):
            from apps.projects.models import ProjectAssetBindingChange

            saved = ProjectAssetBindingChange.objects.get(project=self.project, request_id=payload['request_id'])
            self.assertIsNotNone(saved.preview_check_at)
            self.assertEqual(saved.preview_context['temp_id'], 'hero')
            self.assertEqual(saved.preview_context['prompt'], 'Fixture')
            self.assertEqual(saved.preview_context['user_id'], str(self.user.pk))
            self.assertEqual(saved.preview_context['provider_id'], str(self.provider.pk))
            running = self.client.get(receipt_url, {'request_id': payload['request_id']})
            self.assertEqual(running.status_code, 200, running.data)
            self.assertEqual(running.json()['model_calls'][0]['task_id'], 'supplier-task')
            self.assertEqual(running.json()['model_calls'][0]['status'], 'running')
            if refresh_during_poll:
                call_id = running.json()['model_calls'][0]['id']
                with (
                    patch('apps.models.provider_tasks.create_ai_client_for_user', return_value=client),
                    patch.object(client, 'get_image_task', return_value={
                        'status': terminal_status, 'content': {'url': image_url},
                    }),
                ):
                    refreshed = self.client.post(f'/api/v1/models/usage-logs/{call_id}/refresh-provider-task/')
                    self.assertEqual(refreshed.status_code, 200, refreshed.data)
            raise Timeout('fixture timeout')

        with (
            patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=self.provider),
            patch('apps.projects.views.create_ai_client_for_user', return_value=client),
            patch.object(self.provider, 'api_url', client.api_url),
            patch('core.ai_client.metaso_image_client.requests.post') as submit,
            patch('core.ai_client.metaso_image_client.requests.get', side_effect=poll),
        ):
            submit.return_value.json.return_value = {'task_id': 'supplier-task'}
            first = self.client.post(url, payload, format='json')
            if refresh_during_poll:
                self.assertEqual(first.status_code, 200, first.data)
                self.assertEqual(first.json()['preview']['url'], image_url)
                receipt = self.client.get(receipt_url, {'request_id': payload['request_id']})
                self.assertEqual(first.json(), receipt.json()['result'])
                submit.assert_called_once()
                return
            self.assertEqual(first.status_code, 409, first.data)
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 409)
            submit.assert_called_once()
        receipt = self.client.get(receipt_url, {'request_id': payload['request_id']})
        self.assertEqual(receipt.json()['status'], 'pending')
        self.assertEqual(receipt.json()['model_calls'][0]['task_id'], 'supplier-task')
        self.assertTrue(receipt.json()['model_calls'][0]['outcome_unknown'])
        call_id = receipt.json()['model_calls'][0]['id']
        refresh_url = f'/api/v1/models/usage-logs/{call_id}/refresh-provider-task/'
        if expected_status == 409:
            edit_url = reverse('project-asset-extraction-item', args=[self.project.pk])
            edited = self.client.patch(edit_url, {'temp_id': 'hero', 'label': 'Later'}, format='json')
            self.assertEqual(edited.status_code, 200, edited.data)

        def query_task(*args, **kwargs):
            if deactivate_during_refresh:
                User.objects.filter(pk=self.user.pk).update(is_active=False)
            if transfer_during_refresh:
                new_owner = User.objects.create_user(username='preview-new-owner')
                Project.objects.filter(pk=self.project.pk).update(user=new_owner)
            return {
                'status': terminal_status, 'content': {'url': image_url},
                'usage': {'cost': '0.20', 'currency': 'USD'},
            }

        with (
            patch.object(self.provider, 'api_url', client.api_url),
            patch('apps.models.provider_tasks.create_ai_client_for_user', return_value=client),
            patch.object(client, 'get_image_task', side_effect=query_task),
        ):
            if automatic_status:
                from django.utils import timezone
                from apps.models.models import ModelUsageLog
                from apps.projects.models import ProjectAssetBindingChange
                from apps.projects.tasks import reconcile_asset_previews

                pending = ProjectAssetBindingChange.objects.filter(
                    project=self.project, request_id=payload['request_id'],
                )
                ModelUsageLog.objects.filter(pk=call_id).update(status=automatic_status)
                reconcile_asset_previews()
                self.assertEqual(pending.get().result, {})
                pending.update(preview_check_at=timezone.now())
                reconcile_asset_previews()
                self.assertIsNone(pending.get().preview_check_at)
            else:
                refreshed = self.client.post(refresh_url)
                self.assertEqual(refreshed.status_code, 200, refreshed.data)
            if transfer_during_refresh or deactivate_during_refresh:
                from django.utils import timezone
                from apps.projects.asset_preview import reconcile_pending_previews
                from apps.projects.models import ProjectAssetBindingChange

                saved = ProjectAssetBindingChange.objects.get(
                    project=self.project, request_id=payload['request_id'],
                )
                ProjectAssetBindingChange.objects.filter(pk=saved.pk).update(preview_check_at=timezone.now())
                with patch('apps.models.provider_tasks.refresh_provider_task') as refresh:
                    reconcile_pending_previews()
                    refresh.assert_not_called()
                saved.refresh_from_db()
                self.assertIsNone(saved.preview_check_at)
                self.assertEqual(saved.result, {})
                stage = ProjectStage.objects.get(project=self.project, stage_type='asset_extraction')
                self.assertEqual(stage.output_data['items'], [{'temp_id': 'hero'}])
                if transfer_during_refresh:
                    new_owner = Project.objects.get(pk=self.project.pk).user
                    self.client.force_authenticate(new_owner)
                    self.assertEqual(self.client.get(receipt_url, {'request_id': payload['request_id']}).status_code, 404)
                    self.assertEqual(self.client.post(url, payload, format='json').status_code, 404)
                return
            completed = self.client.get(receipt_url, {'request_id': payload['request_id']}).json()
            self.assertEqual(completed['status'], 'completed')
            audit = completed['model_calls'][0]
            self.assertEqual(audit['provider_status'], terminal_status)
            self.assertTrue(audit['provider_status_confirmed'])
            self.assertFalse(audit['outcome_unknown'])
            self.assertEqual(audit['cost_source'], 'reported')
            self.assertEqual(audit['cost'], '0.20000000')
            self.assertEqual(audit['cost_unit'], 'USD')
            if expected_status == 200:
                self.assertEqual(completed['result']['preview']['url'], image_url)
            else:
                self.assertEqual(completed['result']['provider_status'], terminal_status)
            replay = self.client.post(url, payload, format='json')
            self.assertEqual(replay.status_code, expected_status)
            self.assertEqual(replay.json(), completed['result'])
            stage = ProjectStage.objects.get(project=self.project, stage_type='asset_extraction')
            item = stage.output_data['items'][0]
            if expected_status == 200:
                self.assertEqual(item['generated_image_preview'], completed['result']['preview'])
            elif expected_status == 409:
                self.assertEqual(item['label'], 'Later')
                self.assertNotIn('generated_image_preview', item)

    def test_asset_item_edit_recovers_original_receipt_after_later_edit(self):
        self.client.force_authenticate(self.user)
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero', 'label': 'Original'}]}},
        )
        url = reverse('project-asset-extraction-item', args=[self.project.pk])
        revision = self.client.get(reverse('stage-detail', args=[stage.pk])).data['output_revision']
        payload = {'temp_id': 'hero', 'label': 'First', 'base_revision': revision, 'request_id': str(uuid4())}
        first = self.client.patch(url, payload, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        later = self.client.patch(url, {'temp_id': 'hero', 'label': 'Later'}, format='json')
        self.assertEqual(later.status_code, 200, later.data)

        replay = self.client.patch(url, payload, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json(), first.json())
        receipt_url = reverse('project-asset-request-receipt', args=[self.project.pk])
        receipt = self.client.get(receipt_url, {'request_id': payload['request_id']})
        self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(receipt.json()['result'], first.json())
        changed = self.client.patch(url, {**payload, 'label': 'Changed'}, format='json')
        self.assertEqual(changed.status_code, 409, changed.data)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data['items'][0]['label'], 'Later')

        new_owner = User.objects.create_user(username='item-receipt-new-owner')
        Project.objects.filter(pk=self.project.pk).update(user=new_owner)
        self.client.force_authenticate(new_owner)
        self.assertEqual(self.client.get(receipt_url, {'request_id': payload['request_id']}).status_code, 404)
        self.assertEqual(self.client.patch(url, payload, format='json').status_code, 404)

    def test_asset_confirmation_replays_receipt_without_downloading_again(self):
        self.client.force_authenticate(self.user)
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{
                'temp_id': 'hero', 'key': 'confirmed-hero',
                'generated_image_preview': {'url': 'https://example.invalid/hero.png'},
            }]}},
        )
        url = reverse('project-asset-extraction-confirm-image', args=[self.project.pk])
        revision = self.client.get(reverse('stage-detail', args=[stage.pk])).data['output_revision']
        payload = {'temp_id': 'hero', 'request_id': str(uuid4()), 'base_revision': revision}
        with (
            TemporaryDirectory() as media_root,
            override_settings(MEDIA_ROOT=media_root),
            patch('apps.projects.views.ProjectViewSet._build_image_asset_file',
                  return_value=SimpleUploadedFile('hero.png', TINY_PNG_BYTES, content_type='image/png')) as fetch,
        ):
            first = self.client.post(url, payload, format='json')
            self.assertEqual(first.status_code, 200, first.data)
            stage.delete()
            replay = self.client.post(url, payload, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.json(), first.json())
            changed = self.client.post(url, {**payload, 'key': 'another-hero'}, format='json')
            self.assertEqual(changed.status_code, 409, changed.data)
            fetch.assert_called_once_with('https://example.invalid/hero.png')
        self.assertEqual(self.project.asset_bindings.filter(asset__key='confirmed-hero').count(), 1)

    def test_asset_preview_retries_do_not_generate_twice(self):
        self.client.force_authenticate(self.user)
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero'}]}},
        )
        url = reverse('project-asset-extraction-generate-image', args=[self.project.pk])
        revision = self.client.get(reverse('stage-detail', args=[stage.pk])).data['output_revision']
        payload = {'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4()), 'base_revision': revision}
        receipt_url = reverse('project-asset-request-receipt', args=[self.project.pk])
        query = {'request_id': payload['request_id']}
        self.assertEqual(self.client.get(receipt_url, query).status_code, 404)
        accepted_times = []

        def generate(**kwargs):
            receipt = self.client.get(receipt_url, query)
            self.assertEqual(receipt.status_code, 200, receipt.data)
            self.assertIn('no-store', receipt['Cache-Control'])
            self.assertTrue(receipt.data['accepted_at'])
            accepted_times.append(receipt.data['accepted_at'])
            self.assertEqual(receipt.data['status'], 'pending')
            self.assertIsNone(receipt.data['result'])
            pending = self.client.post(url, payload, format='json')
            self.assertEqual(pending.status_code, 409, pending.data)
            return SimpleNamespace(success=True, data=[{'url': 'https://example.invalid/preview.png'}])

        with (
            patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=self.provider),
            patch('apps.projects.views.create_ai_client_for_user') as create_client,
        ):
            create_client.return_value.generate.side_effect = generate
            first = self.client.post(url, payload, format='json')
            self.assertEqual(first.status_code, 200, first.data)
            replay = self.client.post(url, payload, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.json(), first.json())
            receipt = self.client.get(receipt_url, query)
            self.assertEqual(receipt.status_code, 200, receipt.data)
            self.assertEqual(receipt.data['status'], 'completed')
            self.assertEqual(receipt.data['accepted_at'], accepted_times[0])
            self.assertIn('no-store', receipt['Cache-Control'])
            self.assertEqual(receipt.data['http_status'], 200)
            self.assertEqual(receipt.json()['result'], first.json())
            changed = self.client.post(url, {**payload, 'prompt': 'Changed'}, format='json')
            self.assertEqual(changed.status_code, 409, changed.data)
            stage.delete()
            replay = self.client.post(url, payload, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.json(), first.json())
            create_client.return_value.generate.assert_called_once()
        self.client.force_authenticate(User.objects.create_user(username='other-receipt-user'))
        self.assertEqual(self.client.get(receipt_url, query).status_code, 404)

    def test_asset_preview_replays_reported_failure(self):
        from requests.exceptions import Timeout

        from apps.models.audit import ModelCall, attach_audit
        from apps.models.models import ModelUsageLog

        self.client.force_authenticate(self.user)
        ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero'}]}},
        )
        url = reverse('project-asset-extraction-generate-image', args=[self.project.pk])
        payload = {'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4())}
        receipt_url = reverse('project-asset-request-receipt', args=[self.project.pk])
        with (
            patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=self.provider),
            patch('apps.projects.views.create_ai_client_for_user') as create_client,
        ):
            generate = create_client.return_value.generate
            generate.return_value = SimpleNamespace(success=False, data=None, error='Provider rejected request')
            first = self.client.post(url, payload, format='json')
            replay = self.client.post(url, payload, format='json')
            self.assertEqual(first.status_code, 400, first.data)
            receipt = self.client.get(receipt_url, {
                'request_id': payload['request_id'], 'search': 'unrelated project',
            })
            self.assertEqual(receipt.status_code, 200, receipt.data)
            self.assertEqual(receipt.data['status'], 'completed')
            self.assertEqual(receipt.data['http_status'], 400)
            self.assertEqual(receipt.json()['result'], first.json())
            self.assertEqual(replay.status_code, first.status_code)
            self.assertEqual(replay.json(), first.json())
            generate.assert_called_once()
            generate.reset_mock()
            generate.side_effect = Timeout('fixture timeout')
            audited_client = SimpleNamespace(_generate_image=generate)
            audited_client.generate = lambda **kwargs: audited_client._generate_image(**kwargs)
            attach_audit(audited_client, self.provider)
            timed_out = {**payload, 'request_id': str(uuid4())}
            with patch('apps.projects.views.create_ai_client_for_user', return_value=audited_client):
                first = self.client.post(url, timed_out, format='json')
            self.assertEqual(first.status_code, 409, first.data)
            receipt = self.client.get(receipt_url, {'request_id': timed_out['request_id']})
            self.assertEqual(receipt.status_code, 200, receipt.data)
            self.assertEqual(receipt.data['status'], 'pending')
            timeout_log = ModelUsageLog.objects.get(
                project_id=self.project.pk, request_data__context__request_id=timed_out['request_id'],
            )
            self.assertEqual(receipt.json()['model_calls'], [
                {'id': str(timeout_log.pk), 'status': 'failed', 'cost_source': 'unknown', 'outcome_unknown': True},
            ])
            self.assertEqual(self.client.post(url, timed_out, format='json').json(), first.json())
            generate.assert_called_once()
            generate.side_effect = None
            for images in ([], 'invalid', [{}]):
                with self.subTest(images=images):
                    generate.reset_mock()
                    generate.return_value = SimpleNamespace(success=True, data=images)
                    malformed = {**payload, 'request_id': str(uuid4())}
                    first = self.client.post(url, malformed, format='json')
                    replay = self.client.post(url, malformed, format='json')
                    self.assertEqual(first.status_code, 502, first.data)
                    self.assertEqual(replay.status_code, 502, replay.data)
                    self.assertEqual(replay.json(), first.json())
                    generate.assert_called_once()
            generate.reset_mock()
            def interrupted(**kwargs):
                result = {'success': False, 'error': 'Network interrupted', 'metadata': {'outcome_unknown': True}}
                ModelCall(self.provider, kwargs).finish(result)
                return SimpleNamespace(**result)

            generate.side_effect = interrupted
            unknown = {**payload, 'request_id': str(uuid4())}
            first = self.client.post(url, unknown, format='json')
            replay = self.client.post(url, unknown, format='json')
            self.assertEqual(first.status_code, 409, first.data)
            self.assertIn('结果尚未确认', str(first.data))
            self.assertEqual(replay.status_code, first.status_code)
            self.assertEqual(replay.json(), first.json())
            generate.assert_called_once()
        log = ModelUsageLog.objects.get(
            project_id=self.project.pk, stage_type='asset_extraction',
            request_data__context__request_id=unknown['request_id'],
        )
        self.assertEqual(log.user_id, self.user.pk)
        self.assertEqual(log.request_data['context']['request_id'], unknown['request_id'])
        receipt = self.client.get(receipt_url, {'request_id': unknown['request_id']})
        self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(receipt.data['status'], 'pending')
        self.assertIsNone(receipt.data['result'])
        self.assertEqual(receipt.json()['model_calls'], [
            {'id': str(log.pk), 'status': 'failed', 'cost_source': 'unknown', 'outcome_unknown': True},
        ])

    def test_asset_application_replays_original_receipt(self):
        self.client.force_authenticate(self.user)
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero', 'key': 'receipt-hero'}]}},
        )
        url = reverse('project-apply-asset-extraction', args=[self.project.pk])
        stage_url = reverse('stage-detail', args=[stage.pk])
        initial = self.client.get(stage_url)
        self.assertEqual(initial.status_code, 200, initial.data)
        payload = {
            'request_id': str(uuid4()),
            'base_revision': initial.data['output_revision'],
            'items': [{'temp_id': 'hero', 'action': 'create_new'}],
        }
        item_url = reverse('project-asset-extraction-item', args=[self.project.pk])
        edit = {'temp_id': 'hero', 'label': 'Edit before submission', 'base_revision': payload['base_revision']}
        edited = self.client.patch(item_url, edit, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        stale_edit = self.client.patch(item_url, {**edit, 'label': 'Stale edit'}, format='json')
        self.assertEqual(stale_edit.status_code, 409, stale_edit.data)
        current_revision = stale_edit.data['current_revision']
        self.assertEqual(current_revision, self.client.get(stage_url).data['output_revision'])
        stage.refresh_from_db()
        self.assertEqual(stage.output_data['items'][0]['label'], 'Edit before submission')
        stale = self.client.post(url, payload, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertFalse(self.project.asset_bindings.filter(asset__key='receipt-hero').exists())
        payload['base_revision'] = current_revision
        first = self.client.post(url, payload, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        stage.refresh_from_db()
        stage.output_data['items'][0]['label'] = 'Later edit'
        stage.save(update_fields=['output_data'])

        replay = self.client.post(url, payload, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json(), first.json())
        changed = {**payload, 'items': [{'temp_id': 'hero', 'action': 'skip'}]}
        self.assertEqual(self.client.post(url, changed, format='json').status_code, 409)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data['items'][0]['label'], 'Later edit')
        self.assertEqual(self.project.asset_bindings.filter(asset__key='receipt-hero').count(), 1)

    def test_asset_confirmation_rejects_preview_replaced_during_download(self):
        self.client.force_authenticate(self.user)
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{
                'temp_id': 'hero', 'key': 'new-hero',
                'generated_image_preview': {'url': 'https://example.invalid/old.png'},
            }]}},
        )

        def download(url):
            stage.output_data['items'][0]['generated_image_preview']['url'] = 'https://example.invalid/new.png'
            stage.save(update_fields=['output_data'])
            return SimpleUploadedFile('old.png', TINY_PNG_BYTES, content_type='image/png')

        url = reverse('project-asset-extraction-confirm-image', args=[self.project.pk])
        stage_url = reverse('stage-detail', args=[stage.pk])
        revision = self.client.get(stage_url).data['output_revision']
        with patch('apps.projects.views.ProjectViewSet._build_image_asset_file', side_effect=download) as fetch:
            stale = self.client.post(url, {'temp_id': 'hero', 'base_revision': 'stale'}, format='json')
            self.assertEqual(stale.status_code, 409, stale.data)
            self.assertEqual(stale.data['current_revision'], revision)
            fetch.assert_not_called()
            response = self.client.post(url, {'temp_id': 'hero', 'base_revision': revision}, format='json')
            fetch.assert_called_once_with('https://example.invalid/old.png')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['current_revision'], self.client.get(stage_url).data['output_revision'])
        self.assertFalse(GlobalVariable.objects.filter(created_by=self.user, key='new-hero').exists())
        stage.refresh_from_db()
        self.assertEqual(stage.output_data['items'][0]['generated_image_preview']['url'], 'https://example.invalid/new.png')

    def test_asset_confirmation_rechecks_owner_after_download(self):
        self._check_asset_confirmation_after_access_change(transfer=True)

    def test_asset_confirmation_rechecks_account_after_download(self):
        self._check_asset_confirmation_after_access_change(transfer=False)

    def _check_asset_confirmation_after_access_change(self, *, transfer):
        self.client.force_authenticate(self.user)
        output = {'items': [{
            'temp_id': 'hero', 'key': 'transfer-hero',
            'generated_image_preview': {'url': 'https://example.invalid/preview.png'},
        }]}
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction', defaults={'output_data': output},
        )
        new_owner = User.objects.create_user(username='confirmation-new-owner')
        binding_ids = set(self.project.asset_bindings.values_list('pk', flat=True))

        def download(url):
            if transfer:
                Project.objects.filter(pk=self.project.pk).update(user=new_owner)
            else:
                User.objects.filter(pk=self.user.pk).update(is_active=False)
            return SimpleUploadedFile('preview.png', TINY_PNG_BYTES, content_type='image/png')

        with patch('apps.projects.views.ProjectViewSet._build_image_asset_file', side_effect=download):
            response = self.client.post(
                reverse('project-asset-extraction-confirm-image', args=[self.project.pk]),
                {'temp_id': 'hero', 'request_id': str(uuid4())}, format='json',
            )
        self.assertEqual(response.status_code, 404, response.data)
        self.assertFalse(GlobalVariable.objects.filter(created_by=self.user, key='transfer-hero').exists())
        self.assertEqual(set(self.project.asset_bindings.values_list('pk', flat=True)), binding_ids)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, output)

    def test_asset_preview_rechecks_owner_before_initial_writeback(self):
        self._check_asset_preview_writeback_after_access_change(transfer=True)

    def test_asset_preview_rechecks_account_before_initial_writeback(self):
        self._check_asset_preview_writeback_after_access_change(transfer=False)

    def _check_asset_preview_writeback_after_access_change(self, *, transfer):
        self.client.force_authenticate(self.user)
        output = {'items': [{'temp_id': 'hero'}]}
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction', defaults={'output_data': output},
        )
        new_owner = User.objects.create_user(username='initial-preview-new-owner')

        def generate(**kwargs):
            if transfer:
                Project.objects.filter(pk=self.project.pk).update(user=new_owner)
            else:
                User.objects.filter(pk=self.user.pk).update(is_active=False)
            return SimpleNamespace(success=True, data=[{'url': 'https://example.invalid/preview.png'}])

        with (
            patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=self.provider),
            patch('apps.projects.views.create_ai_client_for_user') as create_client,
        ):
            create_client.return_value.generate.side_effect = generate
            response = self.client.post(
                reverse('project-asset-extraction-generate-image', args=[self.project.pk]),
                {'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4())}, format='json',
            )
        self.assertEqual(response.status_code, 404, response.data)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, output)

    def test_asset_preview_preserves_edits_made_during_generation(self):
        self.client.force_authenticate(self.user)
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': {'items': [{'temp_id': 'hero'}, {'temp_id': 'other'}]}},
        )
        url = reverse('project-asset-extraction-generate-image', args=[self.project.pk])
        stage_url = reverse('stage-detail', args=[stage.pk])
        with patch('apps.projects.views.create_ai_client_for_user') as create_client:
            stale = self.client.post(url, {
                'temp_id': 'hero', 'prompt': 'Fixture', 'base_revision': 'stale',
            }, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(stale.data['current_revision'], self.client.get(stage_url).data['output_revision'])
        create_client.assert_not_called()

        for edited_id, expected_status in [('hero', 409), ('other', 200)]:
            with self.subTest(edited_id=edited_id):
                def generate(**kwargs):
                    stage.refresh_from_db()
                    for item in stage.output_data['items']:
                        if item['temp_id'] == edited_id:
                            item['label'] = edited_id + ' edited'
                    stage.save(update_fields=['output_data'])
                    return SimpleNamespace(success=True, data=[{'url': 'https://example.invalid/preview.png'}])

                with (
                    patch('apps.projects.views.ProjectViewSet._get_project_image_provider', return_value=self.provider),
                    patch('apps.projects.views.create_ai_client_for_user') as create_client,
                ):
                    create_client.return_value.generate.side_effect = generate
                    payload = {'temp_id': 'hero', 'prompt': 'Fixture', 'request_id': str(uuid4())}
                    response = self.client.post(url, payload, format='json')
                    replay = self.client.post(url, payload, format='json')
                    self.assertEqual(replay.status_code, response.status_code)
                    self.assertEqual(replay.json(), response.json())
                    receipt = self.client.get(
                        reverse('project-asset-request-receipt', args=[self.project.pk]),
                        {'request_id': payload['request_id']},
                    )
                    self.assertEqual(receipt.status_code, 200, receipt.data)
                    self.assertEqual(receipt.data['http_status'], expected_status)
                    self.assertEqual(receipt.json()['result'], response.json())
                    create_client.return_value.generate.assert_called_once()
                self.assertEqual(response.status_code, expected_status, response.data)
                stage.refresh_from_db()
                hero, other = stage.output_data['items']
                self.assertEqual(hero['label'], 'hero edited')
                self.assertEqual('generated_image_preview' in hero, expected_status == 200)
                if expected_status == 200:
                    self.assertEqual(other['label'], 'other edited')

    def setUp(self):
        self.user = User.objects.create_user(username='image-asset-user', password='secret123')
        self.series = Series.objects.create(name='资产测试系列', description='测试', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='资产文生图项目',
            original_topic='测试图片资产替换',
        )
        self.provider = ModelProvider.objects.create(
            name='火山文生图',
            provider_type='text2image',
            api_url='https://ark.cn-beijing.volces.com/api/v3/images/generations',
            api_key='test-key',
            model_name='doubao-seedream-5-0-250428',
            executor_class='core.ai_client.text2image_client.Text2ImageClient',
            extra_config={'width': 1024, 'height': 1024},
        )
        self.template_set = PromptTemplateSet.objects.create(
            name='测试提示词集',
            description='测试',
            created_by=self.user,
        )
        self.project.prompt_template_set = self.template_set
        self.project.save(update_fields=['prompt_template_set', 'updated_at'])

        PromptTemplate.objects.create(
            template_set=self.template_set,
            stage_type='image_generation',
            model_provider=self.provider,
            template_content='{{ visual_prompt }}',
            variables={'visual_prompt': 'string'},
            client_params={'ratio': '16:9', 'steps': 32, 'negative_prompt': '低质量'},
            is_active=True,
        )

        self.hero_asset = GlobalVariable.objects.create(
            key='hero_asset',
            value='女孩参考图',
            variable_type='image',
            scope='user',
            created_by=self.user,
            image_file=SimpleUploadedFile('hero.png', TINY_PNG_BYTES, content_type='image/png'),
        )
        self.cow_asset = GlobalVariable.objects.create(
            key='cow_asset',
            value='奶牛玩偶参考图',
            variable_type='image',
            scope='user',
            created_by=self.user,
            image_file=SimpleUploadedFile('cow.png', TINY_PNG_BYTES, content_type='image/png'),
        )
        ProjectAssetBinding.objects.create(project=self.project, asset=self.hero_asset)
        ProjectAssetBinding.objects.create(project=self.project, asset=self.cow_asset)

    @patch('apps.content.processors.text2image_stage.create_ai_client_for_user')
    def test_generate_single_image_replaces_image_assets_with_labels_and_base64(self, mock_create_ai_client):
        client = mock_create_ai_client.return_value
        client.generate.return_value = SimpleNamespace(
            data=[{'url': 'https://example.com/generated.png', 'width': 1024, 'height': 1024}],
            error=None,
        )

        processor = Text2ImageStageProcessor()
        storyboard = {
            'scene_number': 1,
            'narration': '女孩和奶牛玩偶在游乐园',
            'visual_prompt': '请参考{{ hero_asset }}和{{ cow_asset }}，并再次强调{{ hero_asset }}',
            'shot_type': '中景',
        }

        result = processor._generate_single_image(self.project, storyboard, self.provider)

        self.assertEqual(len(result), 1)
        generate_kwargs = client.generate.call_args.kwargs
        self.assertEqual(generate_kwargs['prompt'], '请参考图1和图2，并再次强调图1')
        self.assertEqual(len(generate_kwargs['image']), 2)
        self.assertTrue(generate_kwargs['image'][0].startswith('data:image/png;base64,'))
        self.assertTrue(generate_kwargs['image'][1].startswith('data:image/png;base64,'))
        self.assertEqual(generate_kwargs['ratio'], '16:9')
        self.assertEqual(generate_kwargs['steps'], 32)
        self.assertEqual(generate_kwargs['negative_prompt'], '低质量')
