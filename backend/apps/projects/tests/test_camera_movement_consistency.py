from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.content.models import CameraMovement, GeneratedImage, GeneratedVideo, Storyboard
from apps.content.processors.image2video_stage import Image2VideoStageProcessor
from apps.content.processors.llm_stage import LLMStageProcessor
from apps.content.processors.text2image_stage import Text2ImageStageProcessor
from apps.projects.models import Project, Series, StoryboardEvent
from apps.projects.storyboard_state import snapshot
from apps.workflows.models import WorkflowCanvas, WorkflowNodeRun
from apps.workflows.services import apply_workflow_node_result


User = get_user_model()


class CameraMovementConsistencyTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='camera-user', password='secret123')
        self.client.force_authenticate(self.user)
        self.series = Series.objects.create(name='测试作品', description='测试', user=self.user)
        self.project = Project.objects.create(
            user=self.user,
            series=self.series,
            episode_number=1,
            sort_order=1,
            episode_title='第一集',
            name='第1集',
            original_topic='测试文案',
        )
        self.storyboard = Storyboard.objects.create(
            project=self.project,
            sequence_number=1,
            scene_description='主角走进房间',
            narration_text='主角进入房间',
            image_prompt='电影感室内场景',
        )

    def test_update_camera_movement_response_returns_description_only(self):
        camera = CameraMovement.objects.create(
            storyboard=self.storyboard,
            movement_type='zoom_in',
            movement_params={'description': '旧描述'},
        )

        response = self.client.patch(
            reverse('project-update-camera-movement', args=[self.project.id]),
            {
                'camera_id': str(camera.id),
                'movement_params': {'description': '新的运镜描述'},
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data['camera_movement']['movement_params'],
            {'description': '新的运镜描述'},
        )

        camera.refresh_from_db()
        self.assertEqual(camera.movement_params, {'description': '新的运镜描述'})

        event = StoryboardEvent.objects.get(project=self.project)
        self.assertNotEqual(event.change.base_revision, event.change.revision)
        self.assertEqual(event.change.revision, snapshot(self.project)['revision'])
        repeated = self.client.patch(
            reverse('project-update-camera-movement', args=[self.project.id]),
            {'camera_id': str(camera.id), 'movement_params': camera.movement_params},
            format='json',
        )
        self.assertEqual(repeated.json(), response.json())
        self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 1)

    def test_generated_camera_publishes_version_and_rolls_back_on_event_failure(self):
        processor = LLMStageProcessor('camera_movement')
        with patch.object(processor, '_get_current_provider', return_value=None):
            processor._save_result(self.project, None, 'Pan left', '', {'index': 1})
            event = StoryboardEvent.objects.get(project=self.project)
            self.assertEqual(event.change.revision, snapshot(self.project)['revision'])
            processor._save_result(self.project, None, 'Pan left', '', {'index': 1})
            self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 1)
            with patch.object(StoryboardEvent.objects, 'create', side_effect=DatabaseError('fixture')):
                with self.assertRaises(DatabaseError):
                    processor._save_result(self.project, None, 'Pan right', '', {'index': 1})
        self.assertEqual(CameraMovement.objects.get(storyboard=self.storyboard).movement_params,
                         {'description': 'Pan left'})
        self.assertEqual(snapshot(self.project)['revision'], event.change.revision)

    def test_workflow_camera_apply_publishes_version_and_reuses_camera(self):
        canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Camera')
        item = {'sequence_number': 1, 'movement_params': {'description': 'Pan left'}}
        run = WorkflowNodeRun.objects.create(
            canvas=canvas, node_key='camera', node_type='camera_movement', status='completed',
            normalized_output={'storyboards': [item]},
        )
        result = apply_workflow_node_result(run)
        event = StoryboardEvent.objects.get(project=self.project)
        self.assertEqual(event.change.revision, snapshot(self.project)['revision'])
        self.assertEqual(apply_workflow_node_result(run), result)
        self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 1)
        item['movement_params'] = {'description': 'Pan right'}
        run.save(update_fields=['normalized_output'])
        with patch.object(StoryboardEvent.objects, 'create', side_effect=DatabaseError('fixture')):
            with self.assertRaises(DatabaseError):
                apply_workflow_node_result(run)
        self.assertEqual(CameraMovement.objects.get(storyboard=self.storyboard).movement_params,
                         {'description': 'Pan left'})
        self.assertEqual(snapshot(self.project)['revision'], event.change.revision)

    def test_build_camera_movement_description_uses_description_only(self):
        CameraMovement.objects.create(
            storyboard=self.storyboard,
            movement_type='zoom_in',
            movement_params={'description': '镜头缓慢推近，保持主体居中'},
        )

        processor = Image2VideoStageProcessor()

        self.assertEqual(
            processor._build_camera_movement_description(self.project, 1),
            '镜头缓慢推近，保持主体居中',
        )

    def test_background_image_batch_rolls_back_with_storyboard_event(self):
        processor = Text2ImageStageProcessor()
        scene = {'scene_number': 1}
        results = [{'url': 'https://example.com/1.png'}, {'url': 'https://example.com/2.png'}]
        before = snapshot(self.project)
        with patch.object(processor, '_get_text2image_provider', return_value=None):
            with patch.object(StoryboardEvent.objects, 'create', side_effect=DatabaseError('fixture')):
                with self.assertRaises(DatabaseError):
                    processor._save_result(self.project, None, scene, results)
            self.assertFalse(GeneratedImage.objects.filter(storyboard=self.storyboard).exists())
            self.assertEqual(snapshot(self.project), before)
            processor._save_result(self.project, None, scene, results)

        event = StoryboardEvent.objects.get(project=self.project)
        self.assertEqual(event.change.base_revision, before['revision'])
        self.assertEqual(event.change.revision, snapshot(self.project)['revision'])
        self.assertEqual(GeneratedImage.objects.filter(storyboard=self.storyboard).count(), 2)
        second_revision = snapshot(self.project)['revision']
        with patch.object(processor, '_get_text2image_provider', return_value=None):
            processor._save_result(self.project, None, scene, [{'url': 'https://example.com/3.png'}])
        self.assertNotEqual(snapshot(self.project)['revision'], second_revision)

    def test_background_video_batch_publishes_and_rolls_back_atomically(self):
        from apps.projects.storyboard_state import record_generated_media

        image = GeneratedImage.objects.create(
            storyboard=self.storyboard, image_url='https://example.com/source.png', status='completed',
        )
        camera = CameraMovement.objects.create(
            storyboard=self.storyboard, movement_params={'description': 'steady'},
        )
        before = snapshot(self.project)
        with patch.object(StoryboardEvent.objects, 'create', side_effect=DatabaseError('fixture')):
            with self.assertRaises(DatabaseError):
                with record_generated_media(self.project, 'video', [{'url': 'https://example.com/out.mp4'}]):
                    GeneratedVideo.objects.create(
                        storyboard=self.storyboard, image=image, camera_movement=camera,
                        video_url='https://example.com/out.mp4', status='completed',
                    )
        self.assertFalse(GeneratedVideo.objects.filter(storyboard=self.storyboard).exists())
        self.assertEqual(snapshot(self.project), before)
        with record_generated_media(self.project, 'video', [{'url': 'https://example.com/out.mp4'}]):
            GeneratedVideo.objects.create(
                storyboard=self.storyboard, image=image, camera_movement=camera,
                video_url='https://example.com/out.mp4', status='completed',
            )
        event = StoryboardEvent.objects.get(project=self.project)
        self.assertEqual(event.change.base_revision, before['revision'])
        self.assertEqual(event.change.revision, snapshot(self.project)['revision'])
