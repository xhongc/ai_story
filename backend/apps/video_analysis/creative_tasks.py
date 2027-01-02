import copy
import uuid

from celery import shared_task
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.content.remake_results import assert_storyboards, save_result
from apps.models.audit import audit_context
from apps.models.models import ModelProvider
from apps.models.token_utils import create_ai_client_for_user
from apps.projects.storyboard_state import owned_project
from apps.workflows.node_executors.response_helpers import extract_image_url, extract_video_url, normalize_video_result
from core.ai_client.image_service import ImageGenerationService
from core.ai_client.schemas import Text2ImageRequest
from . import characters, creative, media, remake_media, services
from .models import VideoCreativeRun
from .tasks import safe_error


class Cancelled(Exception):
    pass


def checkpoint(run, **updates):
    from apps.projects.models import Project
    latest = VideoCreativeRun.objects.get(pk=run.pk)
    if latest.cancel_requested or latest.status != 'running' or latest.run_token != run.run_token:
        raise Cancelled()
    project = Project.objects.filter(pk=run.job.project_id, user_id=run.snapshot.get('actor_id'), user__is_active=True).first()
    if project is None:
        raise Cancelled()
    if run.kind == 'remake':
        if project.status == 'paused' or project.pause_requested_at:
            raise Cancelled()
        assert_storyboards(run.job.project, run.snapshot['storyboards'])
    if updates:
        for key, value in updates.items():
            setattr(run, key, value)
        updates['updated_at'] = timezone.now()
    else:
        updates = {'updated_at': timezone.now()}
    if not VideoCreativeRun.objects.filter(pk=run.pk, run_token=run.run_token, status='running', cancel_requested=False).update(**updates):
        raise Cancelled()


def image_generation(provider, user, prompt, references, ratio):
    result = ImageGenerationService.generate(provider, Text2ImageRequest(
        prompt=prompt, reference_images=references, aspect_ratio=ratio, sample_count=1,
        width=720 if ratio == '9:16' else 1280, height=1280 if ratio == '9:16' else 720),
        client=create_ai_client_for_user(provider, user=user))
    if not result.success:
        raise ValidationError('图片生成失败；请在模型调用记录中核对供应商结果。')
    url = extract_image_url({'data': result.data})
    if not url:
        raise ValidationError('模型未返回图片。')
    return url


def invoke(run, key, callback):
    """Write intent before a paid call. Worker loss cannot silently submit it twice."""
    if key in run.progress.setdefault('provider_outputs', {}):
        return run.progress['provider_outputs'][key]
    if run.progress.get('inflight'):
        raise ValidationError('前次生成结果尚不确定，请先核对供应商任务。')
    checkpoint(run)
    run.progress['inflight'] = key
    checkpoint(run, progress=run.progress)
    with audit_context(project_id=str(run.job.project_id), user_id=run.job.project.user_id,
                       source='video_remake', stage_type=key.split(':')[0],
                       remake_run_id=str(run.pk), generation_key=key):
        url = callback()
    # Store the supplier response even if cancellation arrived during the call.
    # The next checkpoint stops further generation; this output remains resumable.
    run.progress['provider_outputs'][key] = url
    run.progress.pop('inflight', None)
    VideoCreativeRun.objects.filter(pk=run.pk, run_token=run.run_token, status='running').update(progress=run.progress, updated_at=timezone.now())
    checkpoint(run)
    return url


def remake(run):
    from PIL import Image

    snapshot = run.snapshot
    image_provider = ModelProvider.objects.get(pk=snapshot['image_provider_id'], is_active=True)
    video_provider = ModelProvider.objects.get(pk=snapshot['video_provider_id'], is_active=True)
    if (media.provider_snapshot(image_provider) != snapshot['image_model']
            or media.provider_snapshot(video_provider) != snapshot['video_model']
            or video_provider.executor_class != creative.SILENT_VIDEO_EXECUTOR):
        raise ValidationError('模型配置已变化，请核对后创建新任务。')
    user, ratio = run.job.project.user, snapshot['aspect_ratio']
    outputs = run.progress.setdefault('outputs', {})
    canonical = snapshot['characters']['characters']
    for role in canonical:
        key = 'character:' + role['id']
        checkpoint(run, phase='character_images')
        if key in outputs:
            continue
        prompt = ('创建一个角色的标准参考图，清晰展示稳定外观与服饰，单一主体，无文字。\n'
                  + (role['replacement_description'] or role['description']) + '\n风格：' + snapshot['style'])
        linked = snapshot.get('character_assets', {}).get(role['id'])
        if linked:
            from apps.workflows.state_service import fingerprint
            url = characters.asset_reference(characters.bound_asset(run.job, linked['asset_id']))
            if fingerprint(url) != linked['version']:
                raise ValidationError('关联的角色资产已修改，请重新核对后生成。')
        else:
            url = invoke(run, key, lambda: image_generation(image_provider, user, prompt, [], ratio))
        path = remake_media.image_file(run, url, 'character-' + role['id'])
        outputs[key] = {'file': path.name}
        checkpoint(run, progress=run.progress)
    shots = {s['id']: s for s in snapshot['shots']}
    for row, shot_id in zip(snapshot['storyboards'], snapshot['shot_ids']):
        checkpoint(run, phase='shot_images')
        shot = shots[shot_id]
        image_key, video_key = 'image:' + row['id'], 'video:' + row['id']
        roles = [c for c in canonical if shot_id in c['shot_ids']]
        rules = '\n'.join(f'{c["name"]}：{c["replacement_description"] or c["description"]}' for c in roles)
        prompt = (row['image_prompt'] + '\n统一角色约束（优先于原始外观描述）：\n' + rules
                  + '\n参考图按角色顺序对应，严格保持角色身份与服饰。\n整体风格：' + snapshot['style'])
        if image_key not in outputs:
            refs = [remake_media.data_uri(remake_media.directory(run) / outputs['character:' + c['id']]['file']) for c in roles]
            url = invoke(run, image_key, lambda: image_generation(image_provider, user, prompt, refs, ratio))
            path = remake_media.image_file(run, url, 'image-' + row['id'])
            with Image.open(path) as image:
                entry = {'file': path.name, 'width': image.width, 'height': image.height}
            checkpoint(run)
            entry['record_id'] = save_result(run, row, entry, image_provider, 'image')
            outputs[image_key] = entry
            checkpoint(run, progress=run.progress)
        if video_key not in outputs:
            checkpoint(run, phase='shot_videos')
            image_uri = remake_media.data_uri(remake_media.directory(run) / outputs[image_key]['file'])
            movement = '\n'.join(str((shot.get('analysis') or {}).get(k) or '') for k in ('action', 'camera_movement')).strip()
            def generate():
                client = create_ai_client_for_user(video_provider, user=user)
                result = normalize_video_result(client._generate_video(
                    prompt=prompt + '\n动作与运镜：' + movement + '\n仅生成无声画面，不生成音乐、语音或音效。',
                    model=video_provider.model_name, image_uri=image_uri,
                    duration_seconds=snapshot['clip_duration_seconds'], aspect_ratio=ratio,
                    generate_audio=False, sample_count=1, max_wait_time=600, poll_interval=5))
                if not result['success']:
                    raise ValidationError('视频生成失败或结果尚不确定，请核对模型调用记录。')
                return extract_video_url(result)
            url = invoke(run, video_key, generate)
            path, facts = remake_media.video_file(run, url, 'video-' + row['id'])
            entry = {'file': path.name, **facts}
            checkpoint(run)
            entry['record_id'] = save_result(run, row, entry, video_provider, 'video',
                image_id=outputs[image_key]['record_id'], movement=movement)
            outputs[video_key] = entry
            checkpoint(run, progress=run.progress)
    checkpoint(run, phase='rendering')
    run.progress['film'] = remake_media.render(run, lambda: checkpoint(run))
    checkpoint(run, progress=run.progress, phase='rendered')


@shared_task(soft_time_limit=21540, time_limit=21600, ignore_result=True)
def execute_creative(run_id):
    with transaction.atomic():
        run = VideoCreativeRun.objects.select_for_update().get(pk=run_id)
        if run.status != 'queued':
            return
        run.status = 'running'
        run.run_token = uuid.uuid4()
        run.save(update_fields=['status', 'run_token', 'updated_at'])
    try:
        checkpoint(run)
        media.verify_source(run.job)
        if run.kind == 'characters':
            if media.provider_snapshot(run.job.provider) != run.snapshot['model']:
                raise ValidationError('视觉模型配置已变化。')
            result = characters.infer(run.job, lambda: checkpoint(run, phase='characters'))
            with transaction.atomic():
                owned_project(run.job.project.user, run.job.project_id)
                job = services.owned_job(run.job.project.user, run.job.project_id, run.job_id, lock=True)
                checkpoint(run)
                if services.revision(job) != run.snapshot['analysis_revision']:
                    raise ValidationError('分析或角色已被修改，未覆盖当前角色状态。')
                run.progress['previous_characters'] = copy.deepcopy(job.characters)
                job.characters = result
                job.save(update_fields=['characters', 'updated_at'])
                run.progress['character_count'] = len(result['characters'])
                checkpoint(run, progress=run.progress)
        else:
            remake(run)
        with transaction.atomic():
            current = VideoCreativeRun.objects.select_for_update().get(pk=run.pk)
            if current.run_token == run.run_token and current.status == 'running':
                current.status = 'cancelled' if current.cancel_requested else 'completed'
                current.error = ''
                current.save(update_fields=['status', 'error', 'updated_at'])
    except Cancelled:
        VideoCreativeRun.objects.filter(pk=run.pk, run_token=run.run_token, status='running').update(status='cancelled', updated_at=timezone.now())
    except Exception as exc:
        # Do not expose upstream URLs/bodies/credentials. No automatic paid retry.
        status = 'needs_review' if run.progress.get('inflight') else 'failed'
        VideoCreativeRun.objects.filter(pk=run.pk, run_token=run.run_token, status='running').update(
            status=status, error=safe_error(exc), updated_at=timezone.now())
