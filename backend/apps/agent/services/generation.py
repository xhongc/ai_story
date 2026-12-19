"""Session-scoped media jobs, using the existing workflow model executors."""
import base64
import hashlib
import json
import logging
import mimetypes
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.agent.models import WorkspaceGeneration, WorkspaceSession
from apps.agent.services import workspace
from apps.agent.services.model_capabilities import selected_media_provider
from core.ai_client.video_capabilities import VideoInputError, video_capabilities, validate_video_settings
from apps.mcp.errors import MCPToolError
from apps.models.models import ModelProvider
from apps.models.audit import audit_context
from config.celery_app import app

logger = logging.getLogger(__name__)
TOKEN_SALT = 'comic-generation'


def session_token(session):
    return signing.dumps({'session_id': str(session.id), 'user_id': session.user_id,
                          'run_id': session.payload.get('run_id')}, salt=TOKEN_SALT)


def authorized_session(token, *, submitting=False):
    try:
        claims = signing.loads(token, salt=TOKEN_SALT, max_age=86400)
        session = WorkspaceSession.objects.get(pk=claims['session_id'], user_id=claims['user_id'])
    except (signing.BadSignature, WorkspaceSession.DoesNotExist, ValidationError, KeyError, ValueError, TypeError) as exc:
        raise MCPToolError('会话授权无效或已过期，请从当前漫剧会话重新发起。') from exc
    if submitting and (not claims.get('run_id') or not session.payload.get('running')
                       or session.payload.get('run_id') != claims['run_id']):
        raise MCPToolError('本轮会话已结束，不能继续提交生成任务。')
    return session, claims


def _image_input(session, path):
    handle, _ = workspace.open_file(session, path)
    with handle:
        content = handle.read(20 * 1024 * 1024 + 1)
    mime = mimetypes.guess_type(path)[0] or ''
    if mime not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'} or len(content) > 20 * 1024 * 1024:
        raise MCPToolError('参考图须为不超过 20 MB 的 PNG、JPEG、WebP 或 GIF 文件。')
    return f'data:{mime};base64,{base64.b64encode(content).decode()}'


def job_result(job):
    return {'job_id': str(job.id), 'status': job.status, 'kind': job.kind,
            'result': job.result, 'error': job.error}


def _generation_error(exc):
    # Only return known diagnoses; provider messages can contain credentials and private URLs.
    if isinstance(exc, VideoInputError):
        return f'[MODEL_INPUT_INVALID] {exc}；本地校验失败，尚未向供应商提交生成请求。'
    message = str(exc).lower()
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if status is None:
        match = re.search(r'\b(?:http(?: error)?|status(?:_code| code)?)\s*[:=]?\s*(400|401|403|422|429|5\d\d)\b', message)
        status = int(match[1]) if match else None
    if status in {401, 403}:
        return '[MODEL_AUTH_FAILED] 模型服务拒绝鉴权或无访问权限，请检查所选模型的凭据和权限。'
    if status == 429:
        return '[MODEL_RATE_LIMITED] 模型服务限流或配额不足，请检查配额并等待限流解除。'
    if any(word in message for word in ('unsupported', 'not support', '不支持')):
        parameters = [name for name in ('aspect_ratio', 'resolution', 'duration_seconds', 'generate_audio') if name in message]
        if parameters:
            return f'[MODEL_PARAMETER_UNSUPPORTED] 模型服务报告不支持参数：{", ".join(parameters)}；请核对模型能力后调整，不要自行猜测支持值。'
    if status in {400, 422}:
        return '[MODEL_REQUEST_REJECTED] 模型服务拒绝请求，请核对所选模型支持的参考图、画幅、分辨率和时长；尚不能确定具体参数。'
    if status is not None and 500 <= status <= 599:
        return '[MODEL_SERVICE_UNAVAILABLE] 模型服务返回服务端错误，请待服务恢复后再处理。'
    if isinstance(exc, TimeoutError) or any(word in message for word in ('timed out', 'timeout', '任务超时')):
        return '[MODEL_TIMEOUT] 等待模型服务超时，远端任务可能仍在执行；请先核对供应商任务状态。'
    if any(word in message for word in ('econnrefused', 'connection refused', 'failed to establish a new connection', 'name resolution', 'connectionerror')):
        return '[MODEL_CONNECTION_FAILED] 无法连接模型服务，请检查服务是否启动以及网络连接；未确认模型已接受任务。'
    return '[GENERATION_FAILED] 生成执行失败，现有信息无法确定原因；请管理员按 job_id 查询模型调用记录和 worker 日志，不要猜测是连接或参数问题。'


def submit_generation(arguments, kind):
    session, claims = authorized_session(arguments.get('session_token'), submitting=True)
    prompt = arguments.get('prompt')
    request_id = arguments.get('request_id')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 20000:
        raise MCPToolError('prompt 应为 1 到 20000 字符。')
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100:
        raise MCPToolError('request_id 应为 1 到 100 字符；重复查询不能换 ID 重提。')
    references = arguments.get('reference_paths', [])
    if not isinstance(references, list) or len(references) > 4 or any(not isinstance(p, str) for p in references):
        raise MCPToolError('reference_paths 应为最多 4 个工作区图片路径。')
    if kind == 'image2video' and len(references) != 1:
        raise MCPToolError('图生视频需要且仅接受一张工作区首帧图片。')
    ratio = arguments.get('aspect_ratio', '9:16')
    if ratio not in {'1:1', '3:4', '4:3', '9:16', '16:9'}:
        raise MCPToolError('不支持的画幅比例。')
    provider = selected_media_provider(session, kind)
    if not provider:
        raise MCPToolError(f'当前所选 {kind} 模型不可用，请在工作室重新选择。')
    duration = arguments.get('duration_seconds', 5)
    limits = video_capabilities(provider.executor_class or provider.get_default_executor(), provider.model_name) if kind == 'image2video' else None
    resolution = arguments.get('resolution') or (limits['default_resolution'] if limits else '2k' if kind == 'text2image' else '720p')
    if limits:
        try:
            resolution = validate_video_settings(limits, resolution, duration)
        except ValueError as exc:
            raise MCPToolError(f'{provider.name}（{provider.model_name}）：{exc}；尚未提交生成任务。') from exc
    else:
        if type(duration) is not int or not 1 <= duration <= 30:
            raise MCPToolError('duration_seconds 应为 1 到 30 的整数，实际支持时长取决于所选模型。')
        allowed = {'1k', '2k', '4k'} if kind == 'text2image' else {'480p', '720p', '1080p'}
        if resolution not in allowed:
            raise MCPToolError('不支持的分辨率。')
    for path in references:
        _image_input(session, path)
    payload = {'prompt': prompt.strip(), 'model': str(provider.id), 'reference_paths': references,
               'aspect_ratio': ratio, 'resolution': resolution}
    if kind == 'image2video':
        payload['duration_seconds'] = duration
        payload['generate_audio'] = False
    fingerprint = hashlib.sha256(json.dumps({'kind': kind, **payload}, sort_keys=True).encode()).hexdigest()
    with transaction.atomic():
        job, created = WorkspaceGeneration.objects.get_or_create(
            session=session, request_id=request_id,
            defaults={'kind': kind, 'run_id': claims['run_id'], 'payload': {**payload, 'fingerprint': fingerprint}},
        )
        if job.payload.get('fingerprint') != fingerprint:
            raise MCPToolError('request_id 已用于其他参数，请查询原任务；明确重做时使用新 ID。')
    if created:
        try:
            # send_task keeps slow generation off the HTTP thread even in eager dev settings.
            app.send_task('apps.agent.tasks.generate_workspace_media', args=[str(job.id)], task_id=str(job.id), retry=False)
        except Exception as exc:
            job.status = 'failed'
            job.error = '生成队列不可用，请检查 Redis 和 Celery worker；确认后用新 request_id 重试。'
            job.save(update_fields=['status', 'error', 'updated_at'])
            logger.warning('Media queue submission failed: %s', type(exc).__name__)
    return job_result(job)


def generation_status(arguments):
    session, _ = authorized_session(arguments.get('session_token'))
    try:
        job = WorkspaceGeneration.objects.get(pk=arguments.get('job_id'), session=session)
    except (WorkspaceGeneration.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
        raise MCPToolError('当前会话中未找到该生成任务。') from exc
    if job.status in {'queued', 'running'} and (timezone.now() - job.updated_at).total_seconds() > 1260:
        job.status = 'failed'
        job.error = '生成任务超过 21 分钟未完成，worker 可能已中断；请检查后再决定是否重试，原供应商任务仍可能产生费用。'
        job.save(update_fields=['status', 'error', 'updated_at'])
    return job_result(job)


def _save_output(session, url, job):
    media_type = 'image' if job.kind == 'text2image' else 'video'
    prefix = f'/api/v1/content/storage/{media_type}/'
    if not isinstance(url, str) or not url.startswith(prefix):
        raise MCPToolError('模型未返回已落盘的本地媒体，未保存为工件；请检查供应商下载结果。')
    relative = unquote(urlsplit(url).path[len(prefix):])
    root = (Path(settings.STORAGE_ROOT) / media_type).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise MCPToolError('生成文件不存在或超出媒体存储目录。')
    extension = path.suffix.lower()
    allowed = {'.png', '.jpg', '.jpeg', '.webp', '.gif'} if media_type == 'image' else {'.mp4', '.webm', '.mov'}
    if extension not in allowed:
        raise MCPToolError('生成媒体格式不受工作区支持。')
    name = f'{media_type}-{job.id}{extension}'
    with path.open('rb') as handle:
        info = workspace.write_file(session, name, iter(lambda: handle.read(65536), b''), '')
    return {'path': info['path'], 'mime': info['mime'], 'size': info['size'], 'model': job.payload['model']}


def execute_generation(job_id):
    from apps.workflows.node_executors.execute_image_generation import execute_image_generation
    from apps.workflows.node_executors.execute_video_generation import execute_video_generation

    if not WorkspaceGeneration.objects.filter(pk=job_id, status='queued').update(status='running'):
        return
    job = WorkspaceGeneration.objects.select_related('session').get(pk=job_id)
    try:
        session = job.session
        if not session.payload.get('running') or session.payload.get('run_id') != job.run_id:
            job.status = 'cancelled'
            job.error = '提交任务的会话执行已结束，尚未启动的生成已取消。'
            return
        payload = {k: v for k, v in job.payload.items() if k not in {'reference_paths', 'fingerprint'}}
        if not ModelProvider.objects.filter(pk=payload['model'], provider_type=job.kind, is_active=True).exists():
            raise MCPToolError('所选模型已停用，请重新选择；未切换到其他模型。')
        images = [_image_input(session, path) for path in job.payload['reference_paths']]
        if job.kind == 'text2image':
            payload['images'] = images
            with audit_context(user_id=session.user_id, project_id=str(session.project_id) if session.project_id else None, source='mcp', stage_type='workspace_image', job_id=str(job.id), session_id=str(session.id)):
                result = execute_image_generation(payload, user_id=session.user_id)
            url = (result.get('normalized_output') or {}).get('image_url')
        else:
            payload['image_urls'] = images
            with audit_context(user_id=session.user_id, project_id=str(session.project_id) if session.project_id else None, source='mcp', stage_type='workspace_video', job_id=str(job.id), session_id=str(session.id)):
                result = execute_video_generation(payload, user_id=session.user_id)
            url = (result.get('normalized_output') or {}).get('video_url')
        job.result = _save_output(session, url, job)
        job.status = 'succeeded'
    except MCPToolError as exc:
        job.status, job.error = 'failed', str(exc)
    except Exception as exc:
        job.status = 'failed'
        job.error = _generation_error(exc) + ' 不要自动重试付费生成；确认重试时使用新 request_id。'
        logger.warning('Workspace media job %s failed: %s', job.id, type(exc).__name__)
    finally:
        job.save(update_fields=['status', 'result', 'error', 'updated_at'])
