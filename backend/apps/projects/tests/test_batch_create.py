from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework.response import Response

from apps.content.models import ContentRewrite
from apps.content.rewrite_service import save_rewrite
from apps.projects.models import Project, ProjectStage, Series
from apps.prompts.models import PromptTemplateSet


User = get_user_model()


class ProjectBatchCreateAPITestCase(APITestCase):
    def test_worker_removal_prevents_late_task_registration(self):
        from apps.projects.task_registry import get_project_task_ids, update_project_task_ids
        from apps.projects.tasks import _unregister_project_task

        project = Project.objects.create(user=self.user, name='Late registration')
        update_project_task_ids(project.pk, add='other-task')
        _unregister_project_task(project.pk, 'fast-task')
        update_project_task_ids(project.pk, add='fast-task')
        self.assertEqual(get_project_task_ids(project.pk), ['other-task'])

    def test_revoke_preserves_new_tasks_and_failed_revocations(self):
        from apps.projects.task_registry import get_project_task_ids, update_project_task_ids
        from apps.projects.pause_service import revoke_project_tasks

        project = Project.objects.create(user=self.user, name='Task registry')
        update_project_task_ids(project.pk, add='old-task')
        update_project_task_ids(project.pk, add='failed-revocation')

        def revoke(task_id):
            if task_id == 'failed-revocation':
                return Mock(revoke=Mock(side_effect=RuntimeError))
            update_project_task_ids(project.pk, add='new-task')
            result = Mock(state='STARTED')
            result.revoke.side_effect = lambda **kwargs: setattr(result, 'state', 'REVOKED')
            return result

        with patch('apps.projects.pause_service.AsyncResult', side_effect=revoke):
            self.assertEqual(revoke_project_tasks(project.pk),
                             (['old-task'], ['failed-revocation'], [], ['old-task']))
        self.assertEqual(get_project_task_ids(project.pk), ['failed-revocation', 'new-task'])

    @patch('apps.projects.views.is_stage_template_enabled', return_value=True)
    def test_retry_dispatch_error_preserves_worker_claim(self, _enabled):
        from apps.projects.tasks import _claim_manual_retry

        project = Project.objects.create(user=self.user, name='Retry worker claim')
        stage = ProjectStage.objects.create(project=project, stage_type='rewrite', status='failed')

        def claim_then_raise(**options):
            task = Mock()
            task.request.headers = options['headers']
            self.assertTrue(_claim_manual_retry(task, project.pk, 'rewrite', self.user.pk))
            raise ConnectionError('publish confirmation lost')

        with patch('apps.projects.tasks.execute_llm_stage.apply_async', side_effect=claim_then_raise):
            response = self.client.post(reverse('project-retry-stage', args=[project.pk]), {
                'stage_name': 'rewrite',
            }, format='json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['stage']['status'], 'processing')
        stage.refresh_from_db()
        self.assertEqual(stage.status, 'processing')
        self.assertEqual(stage.error_message, '')
        self.assertEqual(stage.retry_count, 1)

    @patch('apps.projects.views.is_stage_template_enabled', return_value=True)
    def test_retry_returns_dispatched_task_when_registration_fails(self, _enabled):
        project = Project.objects.create(user=self.user, name='Retry registration')
        stage = ProjectStage.objects.create(project=project, stage_type='rewrite', status='failed')
        with (
            patch('apps.projects.tasks.execute_llm_stage.apply_async', return_value=Mock(id='dispatched')) as delay,
            patch('apps.projects.views.ProjectViewSet._register_project_task', side_effect=RuntimeError),
            self.assertLogs('apps.projects.views', level='ERROR'),
        ):
            response = self.client.post(reverse('project-retry-stage', args=[project.pk]), {
                'stage_name': 'rewrite',
            }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data['task_id'], 'dispatched')
        self.assertIn('warning', response.data)
        delay.assert_called_once()
        stage.refresh_from_db()
        self.assertEqual(stage.status, 'processing')

    @patch('apps.projects.views.is_stage_template_enabled', return_value=True)
    @patch('apps.projects.views.ProjectViewSet._execute_stage_async')
    def test_retry_stage_dispatches_only_once_while_processing(self, dispatch, _enabled):
        project = Project.objects.create(user=self.user, name='Retry')
        stage = ProjectStage.objects.create(
            project=project, stage_type='rewrite', status='failed', input_data={'raw_text': 'Original'},
        )
        dispatch.return_value = Response({'task_id': 'retry-task'}, status=202)
        endpoint = reverse('project-retry-stage', args=[project.pk])
        payload = {'stage_name': 'rewrite'}
        first = self.client.post(endpoint, payload, format='json')
        self.assertEqual(first.status_code, 202, first.data)
        self.assertEqual(first.data['task_id'], 'retry-task')
        self.assertEqual(self.client.post(endpoint, payload, format='json').status_code, 409)
        stage.refresh_from_db()
        dispatch.assert_called_once_with(project, 'rewrite', stage.input_data, retry_started_at=stage.started_at)
        stage.refresh_from_db()
        self.assertEqual(stage.retry_count, 1)

    def test_manual_retry_worker_claim_rejects_duplicate_and_invalidated_message(self):
        from django.utils import timezone
        from apps.projects.tasks import _claim_manual_retry

        project = Project.objects.create(user=self.user, name='Retry claim')
        stage = ProjectStage.objects.create(
            project=project, stage_type='rewrite', status='processing', started_at=timezone.now(),
        )
        task = Mock()
        task.request.headers = {'manual_stage_retry_at': stage.started_at.isoformat()}
        self.assertTrue(_claim_manual_retry(task, project.pk, 'rewrite', self.user.pk))
        self.assertFalse(_claim_manual_retry(task, project.pk, 'rewrite', self.user.pk))
        ProjectStage.objects.filter(pk=stage.pk).update(status='failed', started_at=stage.started_at)
        self.assertFalse(_claim_manual_retry(task, project.pk, 'rewrite', self.user.pk))

    @patch('apps.projects.views.is_stage_template_enabled', return_value=True)
    @patch('apps.projects.views.ProjectViewSet._execute_stage_async', side_effect=RuntimeError('broker unavailable'))
    def test_retry_stage_reports_uncertain_dispatch(self, _dispatch, _enabled):
        project = Project.objects.create(user=self.user, name='Retry dispatch failure')
        stage = ProjectStage.objects.create(project=project, stage_type='rewrite', status='failed')
        response = self.client.post(reverse('project-retry-stage', args=[project.pk]), {
            'stage_name': 'rewrite',
        }, format='json')
        self.assertEqual(response.status_code, 503)
        stage.refresh_from_db()
        self.assertEqual(stage.status, 'failed')
        self.assertEqual(stage.error_message, response.data['error'])

    def test_stage_input_patch_preserves_concurrent_worker_result(self):
        project = Project.objects.create(user=self.user, name='Stage patch')
        stage = ProjectStage.objects.create(project=project, stage_type='rewrite')
        original_save = ProjectStage.save

        def save_after_worker(instance, *args, **kwargs):
            ProjectStage.objects.filter(pk=instance.pk).update(
                status='completed', output_data={'text': 'worker result'},
            )
            return original_save(instance, *args, **kwargs)

        with patch.object(ProjectStage, 'save', save_after_worker):
            response = self.client.patch(reverse('project-update-stage-data', args=[project.pk]), {
                'stage_name': 'rewrite', 'input_data': {'text': 'new input'},
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        stage.refresh_from_db()
        self.assertEqual(stage.input_data, {'text': 'new input'})
        self.assertEqual(stage.output_data, {'text': 'worker result'})
        self.assertEqual(stage.status, 'completed')
        self.assertEqual(response.data['stage']['status'], 'completed')

    def test_legacy_asset_stage_patch_rejects_stale_output(self):
        from apps.workflows.state_service import fingerprint

        project = Project.objects.create(user=self.user, name='Asset stage patch')
        stage = ProjectStage.objects.create(
            project=project, stage_type='asset_extraction', output_data={'items': ['newer']},
        )
        endpoint = reverse('project-update-stage-data', args=[project.pk])
        payload = {'stage_name': 'asset_extraction', 'output_data': {'items': ['candidate']}}
        conflict = self.client.patch(endpoint, {
            **payload, 'base_revision': fingerprint({'items': []}),
        }, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.data)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, {'items': ['newer']})

        accepted = {
            **payload, 'base_revision': fingerprint(stage.output_data),
            'request_id': '7fdd4f33-246d-4eac-9082-f7f93f5b61ca',
        }
        saved = self.client.patch(endpoint, accepted, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['stage']['output_revision'], fingerprint(payload['output_data']))

        later = self.client.patch(endpoint, {**payload, 'output_data': {'items': ['later']}}, format='json')
        self.assertEqual(later.status_code, 200, later.data)
        replay = self.client.patch(endpoint, accepted, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json(), saved.json())
        conflict = self.client.patch(endpoint, {**accepted, 'input_data': {}}, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.data)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, {'items': ['later']})

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='西游记', description='神话冒险', user=self.user)
        self.prompt_set = PromptTemplateSet.objects.create(
            name='默认提示词集',
            description='测试用',
            created_by=self.user,
            is_active=True,
        )

    def test_legacy_rewrite_retry_preserves_generation_metadata_and_updated_at(self):
        project = Project.objects.create(user=self.user, series=self.series, name='Rewrite', original_topic='Original')
        rewrite = save_rewrite(project, {
            'original_text': 'Original', 'rewritten_text': 'Generated',
            'generation_metadata': {'source': 'fixture'}, 'prompt_used': 'Generate a rewrite',
        })
        endpoint = reverse('project-update-rewrite', args=[project.pk])
        payload = {'rewritten_text': 'Edited'}
        first = self.client.patch(endpoint, payload, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        repeat = self.client.patch(endpoint, payload, format='json')
        self.assertEqual(repeat.status_code, 200, repeat.data)
        self.assertEqual(repeat.data, first.data)
        rewrite.refresh_from_db()
        self.assertEqual(rewrite.rewritten_text, 'Edited')
        self.assertEqual(rewrite.generation_metadata, {'source': 'fixture'})
        self.assertEqual(rewrite.prompt_used, 'Generate a rewrite')
        self.assertEqual(rewrite.updated_at.isoformat(), first.data['rewrite']['updated_at'])
        events = self.client.get(reverse('project-rewrite-events', args=[project.pk]))
        self.assertEqual(events.status_code, 200)
        self.assertEqual(len(events.data['events']), 2)
        self.assertEqual(events.data['events'][-1]['revision'], first.data['rewrite']['updated_at'])
        snapshot = self.client.get(reverse('project-rewrite-state', args=[project.pk]))
        self.assertEqual(snapshot.status_code, 200)
        self.assertEqual(snapshot.data['revision'], events.data['events'][-1]['revision'])
        self.assertEqual(snapshot.data['document']['rewritten_text'], 'Edited')

    def test_rewrite_event_cursor_and_readback_are_owner_scoped(self):
        project = Project.objects.create(user=self.user, name='Rewrite subscription')
        state_url = reverse('project-rewrite-state', args=[project.pk])
        events_url = reverse('project-rewrite-events', args=[project.pk])
        self.assertEqual(self.client.get(state_url).data, {'revision': None, 'document': None})
        save_rewrite(project, {'original_text': 'Original', 'rewritten_text': 'First'})
        first_page = self.client.get(events_url).data
        cursor = first_page['next_cursor']
        save_rewrite(project, {'rewritten_text': 'Second'})
        self.client.force_authenticate(User.objects.create_user(username='other-rewrite-reader'))
        self.assertEqual(self.client.get(state_url).status_code, 404)
        self.assertEqual(self.client.get(events_url, {'after': cursor}).status_code, 404)
        self.client.force_authenticate(self.user)
        second_page = self.client.get(events_url, {'after': cursor}).data
        self.assertEqual(len(second_page['events']), 1)
        snapshot = self.client.get(state_url).data
        self.assertEqual(snapshot['revision'], second_page['events'][0]['revision'])
        self.assertEqual(snapshot['document']['rewritten_text'], 'Second')
        endpoint = reverse('project-update-rewrite', args=[project.pk])
        self.assertEqual(self.client.patch(endpoint, {
            'rewritten_text': 'Stale', 'base_revision': first_page['events'][0]['revision'],
        }, format='json').status_code, 409)
        self.assertEqual(self.client.get(events_url, {
            'after': second_page['next_cursor'],
        }).data['events'], [])
        self.assertEqual(self.client.get(state_url).data, snapshot)
        self.assertEqual(self.client.patch(endpoint, {
            'rewritten_text': 'Third', 'base_revision': snapshot['revision'],
        }, format='json').status_code, 200)

    def test_rewrite_request_replays_original_receipt_after_later_edit(self):
        project = Project.objects.create(user=self.user, name='Rewrite receipts')
        endpoint = reverse('project-update-rewrite', args=[project.pk])
        payload = {'rewritten_text': 'First', 'base_revision': None, 'request_id': 'first-save'}
        first = self.client.patch(endpoint, payload, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        save_rewrite(project, {'rewritten_text': 'Later'})
        repeated = self.client.patch(endpoint, payload, format='json')
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(repeated.data, first.data)
        conflict = self.client.patch(endpoint, {**payload, 'rewritten_text': 'Changed'}, format='json')
        self.assertEqual(conflict.status_code, 409)
        rewrite = ContentRewrite.objects.get(project=project)
        self.assertEqual(rewrite.rewritten_text, 'Later')
        self.assertEqual(rewrite.events.count(), 2)

    def test_rewrite_rolls_back_when_event_write_fails(self):
        project = Project.objects.create(user=self.user, name='Rewrite rollback')
        rewrite = save_rewrite(project, {'original_text': 'Original', 'rewritten_text': 'Before'})
        revision = rewrite.updated_at
        with patch('apps.content.rewrite_service.ContentRewriteEvent.objects.create',
                   side_effect=DatabaseError('event write failed')):
            with self.assertRaises(DatabaseError):
                save_rewrite(project, {'rewritten_text': 'After'})
        rewrite.refresh_from_db()
        self.assertEqual(rewrite.rewritten_text, 'Before')
        self.assertEqual(rewrite.updated_at, revision)
        self.assertEqual(rewrite.events.count(), 1)

    def test_background_rewrite_preserves_edit_during_generation(self):
        from apps.content.processors.llm_stage import LLMStageProcessor

        project = Project.objects.create(user=self.user, name='Concurrent rewrite')
        rewrite = save_rewrite(project, {'rewritten_text': 'Before'})
        processor = LLMStageProcessor('rewrite')

        def generate(**kwargs):
            save_rewrite(project, {'rewritten_text': 'Human edit'})
            yield {'type': 'token', 'content': 'Generated', 'full_text': 'Generated'}
            yield {'type': 'done'}

        with (
            patch.object(processor, '_get_prompt_template', return_value=Mock()),
            patch.object(processor, '_get_ai_client', return_value=Mock(config={}, generate_stream=generate)),
            patch.object(processor, '_get_current_provider', return_value=None),
            patch.object(processor, '_build_prompt', return_value='Rewrite'),
            patch('apps.content.processors.llm_stage.resolve_stage_client_params', return_value={}),
            self.assertLogs('apps.content.processors.llm_stage', level='ERROR'),
        ):
            events = list(processor.process_stream(project.pk))
        self.assertEqual(events[-1]['type'], 'error')
        self.assertIn('文案版本已变化', events[-1]['error'])
        rewrite.refresh_from_db()
        self.assertEqual(rewrite.rewritten_text, 'Human edit')
        self.assertEqual(rewrite.events.count(), 2)

    def test_batch_create_projects_success(self):
        response = self.client.post(
            reverse('project-batch-create'),
            {
                'series': str(self.series.id),
                'description': '同一套基础设定',
                'prompt_template_set': str(self.prompt_set.id),
                'start_episode_number': 3,
                'episodes': [
                    {
                        'episode_title': '三打白骨精上',
                        'original_topic': '第一集文案',
                    },
                    {
                        'episode_title': '三打白骨精中',
                        'original_topic': '第二集文案',
                        'name': '白骨风波',
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['count'], 2)

        projects = Project.objects.filter(series=self.series).order_by('episode_number')
        self.assertEqual(projects.count(), 2)
        self.assertEqual(list(projects.values_list('episode_number', flat=True)), [3, 4])
        self.assertEqual(projects[0].name, '第3集')
        self.assertEqual(projects[1].name, '白骨风波')
        self.assertTrue(all(project.prompt_template_set_id == self.prompt_set.id for project in projects))
        self.assertTrue(all(project.description == '同一套基础设定' for project in projects))
        self.assertEqual(ProjectStage.objects.filter(project__in=projects).count(), 16)
        self.assertEqual(ContentRewrite.objects.filter(project__in=projects).count(), 2)
        for project in projects:
            snapshot = self.client.get(reverse('project-rewrite-state', args=[project.pk]))
            events = self.client.get(reverse('project-rewrite-events', args=[project.pk]))
            self.assertEqual(snapshot.status_code, 200)
            self.assertEqual(events.status_code, 200)
            self.assertEqual(snapshot.data['document']['original_text'], project.original_topic)
            self.assertEqual([event['revision'] for event in events.data['events']],
                             [snapshot.data['revision']])

    def test_batch_create_uses_latest_episode_defaults(self):
        latest = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=5,
            sort_order=5,
            episode_title='前情提要',
            name='第5集',
            description='旧描述',
            original_topic='旧文案',
            prompt_template_set=self.prompt_set,
        )
        for stage_type in ['rewrite', 'asset_extraction', 'storyboard', 'image_generation', 'multi_grid_image', 'camera_movement', 'video_generation', 'image_edit']:
            ProjectStage.objects.create(project=latest, stage_type=stage_type, status='pending')
        ContentRewrite.objects.create(project=latest, original_text=latest.original_topic)

        response = self.client.post(
            reverse('project-batch-create'),
            {
                'series': str(self.series.id),
                'episodes': [
                    {'episode_title': '新篇章一', 'original_topic': '文案一'},
                    {'episode_title': '新篇章二', 'original_topic': '文案二'},
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        created = Project.objects.filter(series=self.series).exclude(id=latest.id).order_by('episode_number')
        self.assertEqual(list(created.values_list('episode_number', flat=True)), [6, 7])
        self.assertTrue(all(project.prompt_template_set_id == self.prompt_set.id for project in created))

    def test_batch_create_rejects_existing_episode_number(self):
        Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=2,
            sort_order=2,
            episode_title='已存在分集',
            name='第2集',
            original_topic='旧文案',
        )

        response = self.client.post(
            reverse('project-batch-create'),
            {
                'series': str(self.series.id),
                'start_episode_number': 2,
                'episodes': [
                    {'episode_title': '冲突分集', 'original_topic': '新文案'},
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_episode_number', response.data)
        self.assertEqual(Project.objects.filter(series=self.series).count(), 1)
