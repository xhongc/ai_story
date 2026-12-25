import uuid
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from types import SimpleNamespace
from unittest.mock import patch

from core.ai_client.base import AIResponse

from apps.content.models import CameraMovement, ContentRewrite, GeneratedImage, GeneratedVideo, Storyboard
from apps.projects.models import Project, ProjectStage, Series
from apps.workflows.node_schema_runtime import prepare_node_run_input_payload
from apps.workflows.node_executors.execute_image_generation import execute_image_generation
from apps.workflows.node_executors.execute_rewrite import execute_rewrite
from apps.workflows.node_executors.execute_video_generation import execute_video_generation
from apps.workflows.node_executors.lifecycle import finalize_success
from apps.workflows.models import (
    WorkflowCallbackEvent,
    WorkflowCanvas,
    WorkflowEdge,
    WorkflowNode,
    WorkflowNodeRun,
    WorkflowNodeRunEvent,
    WorkflowNodeSchema,
    WorkflowRun,
)


User = get_user_model()


def initialize_project(project):
    for stage_type in ['rewrite', 'asset_extraction', 'storyboard', 'image_generation', 'multi_grid_image', 'camera_movement', 'video_generation', 'image_edit']:
        ProjectStage.objects.create(project=project, stage_type=stage_type, status='pending')
    ContentRewrite.objects.create(project=project, original_text=project.original_topic)


class WorkflowCanvasPermissionAPITestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='canvas-owner', password='secret123')
        self.other_user = User.objects.create_user(username='canvas-other', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='本人作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='本人文案',
        )
        self.other_series = Series.objects.create(name='其他作品', description='desc', user=self.other_user)
        self.other_project = Project.objects.create(
            user=self.other_user,
            series=self.other_series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='其他文案',
        )
        self.canvas = WorkflowCanvas.objects.create(
            name='本人画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.other_canvas = WorkflowCanvas.objects.create(
            name='其他用户画板',
            project=self.other_project,
            series=self.other_series,
            created_by=self.other_user,
            status='active',
        )
        self.cross_project_canvas = WorkflowCanvas.objects.create(
            name='跨项目历史脏数据',
            project=self.other_project,
            series=self.other_series,
            created_by=self.user,
            status='active',
        )
        self.missing_creator_canvas = WorkflowCanvas.objects.create(
            name='缺少创建人的历史数据',
            project=self.project,
            series=self.series,
            created_by=None,
            status='active',
        )

    def test_canvas_list_only_returns_current_user_items(self):
        WorkflowNode.objects.create(canvas=self.canvas, node_key='text', node_type='rewrite')
        empty_canvas = WorkflowCanvas.objects.create(
            project=self.project, created_by=self.user, name='Empty canvas',
        )
        response = self.client.get(reverse('workflow-canvas-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        items = response.data.get('results', response.data)
        canvas_ids = {str(item['id']) for item in items}
        self.assertIn(str(self.canvas.id), canvas_ids)
        self.assertNotIn(str(self.other_canvas.id), canvas_ids)
        self.assertNotIn(str(self.cross_project_canvas.id), canvas_ids)
        self.assertNotIn(str(self.missing_creator_canvas.id), canvas_ids)
        self.assertEqual({str(item['id']): item['nodes_count'] for item in items}, {
            str(self.canvas.id): 1,
            str(empty_canvas.id): 0,
        })

    def test_canvas_detail_rejects_other_user_item(self):
        response = self.client.get(reverse('workflow-canvas-detail', args=[self.other_canvas.id]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_canvas_detail_reports_latest_execution_error_until_success(self):
        from apps.workflows.node_executors.lifecycle import finalize_failure, finalize_success

        node = WorkflowNode.objects.create(canvas=self.canvas, node_key='text', node_type='rewrite')
        url = reverse('workflow-canvas-detail', args=[self.canvas.pk])
        WorkflowNodeRun.objects.create(
            canvas=self.other_canvas, node=node, node_key=node.node_key, node_type=node.node_type,
            status='failed', sequence=99, error_message='other canvas failure',
        )
        for sequence, reason in enumerate(('previous failure', 'latest failure'), start=1):
            run = WorkflowNodeRun.objects.create(
                canvas=self.canvas, node=node, node_key=node.node_key, node_type=node.node_type,
                status='running', sequence=sequence,
            )
            finalize_failure(str(run.pk), reason)
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.data['nodes'][0]['latest_run_error'], reason)

        run = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=node, node_key=node.node_key, node_type=node.node_type,
            status='running', sequence=3,
        )
        finalize_success(str(run.pk), output_payload={}, normalized_output={'text': 'done'})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['nodes'][0]['status'], 'completed')
        self.assertEqual(response.data['nodes'][0]['latest_run_error'], '')

    def test_canvas_detail_rejects_cross_project_item(self):
        response = self.client.get(reverse('workflow-canvas-detail', args=[self.cross_project_canvas.id]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_canvas_create_rejects_other_user_project(self):
        response = self.client.post(
            reverse('workflow-canvas-list'),
            {
                'name': '跨用户画板',
                'project': str(self.other_project.id),
                'series': str(self.other_series.id),
                'status': 'draft',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(WorkflowCanvas.objects.filter(name='跨用户画板').count(), 0)


class WorkflowCallbackAPITestCase(APITestCase):
    def test_audit_includes_proxy_rejections_in_same_window(self):
        import gzip
        import json
        from datetime import timedelta
        from io import StringIO
        from tempfile import NamedTemporaryFile

        from django.core.management import call_command
        from django.core.management.base import CommandError
        from django.utils import timezone

        path = reverse('workflow-callback-list')
        now = timezone.now().replace(microsecond=0) - timedelta(minutes=2)
        until = now + timedelta(minutes=1)
        from apps.workflows.models import WorkflowCallbackEvent

        for received in (now, until):
            event = WorkflowCallbackEvent.objects.create(
                provider='fixture', event_type='task.completed', idempotency_key=received.isoformat(),
            )
            WorkflowCallbackEvent.objects.filter(pk=event.pk).update(received_at=received)

        def line(method, target, status, received=now):
            return f'127.0.0.1 - - [{received:%d/%b/%Y:%H:%M:%S %z}] "{method} {target} HTTP/1.1" {status} 12\n'

        output = StringIO()
        with NamedTemporaryFile(mode='w', encoding='utf-8') as source, NamedTemporaryFile(suffix='.gz') as rotated:
            source.writelines([
                line('POST', path + '?query=fixture', 401),
                line('GET', path, 200),
                line('POST', path + 'other/', 404),
                line('POST', path, 403, now - timedelta(days=3)),
                line('POST', path, 403, until),
                'malformed\n',
            ])
            source.flush()
            with gzip.open(rotated.name, 'wt', encoding='utf-8') as archive:
                archive.write(line('POST', path, 200))
            call_command('audit_legacy_callbacks', '--since', now.isoformat(), '--until', until.isoformat(),
                         '--access-log', source.name,
                         '--access-log', rotated.name, stdout=output)
            with open(rotated.name, 'wb') as damaged:
                damaged.write(b'\x1f\x8b')
            with self.assertRaisesMessage(CommandError, rotated.name):
                call_command('audit_legacy_callbacks', '--access-log', rotated.name, stdout=StringIO())
        report = json.loads(output.getvalue())
        self.assertEqual(sum(row['count'] for row in report['recorded_events']), 1)
        self.assertEqual(report['proxy_access'], {
            'files': 2, 'unparsed_lines': 1,
            'earliest_at': (now - timedelta(days=3)).isoformat(timespec='seconds'),
            'latest_at': until.isoformat(timespec='seconds'),
            'requests_since_cutoff': 4,
            'posts_by_status': {'200': 1, '401': 1},
        })

    def test_callback_access_log_records_rejected_request_without_body(self):
        with self.assertLogs('apps.workflows.views', level='INFO') as records:
            response = self.client.post(reverse('workflow-callback-list'), {
                'payload': {'private_text': 'fixture body'},
            }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual([record.getMessage() for record in records.records],
                         ['legacy_workflow_callback status=400 outcome=rejected'])
        self.assertFalse(WorkflowCallbackEvent.objects.exists())

    def test_audit_legacy_callbacks_reports_recorded_events_and_waiting_runs(self):
        import json
        from io import StringIO
        from django.core.management import call_command
        from apps.workflows.models import WorkflowCallbackEvent

        WorkflowCallbackEvent.objects.create(
            provider='fixture', event_type='task.completed', idempotency_key='audit-fixture',
            process_status='processed',
        )
        WorkflowNodeRun.objects.filter(pk=self.node_run.pk).update(status='waiting_callback')
        for run_status in ('pending', 'queued', 'running', 'completed'):
            WorkflowNodeRun.objects.create(
                canvas=self.canvas, node_key=f'legacy-{run_status}', node_type='rewrite',
                status=run_status,
            )
        WorkflowNodeRun.objects.create(
            canvas=self.canvas, node_key='managed', node_type='rewrite',
            status='waiting_callback', execution_context={'schema_version': 1},
        )
        output = StringIO()
        call_command('audit_legacy_callbacks', stdout=output)
        report = json.loads(output.getvalue())
        self.assertEqual(report['legacy_waiting_callback_runs'], 1)
        self.assertEqual(report['legacy_open_runs_by_status'], {
            'pending': 1, 'queued': 1, 'running': 1, 'waiting_callback': 1,
        })
        self.assertEqual(report['recorded_events'], [
            {'provider': 'fixture', 'process_status': 'processed', 'count': 1},
        ])

    def setUp(self):
        self.user = User.objects.create_user(username='workflow-user', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='测试作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        self.canvas = WorkflowCanvas.objects.create(
            name='测试画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.rewrite_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='rewrite_node',
            node_type='rewrite',
            title='改写',
            status='completed',
        )
        self.storyboard_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='storyboard_node',
            node_type='storyboard',
            title='分镜',
            status='completed',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='edge-1',
            source_node=self.rewrite_node,
            target_node=self.storyboard_node,
        )
        self.node_run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run,
            canvas=self.canvas,
            node=self.rewrite_node,
            node_key='rewrite_node',
            node_type='rewrite',
            status='waiting_callback',
            external_task_id='ext-task-1',
        )

    def test_callback_rejects_node_run_outside_the_selected_canvas(self):
        other = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Other')
        response = self.client.post(reverse('workflow-callback-list'), {
            'canvas_id': str(other.pk), 'node_run_id': str(self.node_run.pk),
            'provider': 'linknow', 'event_type': 'task.completed', 'idempotency_key': 'wrong-scope',
            'status': 'completed',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.node_run.refresh_from_db()
        self.assertEqual(self.node_run.status, 'waiting_callback')
        self.assertFalse(WorkflowCallbackEvent.objects.exists())

    def test_cancelled_callback_blocks_pending_dependencies(self):
        downstream = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas,
            node=self.storyboard_node, node_key=self.storyboard_node.node_key, node_type='storyboard',
        )
        response = self.client.post(reverse('workflow-callback-list'), {
            'workflow_run_id': str(self.workflow_run.pk), 'node_run_id': str(self.node_run.pk),
            'provider': 'linknow', 'event_type': 'task.cancelled', 'idempotency_key': 'cancelled-result',
            'status': 'cancelled',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.node_run.refresh_from_db()
        self.rewrite_node.refresh_from_db()
        self.storyboard_node.refresh_from_db()
        downstream.refresh_from_db()
        self.assertEqual(self.node_run.status, 'cancelled')
        self.assertIsNotNone(self.node_run.completed_at)
        self.assertEqual(self.rewrite_node.status, 'cancelled')
        self.assertEqual(downstream.status, 'blocked')
        self.assertEqual(self.storyboard_node.status, 'blocked')

    def test_historical_callback_receipt_replays_only_matching_stored_fields(self):
        receipt = WorkflowCallbackEvent.objects.create(
            canvas=self.canvas, node_run=self.node_run, provider='linknow',
            event_type='task.completed', idempotency_key='historical-callback',
            external_task_id=self.node_run.external_task_id, payload={'text': 'original'},
            process_status='processed',
        )
        payload = {
            'canvas_id': str(self.canvas.pk), 'node_run_id': str(self.node_run.pk),
            'provider': receipt.provider, 'event_type': receipt.event_type,
            'idempotency_key': receipt.idempotency_key, 'external_task_id': receipt.external_task_id,
            'payload': receipt.payload,
        }
        url = reverse('workflow-callback-list')
        replay = self.client.post(url, payload, format='json')
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(replay.data['id'], str(receipt.pk))
        changed = self.client.post(url, {**payload, 'payload': {'text': 'different'}}, format='json')
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(WorkflowCallbackEvent.objects.count(), 1)

    def test_callback_is_idempotent_and_updates_rewrite(self):
        url = reverse('workflow-callback-list')
        payload = {
            'workflow_run_id': str(self.workflow_run.id),
            'node_run_id': str(self.node_run.id),
            'provider': 'linknow',
            'event_type': 'task.completed',
            'idempotency_key': 'callback-1',
            'external_task_id': 'ext-task-1',
            'status': 'completed',
            'payload': {'rewritten_text': '改写结果'},
            'normalized_output': {'rewritten_text': '改写结果'},
            'auto_apply': True,
        }

        response = self.client.post(url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(WorkflowCallbackEvent.objects.count(), 1)

        with self.assertLogs('apps.workflows.views', level='INFO') as records:
            response = self.client.post(url, payload, format='json')
        self.assertEqual([record.getMessage() for record in records.records],
                         ['legacy_workflow_callback status=201 outcome=replayed'])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(WorkflowCallbackEvent.objects.count(), 1)

        changed = self.client.post(url, {
            **payload, 'normalized_output': {'rewritten_text': '不同结果'},
        }, format='json')
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(WorkflowCallbackEvent.objects.count(), 1)

        self.node_run.refresh_from_db()
        self.assertEqual(self.node_run.status, 'completed')
        rewrite = ContentRewrite.objects.get(project=self.project)
        self.assertEqual(rewrite.rewritten_text, '改写结果')
        late = self.client.post(url, {
            **payload, 'idempotency_key': 'late-progress', 'event_type': 'task.running', 'status': 'running',
            'payload': {'rewritten_text': 'late'}, 'normalized_output': {'rewritten_text': 'late'},
        }, format='json')
        self.assertEqual(late.status_code, 201)
        self.assertEqual(late.data['process_status'], 'ignored')
        self.node_run.refresh_from_db()
        self.rewrite_node.refresh_from_db()
        rewrite.refresh_from_db()
        self.assertEqual(self.node_run.status, 'completed')
        self.assertEqual(self.rewrite_node.latest_output, {'rewritten_text': '改写结果'})
        self.assertEqual(rewrite.rewritten_text, '改写结果')


    def test_late_callback_records_history_without_replacing_current_result(self):
        from apps.workflows.models import WorkflowCanvasEvent

        WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.rewrite_node, node_key=self.rewrite_node.node_key,
            node_type='rewrite', status='completed', sequence=self.node_run.sequence + 1,
        )
        self.rewrite_node.latest_output = {'rewritten_text': 'Current result'}
        self.rewrite_node.save(update_fields=['latest_output'])
        response = self.client.post(reverse('workflow-callback-list'), {
            'canvas_id': str(self.canvas.pk), 'node_run_id': str(self.node_run.pk),
            'provider': 'linknow', 'event_type': 'task.completed',
            'idempotency_key': 'late-callback', 'status': 'completed',
            'normalized_output': {'rewritten_text': 'Older result'}, 'auto_apply': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.node_run.refresh_from_db()
        self.rewrite_node.refresh_from_db()
        self.assertEqual(self.node_run.status, 'completed')
        self.assertEqual(self.node_run.normalized_output['rewritten_text'], 'Older result')
        self.assertEqual(self.rewrite_node.latest_output, {'rewritten_text': 'Current result'})
        self.assertFalse(ContentRewrite.objects.filter(project=self.project, rewritten_text='Older result').exists())
        apply_url = reverse('workflow-node-run-apply', args=[self.node_run.pk])
        self.assertEqual(self.client.post(apply_url, {}, format='json').status_code, 409)
        self.assertFalse(ContentRewrite.objects.filter(project=self.project, rewritten_text='Older result').exists())
        self.assertFalse(WorkflowCanvasEvent.objects.filter(canvas=self.canvas, kind='execution_result').exists())

    def test_rewrite_apply_checks_base_and_replays_after_new_run(self):
        from apps.content.rewrite_service import rewrite_revision, save_rewrite
        from apps.workflows.execution_service import _context

        save_rewrite(self.project, {'rewritten_text': 'Original'})
        self.node_run.execution_context = _context(self.user, self.rewrite_node, {}, 'rewrite-test')
        self.assertEqual(self.node_run.execution_context['rewrite_base']['revision'],
                         rewrite_revision(self.project))
        self.node_run.status = 'completed'
        self.node_run.normalized_output = {'rewritten_text': 'Generated'}
        self.node_run.save()
        url = reverse('workflow-node-run-apply', args=[self.node_run.pk])
        save_rewrite(self.project, {'rewritten_text': 'Human edit'})
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        self.node_run.execution_context['rewrite_base']['revision'] = rewrite_revision(self.project)
        self.node_run.save(update_fields=['execution_context'])
        first = self.client.post(url, {}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        rewrite = save_rewrite(self.project, {'rewritten_text': 'Later edit'})
        WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.rewrite_node, node_key=self.rewrite_node.node_key,
            node_type='rewrite', status='completed', sequence=self.node_run.sequence + 1,
        )
        replay = self.client.post(url, {}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data['result'], first.data['result'])
        rewrite.refresh_from_db()
        self.assertEqual(rewrite.rewritten_text, 'Later edit')
        self.assertEqual(rewrite.events.count(), 4)

    def test_new_legacy_rewrite_callback_preserves_later_edit(self):
        from apps.content.rewrite_service import save_rewrite

        created = self.client.post(reverse('workflow-node-run-list'), {
            'node': str(self.rewrite_node.pk),
            'node_key': self.rewrite_node.node_key,
            'node_type': 'rewrite',
            'sequence': self.node_run.sequence + 1,
            'status': 'waiting_callback',
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        rewrite = save_rewrite(self.project, {'rewritten_text': 'Human edit'})
        response = self.client.post(reverse('workflow-callback-list'), {
            'canvas_id': str(self.canvas.pk), 'node_run_id': created.data['id'],
            'provider': 'linknow', 'event_type': 'task.completed',
            'idempotency_key': 'legacy-rewrite-conflict', 'status': 'completed',
            'normalized_output': {'rewritten_text': 'Late result'}, 'auto_apply': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['process_status'], 'processed')
        self.assertIn('文案版本已变化', response.data['error_message'])
        run = WorkflowNodeRun.objects.get(pk=created.data['id'])
        self.assertEqual(run.status, 'completed')
        self.assertEqual(run.normalized_output['rewritten_text'], 'Late result')
        self.assertTrue(run.events.filter(event_type='apply_conflict').exists())
        rewrite.refresh_from_db()
        self.assertEqual(rewrite.rewritten_text, 'Human edit')
        self.assertEqual(rewrite.events.count(), 1)

    def test_new_legacy_asset_callback_preserves_later_edit(self):
        node = WorkflowNode.objects.create(
            canvas=self.canvas, node_key='asset', node_type='asset_extraction',
        )
        created = self.client.post(reverse('workflow-node-run-list'), {
            'node': str(node.pk), 'node_key': node.node_key,
            'node_type': node.node_type, 'status': 'waiting_callback',
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        later_output = {'summary': 'Human edit'}
        stage, _ = ProjectStage.objects.update_or_create(
            project=self.project, stage_type='asset_extraction',
            defaults={'output_data': later_output},
        )
        response = self.client.post(reverse('workflow-callback-list'), {
            'canvas_id': str(self.canvas.pk), 'node_run_id': created.data['id'],
            'provider': 'linknow', 'event_type': 'task.completed',
            'idempotency_key': 'legacy-asset-conflict', 'status': 'completed',
            'normalized_output': {'items': [{'key': 'hero', 'label': 'Hero'}]}, 'auto_apply': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['process_status'], 'processed')
        self.assertIn('资产抽取阶段已更新', response.data['error_message'])
        self.assertTrue(WorkflowNodeRun.objects.get(pk=created.data['id']).events.filter(
            event_type='apply_conflict',
        ).exists())
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, later_output)

    def test_new_legacy_storyboard_callback_preserves_later_edit(self):
        node = WorkflowNode.objects.create(
            canvas=self.canvas, node_key='storyboard', node_type='storyboard',
        )
        created = self.client.post(reverse('workflow-node-run-list'), {
            'node': str(node.pk), 'node_key': node.node_key,
            'node_type': node.node_type, 'status': 'waiting_callback',
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        storyboard = Storyboard.objects.create(
            project=self.project, sequence_number=1, scene_description='Human edit',
        )
        response = self.client.post(reverse('workflow-callback-list'), {
            'canvas_id': str(self.canvas.pk), 'node_run_id': created.data['id'],
            'provider': 'linknow', 'event_type': 'task.completed',
            'idempotency_key': 'legacy-storyboard-conflict', 'status': 'completed',
            'normalized_output': {'storyboards': [
                {'sequence_number': 1, 'scene_description': 'Late result'},
            ]},
            'auto_apply': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIn('分镜版本已变化', response.data['error_message'])
        run = WorkflowNodeRun.objects.get(pk=created.data['id'])
        self.assertEqual(run.status, 'completed')
        self.assertTrue(run.events.filter(event_type='apply_conflict').exists())
        storyboard.refresh_from_db()
        self.assertEqual(storyboard.scene_description, 'Human edit')

    def test_legacy_run_delete_requires_terminal_status(self):
        url = reverse('workflow-node-run-detail', args=[self.node_run.pk])
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.assertTrue(WorkflowNodeRun.objects.filter(pk=self.node_run.pk, status='waiting_callback').exists())
        self.assertEqual(self.client.patch(url, {'status': 'failed'}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertFalse(WorkflowNodeRun.objects.filter(pk=self.node_run.pk).exists())

    def test_legacy_run_patch_projects_only_latest_run(self):
        from apps.workflows.models import WorkflowCanvasEvent

        latest = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.rewrite_node, node_key=self.rewrite_node.node_key,
            node_type='rewrite', status='waiting_callback', sequence=self.node_run.sequence + 1,
        )
        old_url = reverse('workflow-node-run-detail', args=[self.node_run.pk])
        self.assertEqual(self.client.patch(old_url, {'status': 'failed'}, format='json').status_code, 200)
        self.rewrite_node.refresh_from_db()
        self.assertEqual(self.rewrite_node.status, 'completed')
        url = reverse('workflow-node-run-detail', args=[latest.pk])
        for _ in range(2):
            self.assertEqual(self.client.patch(url, {'status': 'failed'}, format='json').status_code, 200)
        self.rewrite_node.refresh_from_db()
        self.assertEqual(self.rewrite_node.status, 'failed')
        self.assertEqual(list(WorkflowCanvasEvent.objects.filter(
            canvas=self.canvas, kind='execution_result',
        ).values_list('change_id', flat=True)), [latest.pk])

    def test_failed_execution_paths_publish_canvas_events(self):
        from apps.workflows.models import WorkflowCanvasEvent
        from apps.workflows.node_executors.lifecycle import finalize_failure

        payload = {
            'canvas_id': str(self.canvas.pk),
            'node_run_id': str(self.node_run.pk),
            'provider': 'linknow',
            'event_type': 'task.failed',
            'idempotency_key': 'failed-callback',
            'status': 'failed',
        }
        url = reverse('workflow-callback-list')
        for _ in range(2):
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 201)
        self.rewrite_node.refresh_from_db()
        self.assertEqual(self.rewrite_node.status, 'failed')
        events = WorkflowCanvasEvent.objects.filter(canvas=self.canvas, kind='execution_result')
        self.assertEqual(list(events.values_list('change_id', flat=True)), [self.node_run.pk])

        local_run = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.storyboard_node,
            node_key=self.storyboard_node.node_key, node_type='storyboard', status='running',
        )
        finalize_failure(str(local_run.pk), 'fixture failure')
        self.storyboard_node.refresh_from_db()
        self.assertEqual(self.storyboard_node.status, 'failed')
        self.assertCountEqual(events.values_list('change_id', flat=True), [self.node_run.pk, local_run.pk])


class WorkflowNodeApplyAPITestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='apply-user', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='测试作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        self.canvas = WorkflowCanvas.objects.create(
            name='应用画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.storyboard_node_model = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='storyboard_node',
            node_type='storyboard',
            title='分镜',
        )
        self.image_node_model = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='image_node',
            node_type='image_generation',
            title='图片',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='edge-storyboard-image',
            source_node=self.storyboard_node_model,
            target_node=self.image_node_model,
        )

    def test_generated_storyboards_publish_one_event_and_roll_back_with_it(self):
        import json
        from django.db import DatabaseError
        from apps.content.processors.llm_stage import LLMStageProcessor
        from apps.projects.models import StoryboardEvent
        from apps.projects.storyboard_state import snapshot

        processor = LLMStageProcessor('storyboard')
        stage = ProjectStage.objects.get(project=self.project, stage_type='storyboard')
        scene = {'scene_number': 1, 'shot_type': 'Wide', 'narration': 'Opening', 'visual_prompt': 'Street'}
        with patch.object(processor, '_get_current_provider', return_value=None):
            processor._save_result(self.project, stage, json.dumps({'scenes': [scene]}), '', {})
            event = StoryboardEvent.objects.get(project=self.project)
            self.assertEqual(event.change.revision, snapshot(self.project)['revision'])
            self.assertEqual(event.change.after['storyboards'][0]['narration_text'], 'Opening')
            processor._save_result(self.project, stage, json.dumps({'scenes': [scene]}), '', {})
            self.assertEqual(snapshot(self.project)['revision'], event.change.revision)
            self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 1)
            self.assertEqual(self.project.storyboard_changes.count(), 1)
            scene['narration'] = 'Changed'
            with patch.object(StoryboardEvent.objects, 'create', side_effect=DatabaseError('fixture')):
                with self.assertRaises(DatabaseError):
                    processor._save_result(self.project, stage, json.dumps({'scenes': [scene]}), '', {})
        self.assertEqual(snapshot(self.project)['revision'], event.change.revision)

    def test_shared_storyboard_first_apply_preserves_newer_edits(self):
        from apps.projects.storyboard_state import snapshot
        from apps.workflows.services import auto_apply_workflow_node_result

        run = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.storyboard_node_model,
            node_key=self.storyboard_node_model.node_key, node_type='storyboard',
            status='completed', normalized_output={'storyboards': [
                {'sequence_number': 1, 'scene_description': 'Late result'},
            ]},
            execution_context={'storyboard_base': {
                'project_id': str(self.project.pk), 'revision': snapshot(self.project)['revision'],
            }},
        )
        storyboard = Storyboard.objects.create(
            project=self.project, sequence_number=1, scene_description='Human edit',
        )
        url = reverse('workflow-node-run-apply', args=[run.pk])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        self.assertIn('分镜版本已变化', auto_apply_workflow_node_result(run))
        self.assertTrue(run.events.filter(event_type='apply_conflict').exists())
        storyboard.refresh_from_db()
        self.assertEqual(storyboard.scene_description, 'Human edit')

    def test_apply_storyboard_then_images(self):
        storyboard_node = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run,
            canvas=self.canvas,
            node=self.storyboard_node_model,
            node_key='storyboard_node',
            node_type='storyboard',
            normalized_output={
                'storyboards': [
                    {
                        'sequence_number': 1,
                        'scene_description': '场景1',
                        'narration_text': '旁白1',
                        'image_prompt': '提示词1',
                        'duration_seconds': 3,
                    }
                ]
            },
        )

        response = self.client.post(reverse('workflow-node-run-apply', args=[storyboard_node.id]), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        storyboard = Storyboard.objects.get(project=self.project, sequence_number=1)
        self.assertEqual(storyboard.scene_description, '场景1')
        from apps.projects.models import StoryboardEvent

        event = StoryboardEvent.objects.get(project=self.project)
        self.assertEqual(event.change.source, 'system')
        self.assertEqual(event.change.after['storyboards'][0]['id'], str(storyboard.pk))
        storyboard.scene_description = 'Edited after apply'
        storyboard.save(update_fields=['scene_description', 'updated_at'])
        WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.storyboard_node_model, node_key=storyboard_node.node_key,
            node_type='storyboard', sequence=storyboard_node.sequence + 1,
        )
        repeated = self.client.post(reverse('workflow-node-run-apply', args=[storyboard_node.id]), {}, format='json')
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.data['result'], response.data['result'])
        storyboard.refresh_from_db()
        self.assertEqual(storyboard.scene_description, 'Edited after apply')
        self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 1)

        image_node = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run,
            canvas=self.canvas,
            node=self.image_node_model,
            node_key='image_node',
            node_type='image_generation',
            normalized_output={
                'storyboards': [
                    {
                        'sequence_number': 1,
                        'images': [
                            {
                                'external_task_id': 'img-task-1',
                                'image_url': 'https://example.com/1.png',
                                'status': 'completed',
                                'width': 1280,
                                'height': 720,
                            }
                        ],
                    }
                ]
            },
        )

        response = self.client.post(reverse('workflow-node-run-apply', args=[image_node.id]), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        images = GeneratedImage.objects.filter(storyboard=storyboard)
        self.assertEqual(images.count(), 1)
        self.assertEqual(images.first().image_url, 'https://example.com/1.png')
        from apps.projects.storyboard_state import snapshot

        events = StoryboardEvent.objects.filter(project=self.project)
        self.assertEqual(events.count(), 2)
        revision = snapshot(self.project)['revision']
        self.assertTrue(events.filter(change__revision=revision).exists())
        updated_at = images.first().updated_at
        repeated = self.client.post(reverse('workflow-node-run-apply', args=[image_node.id]), {}, format='json')
        self.assertEqual(repeated.data['result'], response.data['result'])
        self.assertEqual(images.first().updated_at, updated_at)
        self.assertEqual(events.count(), 2)
        self.assertEqual(snapshot(self.project)['revision'], revision)

    def test_video_backfill_rejects_replaced_storyboard(self):
        from apps.workflows.services import auto_apply_workflow_node_result

        storyboard = Storyboard.objects.create(project=self.project, sequence_number=1)
        node = WorkflowNode.objects.create(
            canvas=self.canvas, node_key='late-video', node_type='video_generation',
        )
        created = self.client.post(reverse('workflow-node-run-list'), {
            'node': str(node.pk), 'node_key': node.node_key, 'node_type': node.node_type,
            'status': 'completed', 'normalized_output': {'storyboards': [{
                'sequence_number': 1, 'videos': [{'video_url': 'https://example.com/late.mp4'}],
            }]},
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        run = WorkflowNodeRun.objects.get(pk=created.data['id'])
        storyboard.delete()
        replacement = Storyboard.objects.create(project=self.project, sequence_number=1)
        url = reverse('workflow-node-run-apply', args=[run.pk])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        self.assertIn('回填目标分镜已不存在', auto_apply_workflow_node_result(run))
        self.assertTrue(run.events.filter(event_type='apply_conflict').exists())
        self.assertFalse(GeneratedVideo.objects.filter(storyboard=replacement).exists())
        self.assertFalse(run.bindings.exists())

    def test_media_backfill_requires_batch_binding_for_new_sequence(self):
        from apps.projects.models import StoryboardEvent
        from apps.workflows.models import WorkflowBinding
        from apps.workflows.services import _batch_upstream_node_ids, media_storyboard_targets

        targets = media_storyboard_targets(self.project.pk)
        media_run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas,
            node_key='media', node_type='image_generation', status='completed',
            execution_context={
                'schema_version': 1, 'contract_version': 1,
                'media_storyboard_targets': targets,
            },
            normalized_output={'storyboards': [{
                'sequence_number': 2, 'images': [{'image_url': 'https://example.com/frame.png'}],
            }]},
        )
        url = reverse('workflow-node-run-apply', args=[media_run.pk])
        unrelated = Storyboard.objects.create(project=self.project, sequence_number=2)
        other_canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Other canvas')
        misplaced_run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=other_canvas,
            node_key='misplaced-storyboard', node_type='storyboard', status='completed',
        )
        WorkflowBinding.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas, node_run=misplaced_run,
            binding_type='storyboard', target_key='storyboard:2',
            target_id=str(unrelated.pk), sequence_number=2,
        )
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        self.assertFalse(GeneratedImage.objects.filter(storyboard=unrelated).exists())
        unrelated.delete()

        source = WorkflowNode.objects.create(canvas=self.canvas, node_key='source', node_type='storyboard')
        middle = WorkflowNode.objects.create(canvas=self.canvas, node_key='middle', node_type='rewrite')
        storyboard_run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas, node=source,
            node_key='batch-storyboard', node_type='storyboard', status='completed',
            normalized_output={'storyboards': [
                {'sequence_number': 2, 'scene_description': 'Batch scene'},
                {'sequence_number': 3, 'scene_description': 'Next scene'},
            ]},
        )
        response = self.client.post(reverse('workflow-node-run-apply', args=[storyboard_run.pk]), {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        media_run.execution_context.update(batch_node_ids=[str(source.pk), str(middle.pk)], upstream_nodes=[])
        media_run.save(update_fields=['execution_context'])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        self.assertFalse(media_run.bindings.exists())

        WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas, node=middle,
            node_key=middle.node_key, node_type='rewrite', status='completed',
            execution_context={'upstream_nodes': [{'id': str(source.pk)}]},
        )
        media_run.execution_context['upstream_nodes'] = [{'id': str(middle.pk)}]
        media_run.normalized_output['storyboards'].append({
            'sequence_number': 3, 'images': [{'image_url': 'https://example.com/next.png'}],
        })
        media_run.save(update_fields=['execution_context', 'normalized_output'])
        events = StoryboardEvent.objects.filter(project=self.project)
        event_count = events.count()
        media_run.normalized_output['storyboards'].append({
            'sequence_number': 4, 'images': [{'image_url': 'https://example.com/unbound.png'}],
        })
        media_run.save(update_fields=['normalized_output'])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        self.assertFalse(GeneratedImage.objects.filter(storyboard__project=self.project).exists())
        self.assertFalse(media_run.bindings.exists())
        self.assertEqual(events.count(), event_count)

        media_run.normalized_output['storyboards'].pop()
        media_run.save(update_fields=['normalized_output'])
        with patch('apps.workflows.services._batch_upstream_node_ids', wraps=_batch_upstream_node_ids) as upstream:
            response = self.client.post(url, {}, format='json')
        upstream.assert_called_once()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(GeneratedImage.objects.filter(
            storyboard__project=self.project, storyboard__sequence_number__in=[2, 3],
        ).count(), 2)

    def test_video_backfill_replay_preserves_original_source(self):
        from apps.projects.models import StoryboardEvent
        from apps.projects.storyboard_state import snapshot

        storyboard = Storyboard.objects.create(project=self.project, sequence_number=1)
        image = GeneratedImage.objects.create(storyboard=storyboard, image_url='https://example.com/first.png')
        CameraMovement.objects.create(storyboard=storyboard)
        run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas, node_key='video', node_type='video_generation',
            normalized_output={'storyboards': [{
                'sequence_number': 1, 'videos': [{'video_url': 'https://example.com/first.mp4'}],
            }]},
        )
        url = reverse('workflow-node-run-apply', args=[run.pk])
        first = self.client.post(url, {}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        video = GeneratedVideo.objects.get(storyboard=storyboard)
        self.assertEqual(video.image_id, image.pk)
        updated_at = video.updated_at
        GeneratedImage.objects.create(storyboard=storyboard, image_url='https://example.com/latest.png')
        revision = snapshot(self.project)['revision']
        events = StoryboardEvent.objects.filter(project=self.project)
        count = events.count()

        replay = self.client.post(url, {}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data['result'], first.data['result'])
        video.refresh_from_db()
        self.assertEqual(video.image_id, image.pk)
        self.assertEqual(video.updated_at, updated_at)
        self.assertEqual(snapshot(self.project)['revision'], revision)
        self.assertEqual(events.count(), count)

        GeneratedVideo.objects.filter(pk=video.pk).update(thumbnail_url='https://example.com/edited.png')
        replay = self.client.post(url, {}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data['result'], first.data['result'])
        run.normalized_output['storyboards'][0]['videos'][0]['video_url'] = 'https://example.com/changed.mp4'
        run.save(update_fields=['normalized_output'])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        video.refresh_from_db()
        self.assertEqual(video.thumbnail_url, 'https://example.com/edited.png')
        self.assertEqual(events.count(), count)

    def test_camera_first_backfill_rejects_newer_manual_edit(self):
        from apps.projects.storyboard_state import save_camera_movement

        storyboard = Storyboard.objects.create(project=self.project, sequence_number=1)
        node = WorkflowNode.objects.create(
            canvas=self.canvas, node_key='camera', node_type='camera_movement',
        )
        created = self.client.post(reverse('workflow-node-run-list'), {
            'node': str(node.pk), 'node_key': node.node_key,
            'node_type': node.node_type, 'status': 'completed',
            'normalized_output': {'storyboards': [{'sequence_number': 1, 'movement_type': 'pan'}]},
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        run = WorkflowNodeRun.objects.get(pk=created.data['id'])
        camera = save_camera_movement(storyboard, {'movement_type': 'tilt'})
        response = self.client.post(reverse('workflow-node-run-apply', args=[run.pk]), {}, format='json')
        self.assertEqual(response.status_code, 409)
        camera.refresh_from_db()
        self.assertEqual(camera.movement_type, 'tilt')
        self.assertFalse(run.bindings.exists())

    def test_camera_backfill_replay_preserves_later_edit(self):
        from apps.projects.models import StoryboardEvent
        from apps.projects.storyboard_state import save_camera_movement

        storyboard = Storyboard.objects.create(project=self.project, sequence_number=1)
        run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run, canvas=self.canvas, node_key='camera', node_type='camera_movement',
            normalized_output={'storyboards': [{'sequence_number': 1, 'movement_type': 'pan'}]},
        )
        url = reverse('workflow-node-run-apply', args=[run.pk])
        first = self.client.post(url, {}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        camera = save_camera_movement(storyboard, {'movement_type': 'tilt'})
        events = StoryboardEvent.objects.filter(project=self.project).count()
        replay = self.client.post(url, {}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data['result'], first.data['result'])
        camera.refresh_from_db()
        self.assertEqual(camera.movement_type, 'tilt')
        self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), events)
        run.normalized_output['storyboards'][0]['movement_type'] = 'zoom'
        run.save(update_fields=['normalized_output'])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)

    def test_apply_asset_extraction_stage_output(self):
        from apps.workflows.services import asset_extraction_revision, auto_apply_workflow_node_result

        asset_run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run,
            canvas=self.canvas,
            node=self.storyboard_node_model,
            node_key='asset_node',
            node_type='asset_extraction',
            normalized_output={
                'source_text': '故事文本',
                'source_type': 'manual',
                'summary': '抽取到角色和场景',
                'items': [
                    {
                        'temp_id': 'item_1',
                        'key': 'hero',
                        'label': '主角',
                        'group': '角色',
                        'variable_type': 'image',
                        'value': '',
                        'confidence': 0.9,
                        'match_status': 'unmatched',
                        'candidates': [],
                        'selected_asset_id': None,
                        'selected_action': None,
                    }
                ],
            },
        )

        url = reverse('workflow-node-run-apply', args=[asset_run.id])
        stage = ProjectStage.objects.get(project=self.project, stage_type='asset_extraction')
        original_output = stage.output_data
        asset_run.status = 'completed'
        asset_run.execution_context = {
            'schema_version': 1,
            'contract_version': 1,
            'asset_extraction_base': {
                'project_id': str(self.project.pk),
                'revision': asset_extraction_revision(self.project.pk),
            },
        }
        asset_run.save(update_fields=['status', 'execution_context'])
        ProjectStage.objects.filter(pk=stage.pk).update(output_data={'summary': '运行期间保存的内容'})
        self.assertTrue(auto_apply_workflow_node_result(asset_run))
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 409)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, {'summary': '运行期间保存的内容'})

        ProjectStage.objects.filter(pk=stage.pk).update(output_data=original_output)
        response = self.client.post(url, {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        stage = ProjectStage.objects.get(project=self.project, stage_type='asset_extraction')
        self.assertEqual(stage.output_data['summary'], '抽取到角色和场景')
        self.assertEqual(len(stage.output_data['items']), 1)
        self.assertEqual(stage.output_data['items'][0]['key'], 'hero')
        later_output = {**stage.output_data, 'summary': '后来保存的结果'}
        stage.output_data = later_output
        stage.save(update_fields=['output_data'])
        completed_at = stage.completed_at

        replay = self.client.post(url, {}, format='json')
        self.assertEqual(replay.status_code, status.HTTP_200_OK)
        self.assertEqual(replay.data['result'], response.data['result'])

        asset_run.normalized_output['summary'] = '同一运行的不同结果'
        asset_run.save(update_fields=['normalized_output'])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, status.HTTP_409_CONFLICT)
        stage.refresh_from_db()
        self.assertEqual(stage.output_data, later_output)
        self.assertEqual(stage.completed_at, completed_at)


class WorkflowInvalidationAPITestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='invalidate-user', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='测试作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.canvas = WorkflowCanvas.objects.create(
            name='失效画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.node_a = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='node_a',
            node_type='rewrite',
            title='A',
            status='completed',
            config_data={'prompt': 'v1'},
        )
        self.node_b = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='node_b',
            node_type='storyboard',
            title='B',
            status='completed',
        )
        self.node_c = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='node_c',
            node_type='image_generation',
            title='C',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='edge-a-b',
            source_node=self.node_a,
            target_node=self.node_b,
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='edge-b-c',
            source_node=self.node_b,
            target_node=self.node_c,
        )

    def test_downstream_discovery_queries_edges_once(self):
        from apps.workflows.services import get_downstream_node_ids

        with self.assertNumQueries(1):
            downstream = get_downstream_node_ids(self.canvas, iter([self.node_a.pk]))
        self.assertEqual(downstream, [str(self.node_b.pk), str(self.node_c.pk)])

    def test_graph_update_marks_downstream_nodes_stale_or_dirty(self):
        response = self.client.patch(
            reverse('workflow-canvas-graph', args=[self.canvas.id]),
            {
                'nodes': [
                    {
                        'id': str(self.node_a.id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'node_a',
                        'node_type': 'rewrite',
                        'title': 'A',
                        'status': 'completed',
                        'position_x': 0,
                        'position_y': 0,
                        'width': 320,
                        'height': 180,
                        'config_data': {'prompt': 'v2'},
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(self.node_b.id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'node_b',
                        'node_type': 'storyboard',
                        'title': 'B',
                        'status': 'completed',
                        'position_x': 0,
                        'position_y': 0,
                        'width': 320,
                        'height': 180,
                        'config_data': {},
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(self.node_c.id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'node_c',
                        'node_type': 'image_generation',
                        'title': 'C',
                        'status': 'idle',
                        'position_x': 0,
                        'position_y': 0,
                        'width': 320,
                        'height': 180,
                        'config_data': {},
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {},
                        'is_enabled': True,
                    },
                ],
                'edges': [
                    {
                        'id': str(self.canvas.edges.get(edge_key='edge-a-b').id),
                        'canvas': str(self.canvas.id),
                        'edge_key': 'edge-a-b',
                        'source_node': str(self.node_a.id),
                        'target_node': str(self.node_b.id),
                        'source_handle': '',
                        'target_handle': '',
                        'metadata': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(self.canvas.edges.get(edge_key='edge-b-c').id),
                        'canvas': str(self.canvas.id),
                        'edge_key': 'edge-b-c',
                        'source_node': str(self.node_b.id),
                        'target_node': str(self.node_c.id),
                        'source_handle': '',
                        'target_handle': '',
                        'metadata': {},
                        'is_enabled': True,
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.node_b.refresh_from_db()
        self.node_c.refresh_from_db()
        self.assertEqual(self.node_b.status, 'stale')
        self.assertEqual(self.node_c.status, 'dirty')


    def test_graph_update_can_persist_new_split_child_nodes_without_edges(self):
        new_child_id = uuid.uuid4()

        response = self.client.patch(
            reverse('workflow-canvas-graph', args=[self.canvas.id]),
            {
                'nodes': [
                    {
                        'id': str(self.node_a.id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'node_a',
                        'node_type': 'rewrite',
                        'title': 'A',
                        'status': 'completed',
                        'position_x': 0,
                        'position_y': 0,
                        'width': 320,
                        'height': 180,
                        'config_data': {'prompt': 'v1'},
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(self.node_b.id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'node_b',
                        'node_type': 'storyboard',
                        'title': 'B',
                        'status': 'completed',
                        'position_x': 320,
                        'position_y': 0,
                        'width': 320,
                        'height': 180,
                        'config_data': {},
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(self.node_c.id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'node_c',
                        'node_type': 'image_generation',
                        'title': 'C',
                        'status': 'idle',
                        'position_x': 640,
                        'position_y': 0,
                        'width': 320,
                        'height': 180,
                        'config_data': {},
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(new_child_id),
                        'canvas': str(self.canvas.id),
                        'node_key': 'text:split-child',
                        'node_type': 'rewrite',
                        'title': 'Split Child',
                        'status': 'dirty',
                        'position_x': 840,
                        'position_y': 120,
                        'width': 400,
                        'height': 250,
                        'config_data': {
                            'label': '分镜 1',
                            'type': 'text',
                            'text': 'child prompt',
                            'prompt': '',
                        },
                        'input_mapping': {},
                        'output_schema': {},
                        'latest_output': {
                            'text': 'child prompt',
                            'rewritten_text': 'child prompt',
                            'prompt': '',
                            'model': '',
                            'multiplier': '1x',
                        },
                        'is_enabled': True,
                    },
                ],
                'edges': [
                    {
                        'id': str(self.canvas.edges.get(edge_key='edge-a-b').id),
                        'canvas': str(self.canvas.id),
                        'edge_key': 'edge-a-b',
                        'source_node': str(self.node_a.id),
                        'target_node': str(self.node_b.id),
                        'source_handle': '',
                        'target_handle': '',
                        'metadata': {},
                        'is_enabled': True,
                    },
                    {
                        'id': str(self.canvas.edges.get(edge_key='edge-b-c').id),
                        'canvas': str(self.canvas.id),
                        'edge_key': 'edge-b-c',
                        'source_node': str(self.node_b.id),
                        'target_node': str(self.node_c.id),
                        'source_handle': '',
                        'target_handle': '',
                        'metadata': {},
                        'is_enabled': True,
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            WorkflowNode.objects.filter(
                canvas=self.canvas,
                id=new_child_id,
                node_key='text:split-child',
            ).exists()
        )

    def test_callback_completion_marks_downstream_nodes_stale_or_dirty(self):
        node_run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node_a,
            node_key='node_a',
            node_type='rewrite',
            status='waiting_callback',
            external_task_id='node-a-task',
        )
        response = self.client.post(
            reverse('workflow-callback-list'),
            {
                'canvas_id': str(self.canvas.id),
                'node_run_id': str(node_run.id),
                'provider': 'linknow',
                'event_type': 'task.completed',
                'idempotency_key': 'node-a-callback',
                'external_task_id': 'node-a-task',
                'status': 'completed',
                'payload': {'rewritten_text': '改写完成'},
                'normalized_output': {'rewritten_text': '改写完成'},
                'auto_apply': True,
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.node_a.refresh_from_db()
        self.node_b.refresh_from_db()
        self.node_c.refresh_from_db()
        self.assertEqual(self.node_a.status, 'completed')
        self.assertEqual(self.node_b.status, 'stale')
        self.assertEqual(self.node_c.status, 'dirty')
        events = self.client.get(f'/api/v1/workflows/canvases/{self.canvas.pk}/state/events/').json()['events']
        self.assertTrue(any(event['kind'] == 'execution_result' and event['change_id'] == str(node_run.pk)
                            and event['revision'] == self.canvas.edit_revision for event in events))


class WorkflowNodeExecutionAPITestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='execute-user', password='secret123')
        self.client.force_authenticate(self.user)
        from apps.models.models import ModelProvider
        for name, kind in [('test-model', 'llm'), ('story-model', 'llm'), ('asset-model', 'llm'), ('image-model', 'text2image')]:
            ModelProvider.objects.create(name=name, provider_type=kind, model_name=name,
                api_url='https://example.invalid', api_key='test-only')
        self.series = Series.objects.create(name='测试作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.canvas = WorkflowCanvas.objects.create(
            name='执行画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='rewrite_node',
            node_type='rewrite',
            title='改写',
            status='idle',
        )

    def post_execution(self, *args, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(*args, **kwargs)

    @patch('apps.workflows.tasks.execute_workflow_node_task.apply_async')
    def test_execute_enqueues_celery_task(self, mock_delay):
        mock_delay.return_value.id = 'celery-node-task-1'

        response = self.post_execution(
            reverse('workflow-node-execute', args=[self.node.id]),
            {
                'input_payload': {
                    'original_text': '原文',
                    'instruction': '改成更口语化',
                    'model': 'test-model',
                },
                'trigger_source': 'manual',
                'idempotency_key': 'node-run-1',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['status'], 'queued')
        self.assertEqual(response.data['external_task_id'], response.data['id'])
        self.node.refresh_from_db()
        self.assertEqual(self.node.status, 'queued')
        node_run = WorkflowNodeRun.objects.get(id=response.data['id'])
        self.assertEqual(node_run.status, 'queued')
        self.assertEqual(node_run.external_task_id, str(node_run.id))
        mock_delay.assert_called_once_with(args=[str(node_run.id)], task_id=str(node_run.id), retry=False)

    @patch('apps.workflows.tasks.execute_workflow_node_task.apply_async')
    def test_execute_allows_missing_original_text(self, mock_delay):
        mock_delay.return_value.id = 'celery-node-task-no-original'

        response = self.post_execution(
            reverse('workflow-node-execute', args=[self.node.id]),
            {
                'input_payload': {
                    'instruction': '直接给出改写建议',
                    'model': 'test-model',
                },
                'trigger_source': 'manual',
                'idempotency_key': 'node-run-no-original',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['status'], 'queued')
        node_run = WorkflowNodeRun.objects.get(id=response.data['id'])
        self.assertEqual(node_run.input_payload.get('instruction'), '直接给出改写建议')
        self.assertNotIn('original_text', node_run.input_payload)
        mock_delay.assert_called_once_with(args=[str(node_run.id)], task_id=str(node_run.id), retry=False)

    @patch('apps.workflows.views.AsyncResult')
    def test_stream_returns_terminal_event(self, mock_async_result):
        node_run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_key='rewrite_node',
            node_type='rewrite',
            status='completed',
            external_task_id='celery-node-task-2',
            normalized_output={'rewritten_text': '已完成'},
            output_payload={'choices': []},
        )
        mock_async_result.return_value.state = 'SUCCESS'

        response = self.client.get(reverse('workflow-node-run-stream', args=[node_run.id]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        chunks = list(response.streaming_content)
        payload_text = b''.join(chunks).decode('utf-8')
        self.assertIn('"type": "connected"', payload_text)
        self.assertIn('"type": "done"', payload_text)
        self.assertIn('"status": "completed"', payload_text)

    @patch('apps.workflows.views.AsyncResult')
    def test_stream_accepts_text_event_stream_header(self, mock_async_result):
        node_run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_key='rewrite_node',
            node_type='rewrite',
            status='completed',
            external_task_id='celery-node-task-3',
            normalized_output={'rewritten_text': '已完成'},
        )
        mock_async_result.return_value.state = 'SUCCESS'

        response = self.client.get(
            reverse('workflow-node-run-stream', args=[node_run.id]),
            HTTP_ACCEPT='text/event-stream',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch('apps.workflows.tasks.execute_workflow_node_task.apply_async')
    def test_execute_selection_enqueues_multiple_nodes(self, mock_delay):
        second_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='storyboard_node',
            node_type='storyboard',
            title='分镜',
            status='idle',
        )
        mock_delay.side_effect = [
            SimpleNamespace(id='celery-node-task-11'),
            SimpleNamespace(id='celery-node-task-12'),
        ]

        response = self.post_execution(
            reverse('workflow-canvas-execute-selection', args=[self.canvas.id]),
            {
                'nodes': [
                    {
                        'node_id': str(self.node.id),
                        'input_payload': {
                            'original_text': '原文',
                            'instruction': '改成更口语化',
                            'model': 'test-model',
                        },
                        'trigger_source': 'manual',
                        'idempotency_key': 'node-run-batch-1',
                    },
                    {
                        'node_id': str(second_node.id),
                        'input_payload': {
                            'raw_text': '故事文本',
                            'text': '故事文本',
                            'model': 'story-model',
                            'prompt_template_id': 'template-1',
                        },
                        'trigger_source': 'manual',
                        'idempotency_key': 'node-run-batch-2',
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['summary']['total_count'], 2)
        self.assertEqual(response.data['summary']['queued_count'], 2)
        self.assertEqual(response.data['summary']['failed_count'], 0)
        self.assertEqual(response.data['summary']['pending_count'], 0)
        self.assertEqual(len(response.data['runs']), 2)
        self.assertEqual({item['status'] for item in response.data['runs']}, {'queued'})
        self.assertEqual(mock_delay.call_count, 2)
        self.node.refresh_from_db()
        second_node.refresh_from_db()
        self.assertEqual(self.node.status, 'queued')
        self.assertEqual(second_node.status, 'queued')

    @patch('apps.workflows.tasks.execute_workflow_node_task.apply_async')
    def test_execute_selection_accepts_single_node_batch(self, mock_delay):
        mock_delay.return_value = SimpleNamespace(id='celery-node-task-single')

        response = self.post_execution(
            reverse('workflow-canvas-execute-selection', args=[self.canvas.id]),
            {
                'nodes': [
                    {
                        'node_id': str(self.node.id),
                        'input_payload': {
                            'original_text': '原文',
                            'instruction': '改成更口语化',
                            'model': 'test-model',
                        },
                        'trigger_source': 'manual',
                        'idempotency_key': 'node-run-single-batch',
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['summary']['total_count'], 1)
        self.assertEqual(response.data['summary']['queued_count'], 1)
        self.assertEqual(response.data['summary']['failed_count'], 0)
        self.assertEqual(response.data['summary']['pending_count'], 0)
        self.assertEqual(len(response.data['runs']), 1)
        self.assertEqual(response.data['runs'][0]['status'], 'queued')
        mock_delay.assert_called_once()

    @patch('apps.workflows.tasks.execute_workflow_node_task.apply_async')
    def test_execute_selection_accepts_asset_extraction_node(self, mock_delay):
        asset_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='asset_node',
            node_type='asset_extraction',
            title='资产抽取',
            status='idle',
        )
        mock_delay.return_value = SimpleNamespace(id='celery-node-task-asset')

        response = self.post_execution(
            reverse('workflow-canvas-execute-selection', args=[self.canvas.id]),
            {
                'nodes': [
                    {
                        'node_id': str(asset_node.id),
                        'input_payload': {
                            'raw_text': '故事文本',
                            'text': '故事文本',
                            'model': 'asset-model',
                            'prompt_template_id': 'template-asset-1',
                        },
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['summary']['queued_count'], 1)
        self.assertEqual(response.data['summary']['pending_count'], 0)
        asset_node.refresh_from_db()
        self.assertEqual(asset_node.status, 'queued')
        mock_delay.assert_called_once()

    @patch('apps.workflows.tasks.execute_workflow_node_task.apply_async')
    def test_execute_selection_accepts_dependent_nodes_in_dag_order(self, mock_delay):
        second_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='image_node',
            node_type='image_generation',
            title='图片',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='rewrite-to-image',
            source_node=self.node,
            target_node=second_node,
        )

        response = self.post_execution(
            reverse('workflow-canvas-execute-selection', args=[self.canvas.id]),
            {
                'nodes': [
                    {
                        'node_id': str(self.node.id),
                        'input_payload': {'original_text': '原文', 'instruction': '改写', 'model': 'test-model'},
                    },
                    {
                        'node_id': str(second_node.id),
                        'input_payload': {'prompt': '补充要求', 'model': 'image-model'},
                    },
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['summary']['total_count'], 2)
        self.assertEqual(response.data['summary']['queued_count'], 1)
        self.assertEqual(response.data['summary']['pending_count'], 1)
        self.assertEqual(response.data['summary']['failed_count'], 0)
        statuses = {item['node_key']: item['status'] for item in response.data['runs']}
        self.assertEqual(statuses['rewrite_node'], 'queued')
        self.assertEqual(statuses['image_node'], 'pending')
        mock_delay.assert_called_once()
        self.node.refresh_from_db()
        second_node.refresh_from_db()
        self.assertEqual(self.node.status, 'queued')
        self.assertEqual(second_node.status, 'idle')


class ExecuteRewriteNodeExecutorTestCase(APITestCase):
    @patch('apps.workflows.node_executors.execute_rewrite.requests.post')
    @patch('apps.workflows.node_executors.execute_rewrite._pick_provider')
    def test_execute_rewrite_allows_missing_original_text(self, mock_pick_provider, mock_post):
        mock_pick_provider.return_value = SimpleNamespace(
            model_name='provider-model',
            timeout=30,
            max_tokens=1024,
            api_key='secret',
            api_url='https://example.com/v1/chat/completions',
        )
        mock_post.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {
                'choices': [
                    {
                        'message': {
                            'content': '这是改写建议',
                        },
                    },
                ],
            },
        )

        result = execute_rewrite({
            'instruction': '直接给出改写建议',
            'model': 'rewrite-model',
        })

        self.assertEqual(result['normalized_output']['rewritten_text'], '这是改写建议')
        self.assertEqual(result['normalized_output']['original_text'], '')
        request_payload = mock_post.call_args.kwargs['json']
        user_message = request_payload['messages'][1]['content']
        self.assertIn('修改要求：\n直接给出改写建议', user_message)
        self.assertNotIn('原始内容：', user_message)

    @patch('apps.workflows.node_executors.execute_rewrite.requests.post')
    @patch('apps.workflows.node_executors.execute_rewrite._pick_provider')
    def test_execute_rewrite_uses_node_schema_system_prompt(self, mock_pick_provider, mock_post):
        mock_pick_provider.return_value = SimpleNamespace(
            model_name='provider-model',
            timeout=30,
            max_tokens=1024,
            api_key='secret',
            api_url='https://example.com/v1/chat/completions',
        )
        mock_post.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {
                'choices': [
                    {
                        'message': {
                            'content': '改写结果',
                        },
                    },
                ],
            },
        )

        execute_rewrite({
            'instruction': '改写',
            '__node_schema': {
                'system_prompt': '你是{{ role }}',
            },
            'role': '短剧编辑',
        })

        request_payload = mock_post.call_args.kwargs['json']
        self.assertEqual(request_payload['messages'][0]['content'], '你是短剧编辑')


class WorkflowImageInputRuntimeTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='image-input-user', password='secret123')
        self.series = Series.objects.create(name='图片输入作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.canvas = WorkflowCanvas.objects.create(
            name='图片输入画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )

    def test_prepare_payload_adds_completed_upstream_image_output(self):
        workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        image_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='image_node',
            node_type='image_generation',
            title='图片',
            status='completed',
        )
        video_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='video_node',
            node_type='video_generation',
            title='视频',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='image-to-video',
            source_node=image_node,
            target_node=video_node,
        )
        WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=image_node,
            node_key='image_node',
            node_type='image_generation',
            status='completed',
            normalized_output={
                'image_url': '/api/v1/content/storage/image/2026-06-05/upstream.png',
            },
        )
        video_run = WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=video_node,
            node_key='video_node',
            node_type='video_generation',
            status='pending',
            input_payload={'prompt': '生成视频', 'model': 'video-model'},
        )

        payload = prepare_node_run_input_payload(video_run)

        self.assertEqual(payload['image_url'], '/api/v1/content/storage/image/2026-06-05/upstream.png')
        self.assertEqual(payload['image_urls'], ['/api/v1/content/storage/image/2026-06-05/upstream.png'])

    def test_prepare_video_generation_payload_prefers_upstream_online_url(self):
        workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        image_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='image_node',
            node_type='image_generation',
            title='图片',
            status='completed',
        )
        video_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='video_node',
            node_type='video_generation',
            title='视频',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='image-to-video',
            source_node=image_node,
            target_node=video_node,
        )
        WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=image_node,
            node_key='image_node',
            node_type='image_generation',
            status='completed',
            normalized_output={
                'image_url': '/api/v1/content/storage/image/2026-06-05/local.png',
            },
            output_payload={
                'data': [
                    {
                        'url': '/api/v1/content/storage/image/2026-06-05/local.png',
                        'original_url': 'https://cdn.example.com/original.png',
                    }
                ],
            },
        )
        video_run = WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=video_node,
            node_key='video_node',
            node_type='video_generation',
            status='pending',
            input_payload={'prompt': '生成视频', 'model': 'video-model'},
        )

        payload = prepare_node_run_input_payload(video_run)

        self.assertEqual(payload['image_url'], 'https://cdn.example.com/original.png')
        self.assertEqual(payload['image_urls'], ['https://cdn.example.com/original.png'])

    def test_prepare_video_generation_payload_uses_upstream_text_as_prompt(self):
        workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        rewrite_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='rewrite_node',
            node_type='rewrite',
            title='文本',
            status='completed',
        )
        video_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='video_node',
            node_type='video_generation',
            title='视频',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='rewrite-to-video',
            source_node=rewrite_node,
            target_node=video_node,
        )
        WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=rewrite_node,
            node_key='rewrite_node',
            node_type='rewrite',
            status='completed',
            normalized_output={
                'rewritten_text': '上游文本节点输出的提示词',
                'prompt': '这条不应优先于 rewritten_text',
            },
        )
        video_run = WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=video_node,
            node_key='video_node',
            node_type='video_generation',
            status='pending',
            input_payload={'prompt': '', 'model': 'video-model'},
        )

        payload = prepare_node_run_input_payload(video_run)

        self.assertEqual(payload['prompt'], '上游文本节点输出的提示词')
        self.assertEqual(payload['text'], '上游文本节点输出的提示词')

    def test_prepare_video_generation_payload_keeps_explicit_prompt(self):
        workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        rewrite_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='rewrite_node',
            node_type='rewrite',
            title='文本',
            status='completed',
        )
        video_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='video_node',
            node_type='video_generation',
            title='视频',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='rewrite-to-video-keep',
            source_node=rewrite_node,
            target_node=video_node,
        )
        WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=rewrite_node,
            node_key='rewrite_node',
            node_type='rewrite',
            status='completed',
            normalized_output={
                'rewritten_text': '上游文本节点输出的提示词',
            },
        )
        video_run = WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=video_node,
            node_key='video_node',
            node_type='video_generation',
            status='pending',
            input_payload={'prompt': '手动填写的视频提示词', 'model': 'video-model'},
        )

        payload = prepare_node_run_input_payload(video_run)

        self.assertEqual(payload['prompt'], '手动填写的视频提示词')
        self.assertNotIn('text', payload)

    def test_prepare_image_generation_payload_prefers_upstream_online_url(self):
        workflow_run = WorkflowRun.objects.create(project=self.project, series=self.series, created_by=self.user)
        source_image_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='source_image_node',
            node_type='image_generation',
            title='上游图片',
            status='completed',
        )
        target_image_node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='target_image_node',
            node_type='image_generation',
            title='下游图片',
            status='idle',
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key='image-to-image',
            source_node=source_image_node,
            target_node=target_image_node,
        )
        WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=source_image_node,
            node_key='source_image_node',
            node_type='image_generation',
            status='completed',
            normalized_output={
                'image_url': '/api/v1/content/storage/image/2026-06-05/local.png',
            },
            output_payload={
                'data': [
                    {
                        'url': '/api/v1/content/storage/image/2026-06-05/local.png',
                        'original_url': 'https://cdn.example.com/original.png',
                    }
                ],
            },
        )
        target_run = WorkflowNodeRun.objects.create(
            workflow_run=workflow_run,
            canvas=self.canvas,
            node=target_image_node,
            node_key='target_image_node',
            node_type='image_generation',
            status='pending',
            input_payload={'prompt': '生成图片', 'model': 'image-model'},
        )

        payload = prepare_node_run_input_payload(target_run)

        self.assertEqual(payload['source_image_url'], 'https://cdn.example.com/original.png')
        self.assertEqual(payload['source_images'], ['https://cdn.example.com/original.png'])

    @patch('apps.workflows.node_executors.execute_image_generation.create_ai_client_for_user')
    @patch('apps.workflows.node_executors.execute_image_generation.ImageGenerationService.edit')
    @patch('apps.workflows.node_executors.execute_image_generation._pick_provider')
    def test_image_generation_converts_storage_reference_to_data_url(self, mock_pick_provider, mock_edit, mock_create_client):
        with tempfile.TemporaryDirectory() as storage_root:
            image_path = Path(storage_root) / 'image' / '2026-06-05' / 'source.png'
            image_path.parent.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(b'\x89PNG\r\n\x1a\nlocal-image')

            mock_pick_provider.return_value = SimpleNamespace(
                id=uuid.uuid4(),
                name='Image Edit Provider',
                provider_type='image_edit',
                get_provider_type_display=lambda: '图片编辑',
                model_name='image-edit-model',
                api_url='https://example.com/v1/images/edits',
                api_key='secret',
            )
            mock_create_client.return_value = SimpleNamespace()
            mock_edit.return_value = AIResponse(
                success=True,
                data=[{'url': '/api/v1/content/storage/image/2026-06-05/generated.png'}],
            )

            with override_settings(STORAGE_ROOT=Path(storage_root)):
                result = execute_image_generation({
                    'prompt': '基于参考图生成',
                    'model': 'image-edit-model',
                    'mode': 'img2img',
                    'source_image_url': '/api/v1/content/storage/image/2026-06-05/source.png',
                })

        request = mock_edit.call_args.args[1]
        self.assertTrue(request.source_images[0].startswith('data:image/png;base64,'))
        self.assertEqual(
            result['normalized_output']['source_image_url'],
            '/api/v1/content/storage/image/2026-06-05/source.png',
        )

    @patch('apps.workflows.node_executors.execute_video_generation.create_ai_client_for_user')
    @patch('apps.workflows.node_executors.execute_video_generation._pick_provider')
    def test_video_generation_converts_storage_image_to_base64(self, mock_pick_provider, mock_create_client):
        with tempfile.TemporaryDirectory() as storage_root:
            image_path = Path(storage_root) / 'image' / '2026-06-05' / 'source.png'
            image_path.parent.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(b'\x89PNG\r\n\x1a\nlocal-image')

            mock_pick_provider.return_value = SimpleNamespace(
                id=uuid.uuid4(),
                name='Video Provider',
                provider_type='image2video',
                get_provider_type_display=lambda: '图生视频',
                model_name='video-model',
                api_url='https://example.com/v1/videos',
                api_key='secret',
            )
            client = SimpleNamespace(
                _generate_video=lambda **kwargs: {
                    'success': True,
                    'data': [{'url': '/api/v1/content/storage/video/2026-06-05/generated.mp4'}],
                    'metadata': {'request_kwargs': kwargs},
                }
            )
            mock_create_client.return_value = client

            with override_settings(STORAGE_ROOT=Path(storage_root)):
                result = execute_video_generation({
                    'prompt': '生成视频',
                    'model': 'video-model',
                    'image_urls': ['/api/v1/content/storage/image/2026-06-05/source.png'],
                })

        request_kwargs = result['output_payload']['metadata']['request_kwargs']
        self.assertEqual(request_kwargs['image_mime_type'], 'image/png')
        self.assertEqual(len(request_kwargs['image_base64s']), 1)
        self.assertEqual(result['normalized_output']['image_urls'], ['/api/v1/content/storage/image/2026-06-05/source.png'])

    @patch('apps.workflows.node_executors.execute_video_generation.create_ai_client_for_user')
    @patch('apps.workflows.node_executors.execute_video_generation._pick_provider')
    def test_video_generation_prefers_upstream_text_over_default_prompt(self, mock_pick_provider, mock_create_client):
        mock_pick_provider.return_value = SimpleNamespace(
            id=uuid.uuid4(),
            name='Video Provider',
            provider_type='image2video',
            get_provider_type_display=lambda: '图生视频',
            model_name='video-model',
            api_url='https://example.com/v1/videos',
            api_key='secret',
        )
        captured_kwargs = {}

        def fake_generate_video(**kwargs):
            captured_kwargs.update(kwargs)
            return {
                'success': True,
                'data': [{'url': 'https://cdn.example.com/generated.mp4'}],
                'metadata': {},
            }

        mock_create_client.return_value = SimpleNamespace(_generate_video=fake_generate_video)

        result = execute_video_generation({
            'prompt': '生成视频',
            'text': '上游文本节点传来的真实提示词',
            'model': 'video-model',
            'image_urls': ['https://cdn.example.com/source.png'],
        })

        self.assertEqual(captured_kwargs['prompt'], '上游文本节点传来的真实提示词')
        self.assertEqual(result['normalized_output']['prompt'], '上游文本节点传来的真实提示词')

    @patch('apps.workflows.node_executors.execute_video_generation.create_ai_client_for_user')
    @patch('apps.workflows.node_executors.execute_video_generation._pick_provider')
    def test_ucloud_video_accepts_text_content_and_reports_delivered_resolution(self, mock_pick_provider, mock_create_client):
        mock_pick_provider.return_value = SimpleNamespace(
            id=uuid.uuid4(), name='优云智算 H3', provider_type='image2video',
            get_provider_type_display=lambda: '图生视频', model_name='MiniMax-H3',
            executor_class='core.ai_client.ucloud_h3_client.UCloudH3Client',
        )
        mock_create_client.return_value._generate_video.return_value = {
            'success': True,
            'data': [{'url': 'https://example.com/video.mp4', 'resolution': '768P'}],
            'metadata': {'task_id': 'task-1'},
        }
        content = [{'type': 'text', 'text': '海边日落'}]

        result = execute_video_generation({
            'model': 'MiniMax-H3', 'content': content, 'resolution': '4K',
            'use_context_ir': True,
        })

        kwargs = mock_create_client.return_value._generate_video.call_args.kwargs
        self.assertEqual(kwargs['content'], content)
        self.assertIs(kwargs['use_context_ir'], True)
        self.assertEqual(result['normalized_output']['resolution'], '768P')


class WorkflowNodeSchemaRuntimeTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='schema-runtime-user', password='secret123')
        self.series = Series.objects.create(name='结构作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.canvas = WorkflowCanvas.objects.create(
            name='结构画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.node_schema = WorkflowNodeSchema.objects.create(
            key='split_scene',
            name='拆场景',
            created_by=self.user,
            schema_config={
                'output_schema': {
                    'output_type': 'collection',
                    'items_path': 'items',
                    'source_text_path': 'source_text',
                    'summary_path': 'summary',
                },
                'materialization': {
                    'mode': 'per_item_subgraph',
                    'graph': {
                        'nodes': [
                            {
                                'node_key': 'scene:{{ index }}',
                                'node_type': 'rewrite',
                                'title': '{{ item.title }}',
                                'position_x': 480,
                                'position_y': '{{ index * 120 }}',
                                'config_data': {
                                    'instruction': '{{ item.prompt }}',
                                },
                            }
                        ],
                        'edges': [
                            {
                                'edge_key': 'edge:parent:{{ index }}',
                                'source_node': '$parent',
                                'target_node': 'scene:{{ index }}',
                            }
                        ],
                    },
                },
            },
        )
        self.node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='split_node',
            node_type='audio',
            title='拆分',
            config_data={'node_schema_key': self.node_schema.key},
        )
        self.node_run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_key=self.node.node_key,
            node_type=self.node.node_type,
            status='running',
            sequence=1,
        )

    def test_finalize_success_normalizes_schema_output_without_materializing_subgraph(self):
        finalize_success(
            str(self.node_run.id),
            output_payload={},
            normalized_output={
                'source_text': '全文',
                'summary': '摘要',
                'items': [
                    {
                        'title': '第一场',
                        'prompt': '扩写第一场',
                    }
                ],
            },
        )

        self.node_run.refresh_from_db()
        self.assertEqual(self.node_run.normalized_output['schema_output']['source_text'], '全文')
        self.assertEqual(self.node_run.normalized_output['schema_output']['summary'], '摘要')
        self.assertEqual(self.node_run.normalized_output['node_schema']['key'], 'split_scene')
        self.assertFalse(WorkflowNode.objects.filter(canvas=self.canvas, node_key='scene:1').exists())
        self.assertFalse(WorkflowEdge.objects.filter(canvas=self.canvas, edge_key='edge:parent:1').exists())
        self.assertFalse(WorkflowNodeRunEvent.objects.filter(
            node_run=self.node_run,
            event_type='schema_materialized',
        ).exists())


class WorkflowRuntimeEventAPITestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='runtime-event-user', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='测试作品', description='desc', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第1集',
            name='第1集',
            original_topic='原始文案',
        )
        initialize_project(self.project)
        self.canvas = WorkflowCanvas.objects.create(
            name='事件画板',
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='active',
        )
        self.workflow_run = WorkflowRun.objects.create(
            project=self.project,
            series=self.series,
            created_by=self.user,
            status='completed',
        )
        self.node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key='rewrite_node',
            node_type='rewrite',
            title='改写',
            status='completed',
        )
        self.node_run = WorkflowNodeRun.objects.create(
            workflow_run=self.workflow_run,
            canvas=self.canvas,
            node=self.node,
            node_key='rewrite_node',
            node_type='rewrite',
            status='completed',
            external_task_id='celery-node-task-rt-1',
        )
        self.event = WorkflowNodeRunEvent.objects.create(
            workflow_run=self.workflow_run,
            canvas=self.canvas,
            node=self.node,
            node_run=self.node_run,
            event_type='run_completed',
            payload={'task_id': 'celery-node-task-rt-1'},
        )

    def test_list_node_run_events(self):
        response = self.client.get(reverse('workflow-node-run-event-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        items = response.data.get('results', response.data)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['event_type'], 'run_completed')
        self.assertEqual(str(items[0]['node_run']), str(self.node_run.id))

    def test_workflow_run_stream_returns_event_and_terminal_message(self):
        response = self.client.get(
            reverse('workflow-run-stream', args=[self.workflow_run.id]),
            HTTP_ACCEPT='text/event-stream',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        payload_text = b''.join(response.streaming_content).decode('utf-8')
        self.assertIn('"type": "connected"', payload_text)
        self.assertIn('"type": "run_completed"', payload_text)
        self.assertIn('"type": "pipeline_done"', payload_text)
        self.assertIn(str(self.workflow_run.id), payload_text)

    def test_canvas_stream_returns_event_and_terminal_message(self):
        response = self.client.get(
            reverse('workflow-canvas-stream', args=[self.canvas.id]),
            HTTP_ACCEPT='text/event-stream',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        payload_text = b''.join(response.streaming_content).decode('utf-8')
        self.assertIn('"type": "connected"', payload_text)
        self.assertIn('"type": "run_completed"', payload_text)
        self.assertIn('"type": "pipeline_done"', payload_text)
        self.assertIn(str(self.canvas.id), payload_text)
