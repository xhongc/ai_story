import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.agent.models import WorkspaceFileEvent, WorkspaceGeneration, WorkspaceSession
from apps.agent.services import workspace
from apps.agent.services.generation import execute_generation, session_token
from apps.agent.services.context_builder import AgentContextBuilder
from apps.agent.services.gateway import AgentGateway
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool, list_tools
from apps.models.models import ModelProvider


class WorkspaceMediaTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        settings = override_settings(AGENT_WORKSPACE_ROOT=root / 'workspaces', STORAGE_ROOT=root / 'storage')
        settings.enable()
        self.addCleanup(settings.disable)
        self.user = get_user_model().objects.create_user(username='media-user')
        self.image_model = ModelProvider.objects.create(name='Image', provider_type='text2image', model_name='image-model')
        self.video_model = ModelProvider.objects.create(name='Video', provider_type='image2video', model_name='video-model')
        self.session = WorkspaceSession.objects.create(user=self.user, payload={
            'running': True, 'run_id': 'run-1', 'models': {'text2image': str(self.image_model.id), 'image2video': str(self.video_model.id)},
        })
        self.token = session_token(self.session)
        self.arguments = {'session_token': self.token, 'request_id': 'shot-1-image', 'prompt': '雨夜街头，漫画风格'}
        dispatch = patch('apps.agent.services.generation.app.send_task')
        self.send_task = dispatch.start()
        self.addCleanup(dispatch.stop)

    def submit_image(self, **kwargs):
        return call_tool('workspace.generate_image', {**self.arguments, **kwargs})

    def status(self, job_id, token=None):
        return call_tool('workspace.generation_status', {'session_token': token or self.token, 'job_id': job_id})

    def reference(self):
        workspace.write_file(self.session, 'reference.png', [b'\x89PNG\r\n\x1a\nreference'], '')
        return ['reference.png']

    def generated_file(self, kind):
        path = Path(self.tmp.name) / 'storage' / kind / ('result.png' if kind == 'image' else 'result.mp4')
        path.parent.mkdir(parents=True)
        path.write_bytes(b'generated-media')
        return f'/api/v1/content/storage/{kind}/{path.name}'

    def metaso_video_provider(self, model='MiniMax-H3'):
        self.video_model.executor_class = 'core.ai_client.metaso_h3_client.MetasoH3Client'
        self.video_model.model_name = model
        self.video_model.save()

    def test_selected_video_limits_are_in_agent_prompt(self):
        self.metaso_video_provider()
        context = AgentContextBuilder().build(user=self.user, scope_key=self.session.scope_key)
        capabilities = context['video_model_capabilities']
        self.assertEqual(capabilities['provider_id'], str(self.video_model.id))
        self.assertIs(capabilities['generate_audio'], True)
        self.assertEqual(capabilities['resolutions'], ['480p', '768P', '1080p', '2K'])
        self.assertEqual(capabilities['duration_max_by_resolution'], {'2K': 15})
        prompt = AgentGateway()._build_system_prompt(context, {})
        self.assertIn('video_model_capabilities', prompt)
        self.assertIn('不要默认所有模型都支持 720p', prompt)

    def test_metaso_video_validates_before_queue_and_uses_model_default(self):
        self.metaso_video_provider()
        arguments = {**self.arguments, 'reference_paths': self.reference()}
        for params in ({'resolution': '720p'}, {'resolution': '2K', 'duration_seconds': 16}, {'duration_seconds': 3}):
            with self.subTest(params=params), self.assertRaises(MCPToolError):
                call_tool('workspace.generate_video', {**arguments, **params})
        self.send_task.assert_not_called()
        self.assertEqual(WorkspaceGeneration.objects.count(), 0)
        job = call_tool('workspace.generate_video', arguments)
        payload = WorkspaceGeneration.objects.get(pk=job['job_id']).payload
        self.assertEqual(payload['resolution'], '768P')
        self.assertIs(payload['generate_audio'], True)
        job = call_tool('workspace.generate_video', {**arguments, 'request_id': 'two-k', 'resolution': '2K', 'duration_seconds': 15})
        self.assertEqual(WorkspaceGeneration.objects.get(pk=job['job_id']).payload['resolution'], '2K')

    def test_happywan_accepts_45_seconds_and_has_distinct_limits(self):
        self.metaso_video_provider('happywan')
        context = AgentContextBuilder().build(user=self.user, scope_key=self.session.scope_key)
        self.assertEqual(context['video_model_capabilities']['duration_max'], 45)
        job = call_tool('workspace.generate_video', {**self.arguments, 'reference_paths': self.reference(), 'duration_seconds': 45})
        self.assertEqual(WorkspaceGeneration.objects.get(pk=job['job_id']).payload['resolution'], '720p')

    def test_seedance_capabilities_and_queue_validation(self):
        reference_paths = self.reference()
        for model, resolution, duration in (('seedance-2.0', '4k', 15), ('seedance-2.5', '1080p', 30)):
            with self.subTest(model=model):
                self.metaso_video_provider(model)
                context = AgentContextBuilder().build(user=self.user, scope_key=self.session.scope_key)
                self.assertEqual(context['video_model_capabilities']['duration_max'], duration)
                arguments = {**self.arguments, 'reference_paths': reference_paths,
                             'request_id': model, 'resolution': resolution, 'duration_seconds': duration}
                job = call_tool('workspace.generate_video', arguments)
                self.assertEqual(WorkspaceGeneration.objects.get(pk=job['job_id']).payload['resolution'], resolution)
                self.send_task.reset_mock()
                with self.assertRaises(MCPToolError):
                    call_tool('workspace.generate_video', {**arguments, 'request_id': model + '-invalid',
                                                          'duration_seconds': duration + 1})
                self.send_task.assert_not_called()

    def test_tool_schema_accepts_canonical_h3_resolutions(self):
        tool = next(item for item in list_tools() if item['name'] == 'workspace.generate_video')
        props = tool['inputSchema']['properties']
        self.assertIn('768P', props['resolution']['enum'])
        self.assertIn('2K', props['resolution']['enum'])
        self.assertNotIn('default', props['resolution'])
        self.assertEqual(props['duration_seconds']['maximum'], 45)

    def test_tools_registered(self):
        names = {tool['name'] for tool in list_tools()}
        self.assertTrue({'workspace.generate_image', 'workspace.generate_video', 'workspace.generation_status'} <= names)

    def test_comic_prompt_includes_scoped_authorization_and_production_skill(self):
        context = AgentContextBuilder().build(user=self.user, scope_key=self.session.scope_key)
        prompt = AgentGateway()._build_system_prompt(context, {})
        self.assertIn(context['media_session_token'], prompt)
        self.assertIn('workspace.generate_image', prompt)
        self.assertIn('workspace.generate_video', prompt)
        job = call_tool('workspace.generate_image', {**self.arguments, 'session_token': context['media_session_token']})
        self.assertEqual(job['status'], 'queued')

    def test_submit_is_idempotent_and_pins_selected_provider(self):
        first = self.submit_image()
        self.assertEqual(first['status'], 'queued')
        self.assertEqual(first['job_id'], self.submit_image()['job_id'])
        self.send_task.assert_called_once()
        self.assertEqual(WorkspaceGeneration.objects.get(pk=first['job_id']).payload['model'], str(self.image_model.id))
        with self.assertRaises(MCPToolError):
            self.submit_image(prompt='different')

    def test_image_uses_reference_and_saves_private_artifact(self):
        job = self.submit_image(reference_paths=self.reference(), output_name='林夏雨夜公交首帧')
        workspace.write_file(self.session, '林夏雨夜公交首帧.png', [b'existing'], '')
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation',
                   return_value={'normalized_output': {'image_url': self.generated_file('image')}}) as execute:
            execute_generation(job['job_id'])
            execute_generation(job['job_id'])
        execute.assert_called_once()
        args, kwargs = execute.call_args
        self.assertEqual(kwargs['user_id'], self.user.id)
        self.assertTrue(args[0]['images'][0].startswith('data:image/png;base64,'))
        self.assertEqual(args[0]['model'], str(self.image_model.id))
        result = self.status(job['job_id'])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['result']['path'], '林夏雨夜公交首帧-v2.png')
        handle, _ = workspace.open_file(self.session, '林夏雨夜公交首帧.png')
        with handle:
            self.assertEqual(handle.read(), b'existing')
        self.assertNotIn('output_name', args[0])
        handle, _ = workspace.open_file(self.session, result['result']['path'])
        with handle:
            self.assertEqual(handle.read(), b'generated-media')
        self.assertNotIn('url', result['result'])
        event = WorkspaceFileEvent.objects.get(commit__session=self.session, commit__request_id=job['job_id'])
        self.assertEqual(event.commit.receipt['path'], result['result']['path'])
        self.assertEqual(event.commit.receipt['version'], result['result']['version'])

    def test_image_is_saved_in_shared_project_workspace(self):
        from apps.projects.models import Project
        project = Project.objects.create(user=self.user, name='media-project', original_topic='')
        self.session.project = project
        self.session.save(update_fields=['project'])
        sibling = WorkspaceSession.objects.create(user=self.user, project=project)
        job = self.submit_image()
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation',
                   return_value={'normalized_output': {'image_url': self.generated_file('image')}}):
            execute_generation(job['job_id'])
        result = self.status(job['job_id'])
        self.assertEqual(result['status'], 'succeeded')
        name = result['result']['path']
        expected = Path(self.tmp.name) / 'workspaces' / str(self.user.id) / str(project.id) / name
        self.assertEqual(expected.read_bytes(), b'generated-media')
        self.assertFalse((expected.parent.parent / str(self.session.id) / name).exists())
        self.assertIn(name, [entry['path'] for entry in workspace.list_entries(sibling)])

    def test_video_uses_selected_model_duration_and_first_frame(self):
        job = call_tool('workspace.generate_video', {**self.arguments, 'request_id': 'shot-1-video',
                       'reference_paths': self.reference(), 'duration_seconds': 6})
        with patch('apps.workflows.node_executors.execute_video_generation.execute_video_generation',
                   return_value={'normalized_output': {'video_url': self.generated_file('video')}}) as execute:
            execute_generation(job['job_id'])
        payload = execute.call_args.args[0]
        self.assertEqual(payload['model'], str(self.video_model.id))
        self.assertEqual(payload['duration_seconds'], 6)
        self.assertEqual(len(payload['image_urls']), 1)
        self.assertFalse(payload['generate_audio'])
        self.assertEqual(self.status(job['job_id'])['status'], 'succeeded')

    def test_invalid_authorization_and_cross_session_access(self):
        with self.assertRaises(MCPToolError):
            self.submit_image(session_token=self.token + 'tampered')
        job = self.submit_image()
        other = WorkspaceSession.objects.create(user=self.user, payload={})
        with self.assertRaises(MCPToolError):
            self.status(job['job_id'], session_token(other))
        with self.assertRaises(MCPToolError):
            self.status('not-a-uuid')

    def test_old_media_grant_can_only_query_its_own_run(self):
        first = self.submit_image()
        self.session.payload['run_id'] = 'run-2'
        self.session.save(update_fields=['payload'])
        current_token = session_token(self.session)
        second = self.submit_image(request_id='second', session_token=current_token)
        self.assertEqual(self.status(first['job_id'])['job_id'], first['job_id'])
        with self.assertRaises(MCPToolError):
            self.status(second['job_id'])
        self.assertEqual(self.status(first['job_id'], current_token)['job_id'], first['job_id'])
        self.assertEqual(self.status(second['job_id'], current_token)['job_id'], second['job_id'])

    def test_bad_inputs_do_not_enqueue(self):
        for kwargs in ({'prompt': ''}, {'reference_paths': ['../private.png']}, {'reference_paths': ['https://example.com/x.png']},
                       {'duration_seconds': True}, {'aspect_ratio': 'bad'}, {'resolution': '100k'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(Exception):
                self.submit_image(**kwargs)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.generate_video', self.arguments)
        self.send_task.assert_not_called()

    def test_symlink_reference_cannot_read_other_files(self):
        (workspace.workspace_root(self.session) / 'secret.png').symlink_to(Path(self.tmp.name) / 'secret.png')
        with self.assertRaises(Exception):
            self.submit_image(reference_paths=['secret.png'])
        self.send_task.assert_not_called()

    def test_inactive_selected_model_is_not_replaced(self):
        self.image_model.is_active = False
        self.image_model.save()
        ModelProvider.objects.create(name='Fallback', provider_type='text2image', model_name='fallback')
        with self.assertRaises(MCPToolError):
            self.submit_image()
        self.send_task.assert_not_called()

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1","text2image":"1","image2video":"1"}')
    def test_owner_can_cancel_queued_media_and_release_budget(self):
        from rest_framework.test import APIClient

        job = self.submit_image()
        root = f'/api/v1/agent/workspaces/{self.session.pk}/queued-media/'
        endpoint = root + f"{job['job_id']}/cancel/"
        history = f'/api/v1/agent/workspaces/{self.session.pk}/media-jobs/'
        detail = history + f"{job['job_id']}/"
        client = APIClient()
        client.force_authenticate(get_user_model().objects.create_user(username='other-media-owner'))
        self.assertEqual(client.post(endpoint).status_code, 404)
        self.assertEqual(client.get(detail).status_code, 404)
        self.assertEqual(client.get(history).status_code, 404)
        client.force_authenticate(self.user)
        self.assertEqual([item['job_id'] for item in client.get(root).data['jobs']], [job['job_id']])
        cancelled = client.post(endpoint)
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertEqual(cancelled.data['budget']['state'], 'released')
        self.assertEqual(client.post(endpoint).data, cancelled.data)
        self.assertEqual(client.get(root).data['jobs'], [])
        self.assertEqual(client.get(detail).data, cancelled.data)
        self.assertEqual(client.get(history).data['jobs'], [
            {'job_id': job['job_id'], 'kind': 'text2image', 'status': 'cancelled'},
        ])
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation') as execute:
            execute_generation(job['job_id'])
            execute.assert_not_called()
        next_job = self.submit_image(request_id='after-cancel')
        self.assertEqual(next_job['status'], 'queued')
        WorkspaceGeneration.objects.filter(pk=next_job['job_id']).update(status='running')
        self.assertEqual(client.post(root + f"{next_job['job_id']}/cancel/").status_code, 409)

    def test_owner_can_read_and_refresh_only_the_jobs_supplier_calls(self):
        from apps.models.models import ModelUsageLog
        from rest_framework.test import APIClient

        job = self.submit_image()
        endpoint = f"/api/v1/agent/workspaces/{self.session.pk}/media-jobs/{job['job_id']}/"
        log = ModelUsageLog.objects.create(
            user=self.user, model_provider=self.video_model, source='mcp',
            request_data={'context': {'job_id': job['job_id'], 'session_id': str(self.session.pk)}},
            response_data={'metadata': {'task_id': 'fixture', 'provider_status': 'accepted'}},
        )
        client = APIClient()
        client.force_authenticate(self.user)
        with patch('apps.agent.workspace_views.refresh_provider_task') as refresh:
            response = client.get(endpoint)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['provider_tasks'][0]['status'], 'accepted')
            refresh.assert_not_called()
            self.assertEqual(client.post(endpoint, {'call_id': job['job_id']}).status_code, 404)
            refresh.assert_not_called()
            self.assertEqual(client.post(endpoint, {'call_id': str(log.pk)}).status_code, 200)
            refresh.assert_called_once_with(log)

    def test_supplier_refresh_timeout_preserves_confirmed_status_and_cost(self):
        from requests.exceptions import Timeout
        from rest_framework.test import APIClient

        from apps.models.models import ModelUsageLog
        from core.ai_client.volcengine_image2video_client import VolcengineImage2VideoClient

        provider = self.video_model
        provider.executor_class = 'core.ai_client.volcengine_image2video_client.VolcengineImage2VideoClient'
        provider.api_url = 'http://127.0.0.1:18011'
        provider.api_key = 'fixture'
        provider.save()
        budget = {'state': 'settled', 'unit': 'USD', 'amount': '0.40'}
        job = WorkspaceGeneration.objects.create(
            session=self.session, kind='image2video', request_id='refresh-timeout',
            status='failed', error='本地轮询超时', payload={'budget': budget}, result={'budget': budget},
        )
        log = ModelUsageLog.objects.create(
            user=self.user, model_provider=provider, source='mcp', provider_type='image2video',
            request_data={'context': {'job_id': str(job.pk), 'session_id': str(self.session.pk)}},
            response_data={'metadata': {
                'task_id': 'fixture', 'provider_status': 'succeeded', 'provider_status_confirmed': True,
                'request_url': f'{provider.api_url}/contents/generations/tasks',
            }},
            cost='0.40', cost_unit='USD', cost_source='reported',
        )
        endpoint = f'/api/v1/agent/workspaces/{self.session.pk}/media-jobs/{job.pk}/'
        client = APIClient()
        client.force_authenticate(self.user)
        before = client.get(endpoint)
        self.assertEqual(before.status_code, 200)
        self.assertTrue(before.data['provider_tasks'][0]['can_refresh'])
        with patch.object(VolcengineImage2VideoClient, '_get_volc_task', side_effect=Timeout) as query:
            response = client.post(endpoint, {'call_id': str(log.pk)}, format='json')
        self.assertEqual(response.status_code, 502, response.data)
        query.assert_called_once_with('fixture', timeout=10)
        self.assertEqual(client.get(endpoint).data, before.data)
        log.refresh_from_db()
        self.assertEqual(str(log.cost), '0.40000000')

    def test_media_history_cursor_is_scoped_and_stable_when_jobs_arrive(self):
        from rest_framework.test import APIClient

        WorkspaceGeneration.objects.bulk_create([
            WorkspaceGeneration(session=self.session, request_id=f'history-{index}', kind='image2video')
            for index in range(21)
        ])
        jobs = WorkspaceGeneration.objects.filter(session=self.session)
        jobs.update(created_at=timezone.now())
        expected = [str(pk) for pk in jobs.order_by('-pk').values_list('pk', flat=True)]
        client = APIClient()
        client.force_authenticate(self.user)
        endpoint = f'/api/v1/agent/workspaces/{self.session.pk}/media-jobs/'
        first = client.get(endpoint)
        self.assertEqual(first.status_code, 200)
        self.assertEqual([job['job_id'] for job in first.data['jobs']], expected[:20])
        WorkspaceGeneration.objects.create(session=self.session, kind='image2video', request_id='new')
        second = client.get(endpoint, {'before': first.data['next_before']})
        self.assertEqual(second.status_code, 200)
        self.assertEqual([job['job_id'] for job in second.data['jobs']], expected[20:])
        self.assertIsNone(second.data['next_before'])
        other = WorkspaceSession.objects.create(user=self.user)
        other_endpoint = f'/api/v1/agent/workspaces/{other.pk}/media-jobs/'
        self.assertEqual(client.get(other_endpoint, {'before': first.data['next_before']}).status_code, 404)

    def test_queued_media_cursor_survives_removal_from_queue(self):
        from rest_framework.test import APIClient

        WorkspaceGeneration.objects.bulk_create([
            WorkspaceGeneration(session=self.session, request_id=f'queued-{index}', kind='image2video')
            for index in range(51)
        ])
        client = APIClient()
        client.force_authenticate(self.user)
        root = f'/api/v1/agent/workspaces/{self.session.pk}/queued-media/'
        first = client.get(root).data
        self.assertEqual(len(first['jobs']), 50)
        cursor = first['next_after']
        self.assertEqual(cursor, first['jobs'][-1]['job_id'])
        self.assertEqual(client.post(f'{root}{cursor}/cancel/').status_code, 200)
        second = client.get(root, {'after': cursor}).data
        self.assertEqual(len(second['jobs']), 1)
        self.assertNotIn(second['jobs'][0]['job_id'], {job['job_id'] for job in first['jobs']})
        self.assertIsNone(second['next_after'])

    def test_stopped_run_cannot_submit_and_queued_work_is_cancelled(self):
        job = self.submit_image()
        self.session.payload['running'] = False
        self.session.save()
        with self.assertRaises(MCPToolError):
            self.submit_image(request_id='new')
        execute_generation(job['job_id'])
        self.assertEqual(self.status(job['job_id'])['status'], 'cancelled')

    def test_stopping_run_rejects_submission_and_cancels_queued_work(self):
        job = self.submit_image()
        self.session.payload['run'] = {'status': 'stopping'}
        self.session.save(update_fields=['payload'])
        with self.assertRaises(MCPToolError):
            self.submit_image(request_id='new')
        self.send_task.assert_called_once()
        execute_generation(job['job_id'])
        self.assertEqual(self.status(job['job_id'])['status'], 'cancelled')

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1.00","text2image":"0.60","image2video":"1.00"}')
    def test_worker_skips_expired_queue_delivery_without_reconciliation(self):
        from apps.agent.services.generation import GENERATION_TIMEOUT

        submitted = self.submit_image()
        job = WorkspaceGeneration.objects.get(pk=submitted['job_id'])
        WorkspaceGeneration.objects.filter(pk=job.pk).update(
            updated_at=timezone.now() - GENERATION_TIMEOUT - timedelta(seconds=1),
        )
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation') as supplier:
            execute_generation(job.pk)
            execute_generation(job.pk)
        supplier.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertEqual(job.result['budget']['state'], 'released')
        self.assertIn('未调用供应商', job.error)

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1.00","text2image":"0.60","image2video":"1.00"}')
    def test_late_worker_result_preserves_settled_budget(self):
        from apps.agent.services.generation import GENERATION_TIMEOUT, refresh_generation
        from apps.models.audit import ModelCall

        job = self.submit_image()
        output_url = self.generated_file('image')

        def execute(payload, user_id):
            call = ModelCall(self.image_model, payload, user_id=user_id)
            call.finish({'usage': {'cost': '0.40', 'currency': 'USD'}})
            WorkspaceGeneration.objects.filter(pk=job['job_id']).update(
                updated_at=timezone.now() - GENERATION_TIMEOUT - timedelta(seconds=1),
            )
            current = WorkspaceGeneration.objects.get(pk=job['job_id'])
            refresh_generation(current)
            self.assertEqual(current.result['budget']['state'], 'settled')
            return {'normalized_output': {'image_url': output_url}}

        from apps.agent.services.generation import settle_media_budget

        with (
            patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation', side_effect=execute),
            patch('apps.agent.services.generation.settle_media_budget', wraps=settle_media_budget) as settle,
        ):
            execute_generation(job['job_id'])
        self.assertEqual(settle.call_count, 1)
        current = WorkspaceGeneration.objects.get(pk=job['job_id'])
        self.assertEqual(current.status, 'succeeded')
        self.assertEqual(current.result['budget']['amount'], '0.40000000')
        self.assertEqual(current.result['budget']['state'], 'settled')

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1.00","text2image":"0.60","image2video":"1.00"}')
    def test_media_budget_reserves_once_and_releases_preflight_cancellation(self):
        job = self.submit_image()
        self.assertEqual(job['budget'], {'unit': 'USD', 'amount': '0.60', 'state': 'reserved'})
        self.assertEqual(self.submit_image()['job_id'], job['job_id'])
        pending = self.submit_image(request_id='over-budget')
        self.assertEqual(pending['status'], 'pending_approval')
        self.assertEqual(self.submit_image(request_id='over-budget'), pending)
        execute_generation(pending['job_id'])
        self.assertEqual(self.status(pending['job_id'])['status'], 'pending_approval')
        self.send_task.assert_called_once()
        self.session.payload['run'] = {'status': 'stopping'}
        self.session.save(update_fields=['payload'])
        execute_generation(job['job_id'])
        self.assertEqual(self.status(job['job_id'])['budget']['state'], 'released')

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"4","text2image":"1","image2video":"2"}')
    def test_media_budget_settles_only_reported_costs_in_the_budget_unit(self):
        from apps.models.audit import ModelCall

        cases = [
            ({'cost': '0.40', 'currency': 'USD'}, 'settled', '0.40000000'),
            ({}, 'unknown', '1'),
            ({'cost': '0.40', 'currency': 'EUR'}, 'unknown', '1'),
        ]
        output_url = self.generated_file('image')
        for index, (usage, expected_state, expected_amount) in enumerate(cases):
            with self.subTest(usage=usage):
                job = self.submit_image(request_id=f'settlement-{index}')

                def execute(payload, user_id):
                    call = ModelCall(self.image_model, payload, user_id=user_id)
                    context = call.row.request_data['context']
                    self.assertEqual(context['job_id'], job['job_id'])
                    self.assertEqual(context['request_id'], f'settlement-{index}')
                    self.assertTrue(context['agent_run_id'])
                    call.finish({'usage': usage})
                    return {'normalized_output': {'image_url': output_url}}

                with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation',
                           side_effect=execute):
                    execute_generation(job['job_id'])
                result = self.status(job['job_id'])
                self.assertEqual(result['status'], 'succeeded')
                self.assertEqual(result['budget']['state'], expected_state)
                self.assertEqual(result['budget']['amount'], expected_amount)
                if not usage:
                    from apps.agent.tasks import reconcile_workspace_media
                    from apps.models.models import ModelUsageLog

                    ModelUsageLog.objects.filter(request_data__context__job_id=job['job_id']).update(
                        status='running', cost='0.25', cost_unit='USD', cost_source='reported',
                    )
                    reconcile_workspace_media()
                    self.assertEqual(self.status(job['job_id'])['budget']['state'], 'unknown')
                    ModelUsageLog.objects.filter(request_data__context__job_id=job['job_id']).update(
                        response_data={'metadata': {'provider_status_confirmed': True}},
                    )
                    reconcile_workspace_media()
                    stored = WorkspaceGeneration.objects.get(pk=job['job_id'])
                    self.assertEqual(stored.result['budget']['state'], 'settled')
                    reconciled = self.status(job['job_id'])
                    self.assertEqual(reconciled['budget']['state'], 'settled')
                    self.assertEqual(reconciled['budget']['amount'], '0.25000000')
                    self.assertEqual(reconciled['result']['path'], result['result']['path'])
                    self.assertEqual(self.status(job['job_id']), reconciled)

    def test_reconcile_expired_queue_pages_with_shared_timestamp(self):
        from apps.agent.services.generation import GENERATION_TIMEOUT, reconcile_media_generations

        budget = {'state': 'reserved', 'unit': 'USD', 'amount': '1'}
        jobs = WorkspaceGeneration.objects.bulk_create([
            WorkspaceGeneration(
                session=self.session, request_id=f'expired-page-{index}',
                kind='text2image', payload={'budget': budget},
            )
            for index in range(205)
        ])
        queued = WorkspaceGeneration.objects.filter(pk__in=[job.pk for job in jobs])
        queued.update(updated_at=timezone.now() - GENERATION_TIMEOUT - timedelta(seconds=1))
        fresh = WorkspaceGeneration.objects.create(
            session=self.session, request_id='fresh-queue', kind='text2image',
            payload={'budget': budget},
        )

        reconcile_media_generations()

        self.assertEqual(queued.filter(status='failed', result__budget__state='released').count(), 205)
        fresh.refresh_from_db()
        self.assertEqual(fresh.status, 'queued')
        receipts = list(queued.order_by('pk').values_list('status', 'updated_at', 'result'))
        reconcile_media_generations()
        self.assertEqual(list(queued.order_by('pk').values_list('status', 'updated_at', 'result')), receipts)

    def test_reconcile_expired_legacy_approval_without_budget(self):
        from uuid import UUID

        from apps.agent.services.generation import GENERATION_TIMEOUT, reconcile_media_generations

        expired = timezone.now() - GENERATION_TIMEOUT - timedelta(seconds=1)
        legacy = WorkspaceGeneration.objects.create(
            pk=UUID(int=1), session=self.session, request_id='legacy-approval',
            kind='text2image', status='pending_approval',
        )
        queued = WorkspaceGeneration.objects.create(
            pk=UUID(int=2), session=self.session, request_id='queued-after-legacy',
            kind='text2image', payload={'budget': {'state': 'reserved', 'unit': 'USD', 'amount': '1'}},
        )
        WorkspaceGeneration.objects.filter(pk__in=[legacy.pk, queued.pk]).update(updated_at=expired)

        reconcile_media_generations()

        legacy.refresh_from_db()
        queued.refresh_from_db()
        self.assertEqual(legacy.status, 'cancelled')
        self.assertNotIn('budget', legacy.result)
        self.assertEqual(queued.status, 'failed')
        self.assertEqual(queued.result['budget']['state'], 'released')

    def test_reconcile_batches_usage_queries_and_settles_reported_cost(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from apps.agent.services.generation import reconcile_media_generations
        from apps.models.models import ModelUsageLog

        budget = {'unit': 'USD', 'amount': '1', 'state': 'unknown'}
        jobs = WorkspaceGeneration.objects.bulk_create([
            WorkspaceGeneration(
                session=self.session, request_id=f'batch-{index}', kind='image2video',
                status='failed', payload={'budget': budget}, result={'budget': budget},
            )
            for index in range(101)
        ])
        reported = jobs[-1]
        ModelUsageLog.objects.create(
            user_id=self.session.user_id, source='mcp', status='failed',
            cost='0.25', cost_unit='USD', cost_source='reported',
            request_data={'context': {'job_id': str(reported.pk), 'session_id': str(self.session.pk)}},
        )
        other_user = get_user_model().objects.create_user(username='other-billing-owner')
        other_session = WorkspaceSession.objects.create(user=other_user)
        sibling_session = WorkspaceSession.objects.create(user=self.session.user)
        other_job = WorkspaceGeneration.objects.create(
            session=other_session, request_id='other-billing-job', kind='image2video',
            status='failed', payload={'budget': budget}, result={'budget': budget},
        )
        for user_id, session_id in [
            (self.session.user_id, sibling_session.pk),
            (other_user.pk, self.session.pk),
        ]:
            ModelUsageLog.objects.create(
                user_id=user_id, source='mcp', status='failed',
                cost='0.50', cost_unit='USD', cost_source='reported',
                request_data={'context': {'job_id': str(reported.pk), 'session_id': str(session_id)}},
            )
        with CaptureQueriesContext(connection) as queries:
            reconcile_media_generations()
        session_table = connection.ops.quote_name(WorkspaceSession._meta.db_table)
        payload_column = connection.ops.quote_name('payload')
        self.assertFalse(any(f'{session_table}.{payload_column}' in query['sql'] for query in queries))
        table = ModelUsageLog._meta.db_table
        self.assertEqual(sum(table in query['sql'] for query in queries), 2)
        self.assertEqual(WorkspaceGeneration.objects.filter(
            pk__in=[job.pk for job in jobs], result__budget__state='unknown',
        ).count(), 100)
        reported.refresh_from_db()
        self.assertEqual(reported.result['budget']['state'], 'settled')
        self.assertEqual(reported.result['budget']['amount'], '0.25000000')
        other_job.refresh_from_db()
        self.assertEqual(other_job.result['budget']['state'], 'unknown')

    def test_reconcile_does_not_reload_each_settled_job(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from apps.agent.services.generation import reconcile_media_generations
        from apps.models.models import ModelUsageLog

        budget = {'unit': 'USD', 'amount': '1', 'state': 'unknown'}
        jobs = WorkspaceGeneration.objects.bulk_create([
            WorkspaceGeneration(
                session=self.session, request_id=f'reported-{index}', kind='image2video',
                status='failed', payload={'budget': budget}, result={'budget': budget},
            )
            for index in range(101)
        ])
        ModelUsageLog.objects.bulk_create([
            ModelUsageLog(
                user_id=self.session.user_id, source='mcp', status='failed',
                cost='0.25', cost_unit='USD', cost_source='reported',
                request_data={'context': {'job_id': str(job.pk), 'session_id': str(self.session.pk)}},
            )
            for job in jobs
        ])
        with CaptureQueriesContext(connection) as queries:
            reconcile_media_generations()
        table = WorkspaceGeneration._meta.db_table
        self.assertEqual(sum(
            query['sql'].lstrip(' (').startswith('SELECT') and table in query['sql'] for query in queries
        ), 8)
        self.assertEqual(WorkspaceGeneration.objects.filter(
            pk__in=[job.pk for job in jobs], result__budget__state='settled',
            result__budget__amount='0.25000000',
        ).count(), 101)

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1","text2image":"1","image2video":"1"}')
    def test_queue_failure_is_durable(self):
        self.send_task.side_effect = RuntimeError('broker unavailable')
        job = self.submit_image()
        self.assertEqual(job['status'], 'failed')
        self.assertIn('Celery', self.status(job['job_id'])['error'])
        self.assertEqual(job['budget']['state'], 'released')
        self.send_task.side_effect = None
        self.assertEqual(self.submit_image(request_id='retry')['budget']['state'], 'reserved')

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1","text2image":"1","image2video":"1"}')
    def test_dispatch_error_preserves_claimed_job_and_budget(self):
        def claim_then_error(*args, task_id, **kwargs):
            WorkspaceGeneration.objects.filter(pk=task_id).update(status='running')
            raise RuntimeError('broker acknowledgement lost')

        self.send_task.side_effect = claim_then_error
        job = self.submit_image()
        self.assertEqual(job['status'], 'running')
        self.assertEqual(job['budget']['state'], 'reserved')
        pending = self.submit_image(request_id='over-budget')
        self.assertEqual(pending['status'], 'pending_approval')
        WorkspaceGeneration.objects.filter(pk=pending['job_id']).update(
            updated_at=timezone.now() - timedelta(minutes=22),
        )
        self.assertEqual(self.status(pending['job_id'])['budget']['state'], 'released')
        self.send_task.assert_called_once()

    @override_settings(AGENT_WORKSPACE_MEDIA_BUDGET='{"unit":"USD","limit":"1","text2image":"2","image2video":"2"}')
    def test_budget_approval_is_owner_scoped_and_dispatches_once(self):
        from rest_framework.test import APIClient
        from apps.projects.models import Project

        self.session.project = Project.objects.create(user=self.user, name='Budget')
        self.session.save(update_fields=['project'])
        job = self.submit_image()
        root = f'/api/v1/agent/workspaces/{self.session.pk}/media-approvals/'
        url = f"{root}{job['job_id']}/"
        client = APIClient()
        client.force_authenticate(get_user_model().objects.create_user(username='other-owner'))
        self.assertEqual(client.get(root).status_code, 404)
        self.assertEqual(client.post(url, {'decision': 'approve'}, format='json').status_code, 404)
        client.force_authenticate(self.user)
        self.assertEqual(client.get(root).data['jobs'][0]['job_id'], job['job_id'])
        with self.captureOnCommitCallbacks(execute=True):
            accepted = client.post(url, {'decision': 'approve'}, format='json')
            repeated = client.post(url, {'decision': 'approve'}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data, repeated.data)
        self.assertEqual(accepted.data['budget']['state'], 'reserved')
        self.assertEqual(client.post(url, {'decision': 'reject'}, format='json').status_code, 409)
        self.send_task.assert_called_once()

    def test_stalled_job_is_reported_without_resubmission(self):
        job = self.submit_image()
        WorkspaceGeneration.objects.filter(pk=job['job_id']).update(updated_at=timezone.now() - timedelta(minutes=22))
        self.assertEqual(self.status(job['job_id'])['status'], 'failed')
        self.send_task.assert_called_once()

    def test_failure_does_not_leak_provider_error(self):
        from apps.agent.tasks import generate_workspace_media

        job = self.submit_image()
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation', side_effect=RuntimeError('secret-key')):
            generate_workspace_media.run(job['job_id'])
        status = self.status(job['job_id'])
        self.assertEqual(status['status'], 'failed')
        self.assertNotIn('secret-key', status['error'])
        self.assertEqual(status['result'], {})

    def test_generation_errors_give_agent_safe_diagnoses(self):
        from core.ai_client.video_capabilities import VideoInputError

        references = self.reference()
        cases = [
            (VideoInputError('秘塔 H3 图生视频需要 1–9 张参考图片'), 'MODEL_INPUT_INVALID'),
            (RuntimeError('ECONNREFUSED https://secret-key@example.com'), 'MODEL_CONNECTION_FAILED'),
            (TimeoutError('secret-key'), 'MODEL_TIMEOUT'),
            (RuntimeError('HTTP 401 secret-key'), 'MODEL_AUTH_FAILED'),
            (RuntimeError('HTTP 403 secret-key'), 'MODEL_AUTH_FAILED'),
            (RuntimeError('HTTP 429 secret-key'), 'MODEL_RATE_LIMITED'),
            (RuntimeError('status_code=422 secret-key'), 'MODEL_REQUEST_REJECTED'),
            (RuntimeError('unsupported aspect_ratio secret-key'), 'MODEL_PARAMETER_UNSUPPORTED'),
            (RuntimeError('HTTP 503 secret-key'), 'MODEL_SERVICE_UNAVAILABLE'),
            (RuntimeError('secret-key'), 'GENERATION_FAILED'),
            (ValueError('secret-key'), 'GENERATION_FAILED'),
        ]
        for index, (error, code) in enumerate(cases):
            with self.subTest(code=code):
                job = call_tool('workspace.generate_video', {
                    **self.arguments, 'request_id': f'failed-video-{index}',
                    'reference_paths': references,
                })
                with patch('apps.workflows.node_executors.execute_video_generation.execute_video_generation', side_effect=error):
                    execute_generation(job['job_id'])
                result = self.status(job['job_id'])
                self.assertEqual(result['status'], 'failed')
                self.assertIn(f'[{code}]', result['error'])
                if isinstance(error, VideoInputError):
                    self.assertIn(str(error), result['error'])
                    self.assertIn('尚未向供应商提交', result['error'])
                self.assertNotIn('secret-key', result['error'])
                self.assertIn('不要自动重试', result['error'])
                self.assertEqual(result['result'], {})

    def test_external_output_not_claimed_as_saved(self):
        job = self.submit_image()
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation',
                   return_value={'normalized_output': {'image_url': 'http://127.0.0.1/private'}}):
            execute_generation(job['job_id'])
        self.assertEqual(self.status(job['job_id'])['status'], 'failed')
        self.assertEqual(workspace.list_entries(self.session), [])

    def test_reference_file_version_is_frozen_and_changed_file_never_calls_provider(self):
        paths = self.reference()
        job = self.submit_image(reference_paths=paths)
        saved = WorkspaceGeneration.objects.get(pk=job['job_id'])
        revision = saved.payload['input_snapshot']['reference_versions'][paths[0]]
        workspace.write_file(self.session, paths[0], [b'changed image'], revision)
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation') as provider:
            execute_generation(job['job_id'])
        provider.assert_not_called()
        saved.refresh_from_db()
        self.assertEqual(saved.status, 'failed')
        self.assertIn('参考图已变化', saved.error)
        self.assertEqual(saved.payload['input_snapshot']['reference_versions'][paths[0]], revision)

    def test_storyboard_input_version_is_frozen_and_foreign_or_stale_ref_never_dispatches(self):
        from apps.projects.models import Project
        from apps.content.models import Storyboard
        from apps.projects.storyboard_state import read_storyboards
        project = Project.objects.create(user=self.user, name='Episode')
        self.session.project = project; self.session.save()
        row = Storyboard.objects.create(project=project, sequence_number=1,
            narration_text='first line', scene_description='room', image_prompt='light')
        state = read_storyboards(self.user, project.pk)
        ref = {'id': str(row.pk), 'base_revision': state['revision']}
        result = self.submit_image(storyboard=ref)
        self.assertEqual(result['input_snapshot']['storyboard']['narration_text'], 'first line')
        row.narration_text = 'new line'; row.save()
        self.send_task.reset_mock()
        with self.assertRaises(MCPToolError):
            self.submit_image(request_id='stale-request', storyboard=ref)
        self.send_task.assert_not_called()
        saved = WorkspaceGeneration.objects.get(pk=result['job_id'])
        self.assertEqual(saved.payload['input_snapshot']['storyboard']['narration_text'], 'first line')

    def test_stalled_running_job_is_unknown_not_a_known_failure(self):
        job = self.submit_image()
        WorkspaceGeneration.objects.filter(pk=job['job_id']).update(status='running',
            updated_at=timezone.now() - timedelta(minutes=22))
        self.assertEqual(self.status(job['job_id'])['status'], 'unknown')
        self.send_task.assert_called_once()

    def test_uncertain_retry_replays_original_receipt_after_reference_changes(self):
        paths = self.reference()
        first = self.submit_image(reference_paths=paths)
        revision = first['input_snapshot']['reference_versions'][paths[0]]
        workspace.write_file(self.session, paths[0], [b'replacement image'], revision)
        repeated = self.submit_image(reference_paths=paths)
        self.assertEqual(first, repeated)
        self.assertEqual(WorkspaceGeneration.objects.count(), 1)
        self.send_task.assert_called_once()

    def test_changed_model_configuration_never_silently_changes_queued_job(self):
        job = self.submit_image()
        self.image_model.model_name = 'different-model'; self.image_model.save()
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation') as provider:
            execute_generation(job['job_id'])
        provider.assert_not_called()
        self.assertIn('模型配置已变化', self.status(job['job_id'])['error'])

    @override_settings(AGENT_MAX_MEDIA_JOBS_PER_RUN=1)
    def test_per_run_limit_is_enforced_but_identical_retry_does_not_consume_more(self):
        first = self.submit_image()
        self.assertEqual(self.submit_image(), first)
        with self.assertRaises(MCPToolError):
            self.submit_image(request_id='second-job')
        self.send_task.assert_called_once()
        self.assertEqual(WorkspaceGeneration.objects.count(), 1)

    def test_running_session_uses_model_snapshot_until_next_run(self):
        original = dict(self.session.payload['models'])
        self.session.payload['run'] = {'id': 'run-1', 'request': {'ui_context': {'model_choices': original}}}
        alternate = ModelProvider.objects.create(name='Alternate', provider_type='text2image', model_name='other')
        self.session.payload['models'] = {**original, 'text2image': str(alternate.pk)}
        self.session.save()
        result = self.submit_image()
        saved = WorkspaceGeneration.objects.get(pk=result['job_id'])
        self.assertEqual(saved.payload['model'], str(self.image_model.pk))

    def test_disabled_owner_cannot_submit_or_start_queued_media(self):
        job = self.submit_image()
        self.user.is_active = False; self.user.save()
        with self.assertRaises(MCPToolError):
            self.submit_image(request_id='after-revocation')
        with patch('apps.workflows.node_executors.execute_image_generation.execute_image_generation') as provider:
            execute_generation(job['job_id'])
        provider.assert_not_called()
        saved = WorkspaceGeneration.objects.get(pk=job['job_id'])
        self.assertEqual(saved.status, 'cancelled')
