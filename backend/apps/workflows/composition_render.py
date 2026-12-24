"""Build a versioned input for the background composition renderer."""
import json
import math
import os
import shutil
import subprocess
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.http import Http404
from rest_framework.exceptions import ValidationError

from apps.agent.models import WorkspaceSession
from apps.agent.services import workspace
from .composition_service import validate_document
from .models import CompositionRender, WorkflowCanvas, WorkflowComposition
from .production_continuity import workspace_assets
from .state_service import StateConflict, fingerprint

RENDER_LEASE = timedelta(minutes=20)


def render_receipt(job):
    result = job.result
    if job.status == 'completed':
        result = {**result, 'workspace_id': str(job.workspace_id)}
    return {'id': str(job.pk), 'status': job.status, 'result': result}


@transaction.atomic
def submit_render(user, canvas_id, payload, *, check_authorization=None):
    from .tasks import execute_composition_render

    required = {'request_id', 'workspace_id', 'base_revision', 'format'}
    if not required <= payload.keys() or payload.keys() - (required | {'requirements'}):
        raise ValidationError('成片渲染请求字段无效。')
    requirements = payload.get('requirements', {})
    if not isinstance(requirements, dict) or requirements.keys() - {
        'duration_seconds', 'width', 'height', 'require_audio',
    }:
        raise ValidationError('交付规格字段无效。')
    for key, value in requirements.items():
        if key == 'require_audio':
            valid = type(value) is bool
        elif key == 'duration_seconds':
            valid = type(value) in (int, float) and 0 < value <= 600
        else:
            valid = type(value) is int and 1 <= value <= 8192
        if not valid:
            raise ValidationError({key: '交付规格值无效。'})
    try:
        request_id = UUID(str(payload['request_id']))
        workspace_id = UUID(str(payload['workspace_id']))
    except ValueError as exc:
        raise ValidationError('请求和工作区 ID 必须是 UUID。') from exc
    if payload['format'] not in ('mp4', 'webm') or type(payload['base_revision']) is not int:
        raise ValidationError('成片格式或剪辑版本无效。')
    canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=canvas_id,
                               created_by=user, project__user=user)
    if check_authorization:
        check_authorization()
    destination = get_object_or_404(WorkspaceSession, pk=workspace_id, user=user, project_id=canvas.project_id)
    intent = {'base_revision': payload['base_revision'], 'format': payload['format'],
              'workspace_id': str(destination.pk)}
    if requirements:
        intent['requirements'] = requirements
    job = CompositionRender.objects.filter(canvas=canvas, request_id=request_id).first()
    if job:
        if job.intent != intent:
            raise StateConflict('request_id 已用于不同的成片渲染请求。')
    else:
        snapshot = read_render_snapshot(user, canvas.pk, intent['base_revision'])
        job = CompositionRender.objects.create(canvas=canvas, workspace=destination, request_id=request_id,
                                               intent=intent, snapshot=snapshot)
    if job.status == 'queued':
        transaction.on_commit(lambda: execute_composition_render.delay(str(job.pk)))
    return render_receipt(job)


def owned_render(user, canvas_id, render_id):
    from django.db.models import F

    return get_object_or_404(
        CompositionRender.objects.select_related('workspace'),
        pk=render_id, canvas_id=canvas_id, canvas__created_by=user,
        canvas__project__user=user, workspace__user=user,
        workspace__project_id=F('canvas__project_id'),
    )


def read_render(user, canvas_id, render_id):
    return render_receipt(owned_render(user, canvas_id, render_id))


def check_render_artifact(user, canvas_id, render_id, *, decode=True):
    job = owned_render(user, canvas_id, render_id)
    result = job.result
    artifact_status = 'pending'
    specifications = {'status': 'pending'}
    playback = {'status': 'pending'}
    if job.status == 'failed':
        artifact_status = 'render_failed'
    elif job.status == 'completed':
        try:
            handle, version = workspace.open_file(job.workspace, result['path'])
            with handle:
                info = os.fstat(handle.fileno())
                artifact_status = (
                    'verified' if version == result['version'] and info.st_size == result['size']
                    and info.st_size > 0 else 'changed'
                )
                if artifact_status == 'verified':
                    specifications = check_render_specifications(handle, job)
                    if decode:
                        playback = check_render_playback(handle)
                    if workspace.version(os.fstat(handle.fileno())) != version:
                        artifact_status = 'changed'
                        specifications = {'status': 'pending'}
                        playback = {'status': 'pending'}
        except (OSError, ValidationError, KeyError):
            artifact_status = 'unavailable'
    review = result.get('review') if artifact_status == 'verified' else None
    cost = result.get('cost', {'status': 'unavailable'})
    return {
        'render_id': str(job.pk), 'render_status': job.status,
        'composition_revision': job.snapshot['composition_revision'],
        'artifact_status': artifact_status,
        'review': review,
        'requirements': job.intent.get('requirements', {}),
        'media_specifications': specifications,
        'playback': playback,
        'cost': cost,
        'checks_pending': (['media_specifications'] if specifications['status'] in ('pending', 'unavailable')
                           else []) + (['playback'] if playback['status'] in ('pending', 'unavailable')
                                       else []) + (['cost'] if cost['status'] == 'unavailable' else [])
                           + ([] if review else ['review']),
    }


@transaction.atomic
def confirm_render_review(user, canvas_id, render_id, payload):
    if set(payload) != {'artifact_version'} or not isinstance(payload['artifact_version'], str):
        raise ValidationError('请提供已预览成片的文件版本。')
    job = owned_render(user, canvas_id, render_id)
    job = CompositionRender.objects.select_for_update().get(pk=job.pk)
    checked = check_render_artifact(user, canvas_id, render_id, decode=False)
    if (checked['artifact_status'] != 'verified'
            or payload['artifact_version'] != job.result.get('version')):
        raise StateConflict('成片尚未就绪或文件版本已变化，请重新预览。')
    if not checked['review']:
        review = {'artifact_version': payload['artifact_version'], 'reviewed_by': str(user.pk),
                  'reviewed_at': timezone.now().isoformat()}
        job.result = {**job.result, 'review': review}
        job.save(update_fields=['result'])
        checked['review'] = review
        checked['checks_pending'].remove('review')
    return checked


def check_render_playback(handle):
    executable = settings.MEDIA_FFMPEG_EXECUTABLE or shutil.which('ffmpeg')
    if not executable:
        return {'status': 'unavailable', 'reason': 'ffmpeg_unavailable'}
    descriptor = handle.fileno()
    try:
        decoded = subprocess.run(
            [executable, '-nostdin', '-v', 'error', '-xerror', '-err_detect', 'explode',
             '-i', f'/proc/self/fd/{descriptor}', '-map', '0:v:0', '-map', '0:a?',
             '-abort_on', 'empty_output_stream', '-f', 'null', '-'],
            pass_fds=(descriptor,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {'status': 'unavailable', 'reason': 'decoder_unavailable'}
    if decoded.returncode:
        return {'status': 'failed', 'reason': 'decode_failed'}
    return {'status': 'verified'}


def check_render_specifications(handle, job):
    executable = settings.MEDIA_FFPROBE_EXECUTABLE or shutil.which('ffprobe')
    if not executable:
        return {'status': 'unavailable', 'reason': 'ffprobe_unavailable'}
    descriptor = handle.fileno()
    try:
        probe = subprocess.run([
            executable, '-v', 'error', '-max_alloc', '33554432',
            '-probesize', '1048576', '-analyzeduration', '2000000',
            '-protocol_whitelist', 'pipe', '-format_whitelist', 'mov,matroska,webm',
            '-show_entries',
            'format=duration,format_name:stream=codec_type,width,height,codec_name,duration',
            '-of', 'json', f'pipe:{descriptor}',
        ], pass_fds=(descriptor,), capture_output=True, timeout=10, check=True)
        output = json.loads(probe.stdout)
        streams = output['streams']
        stream = next(item for item in streams if item.get('codec_type') == 'video')
        container = output['format']
        duration = float(container.get('duration') or stream.get('duration') or 0)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError('Invalid media duration')
        actual = {'duration_seconds': duration, 'width': stream['width'], 'height': stream['height'],
                  'codec': stream['codec_name'],
                  'has_audio': any(item.get('codec_type') == 'audio' for item in streams)}
        formats = container['format_name'].split(',')
    except (OSError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError):
        return {'status': 'unavailable', 'reason': 'probe_failed'}
    document = job.snapshot['document']
    width, height = (720, 1280) if document['portrait'] else (1280, 720)
    expected_duration = max(clip['start'] + clip['out'] - clip['in'] for clip in document['clips'])
    expected = {'duration_seconds': expected_duration, 'width': width, 'height': height,
                'format': job.intent['format']}
    mismatches = []
    if (actual['width'], actual['height']) != (width, height):
        mismatches.append('dimensions')
    if abs(duration - expected_duration) > 0.25:
        mismatches.append('duration')
    if expected['format'] not in formats:
        mismatches.append('format')
    allowed_codecs = {'mp4': ('h264',), 'webm': ('vp8', 'vp9')}
    if actual['codec'] not in allowed_codecs[expected['format']]:
        mismatches.append('codec')
    requirements = job.intent.get('requirements', {})
    for key, value in requirements.items():
        if key == 'duration_seconds':
            matches = abs(duration - value) <= 0.25
        elif key == 'require_audio':
            matches = not value or actual['has_audio']
        else:
            matches = actual[key] == value
        if not matches:
            mismatches.append(f'requirements.{key}')
    return {'status': 'mismatch' if mismatches else 'verified', 'actual': actual,
            'expected': expected, 'duration_tolerance_seconds': 0.25, 'mismatches': mismatches}


def run_render(job_id):
    rows = CompositionRender.objects.filter(pk=job_id)
    claimed_at = timezone.now()
    if not rows.filter(status='queued').update(status='running', updated_at=claimed_at):
        return
    claim = rows.filter(status='running', updated_at=claimed_at)
    job = claim.select_related('workspace__user').first()
    if job is None:
        return
    user = job.workspace.user
    fmt = job.intent['format']

    def check_owner():
        if not claim.filter(workspace__user__is_active=True, canvas__created_by=user,
                            canvas__project__user=user, workspace__project_id=job.workspace.project_id,
                            canvas__project_id=job.workspace.project_id).exists():
            raise ValidationError('成片渲染任务或工作区已不可访问。')

    try:
        artifact = workspace.commit_file(
            job.workspace, f'composition-{job.pk}.{fmt}',
            lambda: render_composition(user, job.canvas_id, job.snapshot, fmt),
            '', job.pk, fingerprint([job.snapshot, fmt]), check_authorization=check_owner,
        )
        claim.update(status='completed', updated_at=timezone.now(), result={
            **artifact, 'workspace_id': str(job.workspace_id), 'format': fmt,
            'composition_revision': job.snapshot['composition_revision'],
            'snapshot_fingerprint': job.snapshot['fingerprint'],
            'cost': {'status': 'verified', 'scope': 'export_model_usage', 'billable_calls': 0},
        })
    except (OSError, Http404, ValidationError, workspace.WorkspaceConflict):
        claim.update(status='failed', updated_at=timezone.now(),
                     result={'detail': '成片渲染失败，请核对素材版本和渲染环境后重新发起。'})


def recover_renders():
    from .tasks import execute_composition_render

    now = timezone.now()
    stale = CompositionRender.objects.filter(updated_at__lte=now - RENDER_LEASE)
    for job in stale.filter(status__in=('queued', 'running')).only('status', 'updated_at').iterator():
        if stale.filter(pk=job.pk, status=job.status, updated_at=job.updated_at).update(status='queued', updated_at=now):
            execute_composition_render.delay(str(job.pk))


@transaction.atomic
def read_render_snapshot(user, canvas_id, revision):
    canvas = get_object_or_404(
        WorkflowCanvas.objects.select_for_update(), pk=canvas_id,
        created_by=user, project__user=user,
    )
    composition = WorkflowComposition.objects.filter(canvas=canvas).first()
    if not composition or type(revision) is not int or composition.revision != revision:
        raise StateConflict('请保存并重新读取当前剪辑版本后提交渲染。')
    document = validate_document(composition.document)
    clips = document['clips']
    if not clips or any(clip.get('pendingSequence') or 'out' not in clip for clip in clips):
        raise ValidationError('时间线为空或有尚未确定范围的片段。')

    used = {clip['assetId'] for clip in clips if clip['kind'] != 'text'}
    catalog = {asset['id']: asset for asset in workspace_assets(canvas)} if used else {}
    assets = []
    for asset in document['assets']:
        if asset['id'] not in used:
            continue
        current = catalog.get(asset['id'])
        if (asset['availability'] != 'ready' or current is None
                or not asset.get('source') or asset['source'] != current['source']
                or asset['kind'] != current['kind']):
            raise ValidationError({'code': 'render_asset_unavailable', 'asset_id': asset['id'],
                                   'detail': '请重新关联当前项目工作区中的版本化素材。'})
        assets.append({key: asset[key] for key in asset if key != 'url'})

    snapshot = {
        'schema_version': 1, 'canvas_id': str(canvas.pk), 'composition_revision': revision,
        'document': {**document, 'assets': assets},
    }
    return {**snapshot, 'fingerprint': fingerprint(snapshot)}


@contextmanager
def stage_render_media(user, canvas_id, snapshot):
    canvas = get_object_or_404(WorkflowCanvas, pk=canvas_id, created_by=user, project__user=user)
    if snapshot['canvas_id'] != str(canvas.pk):
        raise ValidationError('渲染快照与当前画布不匹配。')
    remaining = 500 * 1024 * 1024
    with TemporaryDirectory(prefix='composition-render-') as directory:
        files = {}
        for index, asset in enumerate(snapshot['document']['assets']):
            source = asset['source']
            if source['type'] != 'workspace_file':
                raise ValidationError('后台渲染需要工作区素材。')
            session = get_object_or_404(
                WorkspaceSession, pk=source['session_id'], user=user, project_id=canvas.project_id,
            )
            handle, version = workspace.open_file(session, source['id'])
            with handle:
                if version != source['version']:
                    raise workspace.WorkspaceConflict('渲染素材版本已变化，请重新关联。')
                path = Path(directory) / f'{index}{Path(source["id"]).suffix}'
                with path.open('xb') as target:
                    while chunk := handle.read(1024 * 1024):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValidationError('渲染素材总大小超过 500 MB。')
                        target.write(chunk)
                if workspace.version(os.fstat(handle.fileno())) != version:
                    raise workspace.WorkspaceConflict('暂存期间素材已变化，请重新关联。')
                files[asset['id']] = str(path)
        yield files


def render_composition(user, canvas_id, snapshot, output_format):
    """Yield a completed local render for the artifact publisher."""
    if output_format not in ('mp4', 'webm'):
        raise ValidationError('不支持的成片格式。')
    if not settings.COMPOSITION_RENDER_SCRIPT:
        raise ValidationError('后台成片渲染器尚未配置。')
    ffmpeg = None
    if output_format == 'mp4':
        ffmpeg = settings.MEDIA_FFMPEG_EXECUTABLE or shutil.which('ffmpeg')
        if not ffmpeg:
            raise ValidationError('后台 MP4 导出需要配置 FFmpeg。')
    with stage_render_media(user, canvas_id, snapshot) as files, TemporaryFile() as output:
        try:
            subprocess.run(
                ['node', settings.COMPOSITION_RENDER_SCRIPT],
                input=json.dumps({'format': 'webm', 'files': files,
                                  'document': snapshot['document']}).encode(),
                stdout=output, stderr=subprocess.DEVNULL, timeout=720, check=True,
            )
            if not 0 < output.tell() <= 500 * 1024 * 1024:
                raise ValidationError('成片为空或超过 500 MB。')
            output.seek(0)
            if ffmpeg:
                with TemporaryDirectory(prefix='composition-mp4-') as directory:
                    mp4 = Path(directory) / 'output.mp4'
                    subprocess.run([
                        ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'pipe',
                        '-f', 'webm', '-i', 'pipe:0', '-map', '0:v:0', '-map', '0:a:0?',
                        '-c:v', 'libx264', '-preset', 'fast', '-pix_fmt', 'yuv420p',
                        '-c:a', 'aac', '-movflags', '+faststart', str(mp4),
                    ], stdin=output, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=240, check=True)
                    if not 0 < mp4.stat().st_size <= 500 * 1024 * 1024:
                        raise ValidationError('成片为空或超过 500 MB。')
                    with mp4.open('rb') as handle:
                        yield from iter(lambda: handle.read(1024 * 1024), b'')
                return
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValidationError('后台成片渲染失败。') from exc
        yield from iter(lambda: output.read(1024 * 1024), b'')
