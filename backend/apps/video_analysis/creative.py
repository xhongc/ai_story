"""Durable commands, distinct from editable analysis/role state."""
import copy
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.models.capabilities import supports
from apps.models.models import ModelProvider
from apps.projects.storyboard_state import owned_project, read_storyboards
from apps.workflows.state_service import StateConflict, fingerprint
from . import characters, media, services
from .models import VideoCreativeRun

SILENT_VIDEO_EXECUTOR = 'core.ai_client.volcengine_image2video_client.VolcengineImage2VideoClient'
ACTIVE = ['queued', 'running']


def present(run):
    progress = {k: v for k, v in run.progress.items() if k not in ('provider_outputs', 'previous_characters')}
    return {'id': str(run.pk), 'kind': run.kind, 'status': run.status, 'phase': run.phase,
            'progress': progress, 'error': run.error, 'cancel_requested': run.cancel_requested,
            'updated_at': run.updated_at.isoformat()}


def owned_run(user, project_id, job_id, run_id):
    return get_object_or_404(VideoCreativeRun, pk=run_id, job_id=job_id,
                            job__project_id=project_id, job__project__user=user)


def dispatch(run_id):
    from .creative_tasks import execute_creative
    try:
        execute_creative.apply_async(args=[str(run_id)], queue='video_analysis')
    except Exception:
        VideoCreativeRun.objects.filter(pk=run_id, status='queued').update(
            status='failed', error='未能送达队列，请启动视频分析 worker 后重试。', updated_at=timezone.now())


def submit(user, project_id, job_id, kind, payload):
    if kind not in ('characters', 'remake'):
        raise ValidationError('不支持的任务类型。')
    with transaction.atomic():
        project = owned_project(user, project_id)
        job = services.owned_job(user, project_id, job_id, lock=True)
        identity = services.request_uuid(payload.get('request_id'))
        digest = fingerprint({'kind': kind, 'payload': payload})
        previous = job.creative_runs.filter(request_id=identity).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('request_id 已用于其他任务。')
            return present(previous)
        if payload.get('base_revision') != services.revision(job):
            raise StateConflict('分析或角色状态已变化，请重新读取并核对。')
        if job.status not in ('completed', 'partial') or VideoCreativeRun.objects.filter(
                job__project=project, status__in=ACTIVE).exists():
            raise StateConflict('分析尚未完成或项目已有创作任务正在执行。')
        media.verify_source(job)
        snapshot = {'analysis_revision': services.revision(job), 'model': media.provider_snapshot(job.provider), 'actor_id': user.pk}
        if kind == 'remake':
            if payload.get('confirm_generation') is not True:
                raise ValidationError('整片复刻会调用图片及视频模型，请明确确认生成。')
            from apps.projects.models import ProjectStage
            from apps.workflows.models import WorkflowNodeRun
            if (ProjectStage.objects.filter(project=project, status='processing').exists()
                    or WorkflowNodeRun.objects.filter(canvas__project=project,
                        status__in=['pending', 'queued', 'running', 'waiting_callback']).exists()):
                raise StateConflict('项目有其他生成任务，请完成或停止后再复刻。')
            if project.status == 'paused' or project.pause_requested_at:
                raise StateConflict('项目已暂停，请恢复后再开始整片复刻。')
            if not job.characters or not characters.validate(job, job.characters)['reviewed']:
                raise ValidationError('请先核对并保存角色归一结果；无角色视频也需要确认。')
            if any(not c['confirmed'] for c in job.characters['characters']):
                raise ValidationError('请确认每个角色候选，或合并/移除不确定候选。')
            if not job.shots or any(s['status'] != 'completed' for s in job.shots):
                raise ValidationError('整片复刻需要全部镜头完成解读。')
            services.validate_document(job, job.candidate)
            if sum(r['duration_seconds'] for r in job.candidate['shots']) > 600:
                raise ValidationError('整片计划时长不能超过 600 秒。')
            if any(not r['selected'] for r in job.candidate['shots']):
                raise ValidationError('整片复刻需要选择全部镜头。')
            image_provider = get_object_or_404(ModelProvider, pk=services.request_uuid(payload.get('image_provider_id')),
                                              is_active=True, provider_type='text2image')
            video_provider = get_object_or_404(ModelProvider, pk=services.request_uuid(payload.get('video_provider_id')),
                                              is_active=True, provider_type='image2video')
            if not supports(image_provider, 'image_generation', 'reference_image_generation'):
                raise ValidationError('图片模型必须明确支持 reference_images，以复用角色参考图。')
            if video_provider.executor_class != SILENT_VIDEO_EXECUTOR:
                raise ValidationError('当前整片复刻仅支持可明确关闭音轨的火山方舟视频执行器。')
            duration = payload.get('clip_duration_seconds', 5)
            config = video_provider.extra_config if isinstance(video_provider.extra_config, dict) else {}
            allowed = config.get('supported_durations', [])
            if not isinstance(allowed, list) or type(duration) is not int or not 1 <= duration <= 30 or duration not in allowed:
                raise ValidationError('请在视频模型 supported_durations 中配置可用时长，并选择其中一种。')
            style = payload.get('style', '')
            if not isinstance(style, str) or len(style) > 5000:
                raise ValidationError('风格描述最多 5000 字。')
            media.executable('ffmpeg')
            media.executable('ffprobe')
            # Append through the same service; reuse existing imported rows only
            # after checking their current project revision explicitly.
            state = read_storyboards(user, project_id)
            if state['revision'] != payload.get('storyboard_revision'):
                raise StateConflict('项目分镜已变化，请重新读取并核对。')
            imported = {str(x.shot_id): str(x.storyboard_id) for x in job.imported_shots.all()}
            missing = [r['id'] for r in job.candidate['shots'] if r['id'] not in imported]
            if missing:
                document = copy.deepcopy(job.candidate)
                for row in document['shots']:
                    row['selected'] = row['id'] in missing
                services.import_candidate(user, project_id, job_id, {
                    'schema_version': 1, 'request_id': str(uuid.uuid5(identity, 'import')),
                    'analysis_revision': services.revision(job), 'base_revision': state['revision'], 'document': document,
                })
                imported = {str(x.shot_id): str(x.storyboard_id) for x in job.imported_shots.all()}
                state = read_storyboards(user, project_id)
            ids = [imported[r['id']] for r in job.candidate['shots']]
            by_id = {r['id']: r for r in state['document']['storyboards']}
            if sum(by_id[sid]['duration_seconds'] for sid in ids) > 600:
                raise ValidationError('正式分镜的整片计划时长不能超过 600 秒。')
            # Model prompts are frozen task inputs; existing formal storyboard
            # text remains the user's authoritative content.
            snapshot.update({'characters': job.characters, 'shots': job.shots,
                'storyboards': [by_id[sid] for sid in ids], 'shot_ids': [r['id'] for r in job.candidate['shots']],
                'image_provider_id': str(image_provider.pk), 'video_provider_id': str(video_provider.pk),
                'image_model': media.provider_snapshot(image_provider), 'video_model': media.provider_snapshot(video_provider),
                'clip_duration_seconds': duration, 'style': style, 'silent': True,
                'aspect_ratio': '9:16' if job.facts.get('height', 0) > job.facts.get('width', 0) else '16:9'})
            snapshot['character_assets'] = {}
            for role in job.characters['characters']:
                if role.get('asset_id'):
                    reference = characters.asset_reference(characters.bound_asset(job, role['asset_id']))
                    snapshot['character_assets'][role['id']] = {
                        'asset_id': role['asset_id'], 'version': fingerprint(reference)}
        run = VideoCreativeRun.objects.create(job=job, request_id=identity, kind=kind, fingerprint=digest, snapshot=snapshot)
        transaction.on_commit(lambda: dispatch(run.pk))
        return present(run)


def control(user, project_id, job_id, run_id, action):
    with transaction.atomic():
        owned_project(user, project_id)
        run = owned_run(user, project_id, job_id, run_id)
        run = VideoCreativeRun.objects.select_for_update().get(pk=run.pk)
        if action == 'cancel':
            run.cancel_requested = True
            if run.status == 'queued':
                run.status = 'cancelled'
            run.save(update_fields=['cancel_requested', 'status', 'updated_at'])
        elif action == 'resume':
            if run.status not in ('failed', 'cancelled') or run.progress.get('inflight'):
                raise StateConflict('请求结果尚不确定或任务尚未结束，不能自动重试模型调用。')
            if VideoCreativeRun.objects.filter(job__project_id=project_id, status__in=ACTIVE).exclude(pk=run.pk).exists():
                raise StateConflict('项目已有任务正在执行。')
            run.status, run.cancel_requested, run.error, run.run_token = 'queued', False, '', None
            run.save(update_fields=['status', 'cancel_requested', 'error', 'run_token', 'updated_at'])
            transaction.on_commit(lambda: dispatch(run.pk))
        elif action == 'recover':
            from datetime import timedelta
            if run.status not in ACTIVE or run.updated_at > timezone.now() - timedelta(minutes=30):
                raise StateConflict('任务仍可能正在执行，请等待超过 30 分钟无进度后核对。')
            run.cancel_requested = True
            run.status = 'needs_review' if run.progress.get('inflight') else 'cancelled'
            run.error = '任务长时间无进度，已阻止旧任务继续；存在未确认的模型请求时请核对供应商记录。'
            run.save(update_fields=['status', 'cancel_requested', 'error', 'updated_at'])
        else:
            raise ValidationError('无效操作。')
        return present(run)
