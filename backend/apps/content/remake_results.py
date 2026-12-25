"""Generated remake results use the same project lock and media history as UI generation."""
import uuid

from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.projects.storyboard_state import record_generated_media, snapshot, save_camera_movement
from apps.projects.models import Project
from .models import GeneratedImage, GeneratedVideo, Storyboard


def assert_storyboards(project, rows):
    current = {r['id']: r for r in snapshot(project)['document']['storyboards']}
    if any(current.get(r['id']) != r for r in rows):
        raise ValidationError('复刻分镜已被编辑，请保留已有生成结果并重新核对后创建新任务。')


def save_result(run, row, entry, provider, kind, image_id=None, movement=''):
    with transaction.atomic():
        project = Project.objects.select_for_update().get(pk=run.job.project_id)
        assert_storyboards(project, run.snapshot['storyboards'])
        storyboard = Storyboard.objects.get(pk=row['id'], project=project)
        identity = uuid.uuid5(run.pk, kind + ':' + row['id'])
        metadata = {'remake_run_id': str(run.pk), 'silent': True}
        url = f'/api/v1/projects/projects/{project.pk}/video-analyses/{run.job_id}/runs/{run.pk}/media/{entry["file"]}/'
        with record_generated_media(project, 'remake_' + kind, {'run_id': str(run.pk), 'id': str(identity)}):
            if kind == 'image':
                GeneratedImage.objects.get_or_create(pk=identity, defaults={'storyboard': storyboard,
                    'image_url': url, 'status': 'completed', 'model_provider': provider,
                    'generation_params': metadata, 'width': entry['width'], 'height': entry['height']})
            else:
                camera = getattr(storyboard, 'camera_movement', None)
                if camera is None:
                    camera = save_camera_movement(storyboard, {'movement_params': {'description': movement},
                        'prompt_used': movement, 'generation_metadata': metadata})
                GeneratedVideo.objects.get_or_create(pk=identity, defaults={'storyboard': storyboard,
                    'image_id': image_id, 'camera_movement': camera, 'model_provider': provider,
                    'video_url': url, 'status': 'completed', 'duration': entry['duration'],
                    'width': entry['width'], 'height': entry['height'], 'generation_params': metadata})
        return str(identity)
