"""Session-scoped media jobs, using the existing workflow model executors."""
import base64
import hashlib
import json
import logging
import mimetypes
import re
from datetime import timedelta
from itertools import count
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BooleanField, Case, CharField, Q, Value, When
from django.db.models.expressions import RawSQL
from django.utils import timezone

from apps.agent.models import WorkspaceFileCommit, WorkspaceGeneration, WorkspaceSession
from apps.agent.services import workspace
from apps.agent.services.media_events import record_transition, update_generation
from apps.agent.services.model_capabilities import selected_media_provider
from core.ai_client.video_capabilities import VideoInputError, validate_video_settings, video_audio_default, video_capabilities
from apps.mcp.errors import MCPToolError
from apps.models.models import ModelProvider, ModelUsageLog
from apps.models.audit import audit_context
from config.celery_app import app

logger = logging.getLogger(__name__)
TOKEN_SALT = 'comic-generation'
TEXT_TOKEN_SALT = 'comic-workspace-text'


def session_token(session, *, salt=TOKEN_SALT, run_id=None):
    claims = {'session_id': str(session.id), 'user_id': session.user_id,
              'run_id': run_id if run_id is not None else session.payload.get('run_id')}
    if salt == TEXT_TOKEN_SALT:
        # Newly issued file grants may delete files; pre-existing grants retain
        # their previous capabilities until the next user-initiated run.
        claims['file_delete_allowed'] = True
        claims['file_organization_allowed'] = True
    return signing.dumps(claims, salt=salt)


def accepts_run_operations(session, run_id):
    payload = session.payload
    return (bool(run_id) and payload.get('running') and payload.get('run_id') == run_id
            and (payload.get('run') or {}).get('status') != 'stopping')


def authorized_session(token, *, submitting=False, salt=TOKEN_SALT):
    try:
        claims = signing.loads(token, salt=salt, max_age=86400 if salt == TOKEN_SALT else 3600)
        session = WorkspaceSession.objects.select_related('user', 'project').get(
            pk=claims['session_id'], user_id=claims['user_id'])
        if not session.user.is_active or session.project_id and session.project.user_id != session.user_id:
            raise ValueError('authorization revoked')
    except (signing.BadSignature, WorkspaceSession.DoesNotExist, ValidationError, KeyError, ValueError, TypeError) as exc:
        raise MCPToolError('会话授权无效或已过期，请从当前漫剧会话重新发起。') from exc
    if submitting and not accepts_run_operations(session, claims.get('run_id')):
        raise MCPToolError('本轮会话已结束，不能继续操作。')
    return session, claims


def _image_input(session, path, expected_version=None):
    handle, version = workspace.open_file(session, path)
    with handle:
        if expected_version is not None and version != expected_version:
            raise MCPToolError('参考图已变化；原任务未调用供应商，请核对版本后明确重新生成。')
        content = handle.read(20 * 1024 * 1024 + 1)
    mime = mimetypes.guess_type(path)[0] or ''
    if mime not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'} or len(content) > 20 * 1024 * 1024:
        raise MCPToolError('参考图须为不超过 20 MB 的 PNG、JPEG、WebP 或 GIF 文件。')
    return f'data:{mime};base64,{base64.b64encode(content).decode()}'


def job_result(job):
    return {'job_id': str(job.id), 'status': job.status, 'kind': job.kind,
            'events': {'tool': 'workspace.read_media_events', 'job_id': str(job.id)},
            'result': job.result, 'error': job.error,
            'input_snapshot': job.payload.get('input_snapshot', {}),
            **({'budget': job.result.get('budget', job.payload['budget'])}
               if 'budget' in job.payload else {})}


def reserve_media_budget(session, run_id, kind):
    from decimal import Decimal, InvalidOperation

    raw = settings.AGENT_WORKSPACE_MEDIA_BUDGET
    if not raw:
        return None
    try:
        config = json.loads(raw)
        unit = config['unit']
        limit, amount = (Decimal(str(config[key])) for key in ('limit', kind))
        if (not isinstance(unit, str) or not unit.strip() or len(unit) > 20
                or any(not value.is_finite() or not 0 < value <= 10**12 or value.as_tuple().exponent < -8
                       for value in (limit, amount))):
            raise ValueError
    except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
        raise MCPToolError('媒体金额预算配置无效，未提交任务。') from exc
    reserved = Decimal(0)
    jobs = WorkspaceGeneration.objects.filter(session=session, run_id=run_id)
    for original_budget, final_budget in jobs.values_list('payload__budget', 'result__budget'):
        budget = final_budget or original_budget
        if not budget or budget['unit'] != unit:
            raise MCPToolError('本轮存在无法计入当前预算的媒体费用，请先核对。')
        if budget['state'] not in {'released', 'awaiting_approval'}:
            reserved += Decimal(budget['amount'])
    if reserved + amount > limit:
        return {'unit': unit, 'amount': str(amount), 'state': 'awaiting_approval', 'limit': str(limit)}
    return {'unit': unit, 'amount': str(amount), 'state': 'reserved'}


def media_usage_by_job(jobs):
    owners = {str(job.pk): (job.session.user_id, str(job.session_id)) for job in jobs}
    calls = {job_id: [] for job_id in owners}
    if not owners:
        return calls
    rows = ModelUsageLog.objects.filter(
        user_id__in={user_id for user_id, _ in owners.values()}, source='mcp',
        request_data__context__job_id__in=list(owners),
    ).annotate(provider_confirmed=Case(
        When(response_data__metadata__provider_status_confirmed=True, then=Value(True)),
        default=Value(False), output_field=BooleanField(),
    )).values_list('request_data__context__job_id', 'user_id', 'request_data__context__session_id',
                   'cost', 'cost_unit', 'cost_source', 'status', 'provider_confirmed')
    for job_id, user_id, session_id, *usage in rows:
        if owners.get(job_id) == (user_id, session_id):
            calls[job_id].append(usage)
    return calls


def settle_media_budget(job, provider_started, *, calls=None):
    budget = job.payload['budget']
    if not provider_started:
        return {**budget, 'state': 'released'}
    if calls is None:
        calls = media_usage_by_job([job])[str(job.pk)]
    if calls and all(cost is not None and unit == budget['unit'] and source == 'reported'
                     and (status != 'running' or confirmed)
                     for cost, unit, source, status, confirmed in calls):
        return {**budget, 'state': 'settled', 'reserved_amount': budget['amount'],
                'amount': str(sum(cost for cost, *_ in calls))}
    return {**budget, 'state': 'unknown'}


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
    output_name = arguments.get('output_name')
    if 'output_name' in arguments:
        if not isinstance(output_name, str) or not re.fullmatch(r'[\w -]{1,40}', output_name.strip()):
            raise MCPToolError('output_name 应为 1 到 40 个字符，仅允许文字、数字、空格、下划线及连字符，不含扩展名。')
        output_name = output_name.strip()
    references = arguments.get('reference_paths', [])
    if not isinstance(references, list) or len(references) > 4 or any(not isinstance(p, str) for p in references):
        raise MCPToolError('reference_paths 应为最多 4 个工作区图片路径。')
    if kind == 'image2video' and len(references) != 1:
        raise MCPToolError('图生视频需要且仅接受一张工作区首帧图片。')
    ratio = arguments.get('aspect_ratio', '9:16')
    if ratio not in {'1:1', '3:4', '4:3', '9:16', '16:9'}:
        raise MCPToolError('不支持的画幅比例。')
    intent = {'kind': kind, 'prompt': prompt.strip(), 'reference_paths': references,
              'aspect_ratio': ratio, 'resolution': arguments.get('resolution'),
              'storyboard': arguments.get('storyboard')}
    if kind == 'image2video':
        intent['duration_seconds'] = arguments.get('duration_seconds', 5)
    if output_name:
        intent['output_name'] = output_name
    request_fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True, allow_nan=False).encode()).hexdigest()
    previous = WorkspaceGeneration.objects.filter(session=session, request_id=request_id).first()
    if previous and previous.payload.get('request_fingerprint'):
        if previous.payload['request_fingerprint'] != request_fingerprint:
            raise MCPToolError('request_id 已用于其他参数，请查询原任务。')
        return job_result(previous)
    provider = selected_media_provider(session, kind)
    if not provider:
        raise MCPToolError(f'当前所选 {kind} 模型不可用，请在工作室重新选择。')
    duration = arguments.get('duration_seconds', 5)
    executor = provider.executor_class or provider.get_default_executor()
    limits = video_capabilities(executor, provider.model_name) if kind == 'image2video' else None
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
    input_snapshot = {'reference_versions': {}, 'model': {
        'id': str(provider.pk), 'model_name': provider.model_name,
        'executor_class': provider.executor_class, 'updated_at': provider.updated_at.isoformat()}}
    for path in references:
        handle, revision = workspace.open_file(session, path)
        handle.close()
        _image_input(session, path, revision)
        input_snapshot['reference_versions'][path] = revision
    storyboard = arguments.get('storyboard')
    if storyboard is not None:
        from apps.projects.storyboard_state import read_storyboards
        from apps.workflows.production_continuity import storyboard_version
        if not session.project_id or not isinstance(storyboard, dict) or set(storyboard) != {'id', 'base_revision'}:
            raise MCPToolError('分镜引用需要当前项目的 id 与 base_revision。')
        current = read_storyboards(session.user, session.project_id)
        row = next((row for row in current['document']['storyboards'] if row['id'] == storyboard['id']), None)
        if row is None or current['revision'] != storyboard['base_revision']:
            raise MCPToolError('分镜不存在或版本已变化，请重新读取后提交。')
        input_snapshot['storyboard'] = {**row, 'content_version': storyboard_version(row),
                                       'base_revision': current['revision']}
    payload = {'prompt': prompt.strip(), 'model': str(provider.id), 'reference_paths': references,
               'aspect_ratio': ratio, 'resolution': resolution}
    if kind == 'image2video':
        payload['duration_seconds'] = duration
        payload['generate_audio'] = video_audio_default(executor, provider.model_name)
    if output_name:
        payload['output_name'] = output_name
    # Frozen input facts are internal provenance, never provider parameters.
    payload['input_snapshot'] = input_snapshot
    payload['request_fingerprint'] = request_fingerprint
    fingerprint = hashlib.sha256(json.dumps({'kind': kind, **payload}, sort_keys=True).encode()).hexdigest()
    with transaction.atomic():
        locked_session = WorkspaceSession.objects.select_for_update().get(pk=session.pk, user_id=session.user_id)
        if not accepts_run_operations(locked_session, claims['run_id']):
            raise MCPToolError('本轮执行已结束，不能继续提交生成任务。')
        run_request = (locked_session.payload.get('run') or {}).get('request') or {}
        limit = run_request.get('max_media_jobs', settings.AGENT_MAX_MEDIA_JOBS_PER_RUN)
        if type(limit) is not int or limit < 1:
            raise MCPToolError('本轮媒体调用上限配置无效，未提交任务。')
        limit = min(settings.AGENT_MAX_MEDIA_JOBS_PER_RUN, limit)
        existing = WorkspaceGeneration.objects.filter(session=session, request_id=request_id).first()
        if existing is None and WorkspaceGeneration.objects.filter(session=session, run_id=claims['run_id']).count() >= limit:
            raise MCPToolError(f'本轮媒体任务已达 {limit} 次上限（含失败任务）；未新增调用。请检查已有结果后再明确继续。')
        initial_status = 'queued'
        if existing is None:
            budget = reserve_media_budget(locked_session, claims['run_id'], kind)
            if budget:
                payload['budget'] = budget
                if budget['state'] == 'awaiting_approval':
                    initial_status = 'pending_approval'
        job, created = WorkspaceGeneration.objects.get_or_create(
            session=session, request_id=request_id,
            defaults={'kind': kind, 'run_id': claims['run_id'], 'status': initial_status,
                      'payload': {**payload, 'fingerprint': fingerprint}},
        )
        if created:
            record_transition(job, '')
        if not created and job.payload.get('request_fingerprint') == request_fingerprint:
            return job_result(job)
        if job.payload.get('fingerprint') != fingerprint:
            raise MCPToolError('request_id 已用于其他参数，请查询原任务；明确重做时使用新 ID。')
    if created and job.status == 'queued':
        dispatch_generation(job)
    return job_result(job)


def dispatch_generation(job):
    try:
        # send_task keeps slow generation off the HTTP thread even in eager dev settings.
        app.send_task('apps.agent.tasks.generate_workspace_media', args=[str(job.id)], task_id=str(job.id), retry=False)
    except Exception as exc:
        result = job.result
        if 'budget' in job.payload:
            result = {**result, 'budget': settle_media_budget(job, provider_started=False)}
        # A broker error can arrive after a worker has already claimed the job.
        update_generation(WorkspaceGeneration.objects.filter(pk=job.pk, status='queued'),
            status='failed', result=result, updated_at=timezone.now(),
            error='生成队列不可用，请检查 Redis 和 Celery worker；确认后用新 request_id 重试。',
        )
        job.refresh_from_db()
        logger.warning('Media queue submission failed: %s', type(exc).__name__)


def generation_status(arguments):
    session, claims = authorized_session(arguments.get('session_token'))
    run_id = claims.get('run_id')
    jobs = WorkspaceGeneration.objects.filter(session=session)
    if not run_id:
        raise MCPToolError('查询生成任务需要本轮会话授权。')
    if not accepts_run_operations(session, run_id):
        jobs = jobs.filter(run_id=run_id)
    try:
        job = jobs.get(pk=arguments.get('job_id'))
    except (WorkspaceGeneration.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
        raise MCPToolError('当前会话中未找到该生成任务。') from exc
    refresh_generation(job)
    return job_result(job)


GENERATION_TIMEOUT = timedelta(minutes=21)


def reconcile_media_generations():
    cutoff = timezone.now() - GENERATION_TIMEOUT
    jobs = WorkspaceGeneration.objects.select_related('session').only(
        'session__user_id', 'status', 'updated_at', 'payload', 'result',
    )
    for status in ('queued', 'running', 'pending_approval'):
        expired = WorkspaceGeneration.objects.filter(
            status=status, updated_at__lt=cutoff,
        ).order_by('updated_at', 'pk')
        page = expired
        while candidates := list(page.values_list('updated_at', 'pk')[:100]):
            last_time, last_id = candidates[-1]
            for job in jobs.filter(pk__in=[pk for _, pk in candidates]):
                refresh_generation(job, reload_settlement=False)
            page = expired.filter(Q(updated_at__gt=last_time) | Q(updated_at=last_time, pk__gt=last_id))

    unsettled = WorkspaceGeneration.objects.alias(
        budget_state=RawSQL('reconcile_budget_state', (), output_field=CharField()),
    ).filter(budget_state='unknown').exclude(status__in=('queued', 'running'))
    page = unsettled.order_by('pk')
    while ids := list(page.values_list('pk', flat=True)[:100]):
        batch = list(jobs.filter(pk__in=ids).order_by('pk'))
        usage = media_usage_by_job(
            job for job in batch if job.status not in {'queued', 'running', 'pending_approval'}
            and 'budget' in job.payload and job.result.get('budget', {}).get('state') == 'unknown'
        )
        for job in batch:
            refresh_generation(job, calls=usage.get(str(job.pk)), reload_settlement=False)
        page = unsettled.filter(pk__gt=ids[-1]).order_by('pk')


def refresh_generation(job, *, calls=None, reload_settlement=True):
    if job.status == 'pending_approval' and timezone.now() - job.updated_at > GENERATION_TIMEOUT:
        result = job.result
        if 'budget' in job.payload:
            result = {**result, 'budget': settle_media_budget(job, provider_started=False)}
        update_generation(WorkspaceGeneration.objects.filter(pk=job.pk, status=job.status, updated_at=job.updated_at),
            status='cancelled', error='预算审批已过期，任务未执行。',
            result=result,
            updated_at=timezone.now(),
        )
        job.refresh_from_db()
    if job.status in {'queued', 'running'} and timezone.now() - job.updated_at > GENERATION_TIMEOUT:
        status = 'unknown' if job.status == 'running' else 'failed'
        error = (
            '生成任务超过 21 分钟未完成；供应商结果未知，不要重新派发，请先查询或对账。'
            if job.status == 'running' else '生成任务排队超时，未调用供应商。'
        )
        result = job.result
        if 'budget' in job.payload:
            result = {**result, 'budget': {**job.payload['budget'],
                                          'state': 'unknown' if job.status == 'running' else 'released'}}
        # Do not overwrite a completion that raced this status query.
        update_generation(WorkspaceGeneration.objects.filter(pk=job.pk, status=job.status, updated_at=job.updated_at),
            status=status, error=error, result=result, updated_at=timezone.now())
        job.refresh_from_db()
    if (job.status not in {'queued', 'running'} and 'budget' in job.payload
            and job.result.get('budget', {}).get('state') == 'unknown'):
        budget = settle_media_budget(job, provider_started=True, calls=calls)
        if budget['state'] == 'settled':
            update_generation(WorkspaceGeneration.objects.filter(pk=job.pk, status=job.status, updated_at=job.updated_at),
                result={**job.result, 'budget': budget}, updated_at=timezone.now())
            if reload_settlement:
                job.refresh_from_db()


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

    def read_output():
        with path.open('rb') as handle:
            yield from iter(lambda: handle.read(65536), b'')

    fingerprint = hashlib.sha256(
        json.dumps(['workspace_generation', str(job.pk), media_type, relative]).encode()
    ).hexdigest()
    output_name = job.payload.get('output_name')
    prior = WorkspaceFileCommit.objects.filter(session=session, request_id=job.pk).first() if output_name else None
    if prior and prior.fingerprint != fingerprint:
        raise workspace.WorkspaceConflict('生成工件已绑定到不同的媒体文件。')
    if not output_name or (prior and (prior.staged or prior.receipt)):
        if prior:
            name = (prior.receipt or prior.staged)['path']
        info = workspace.commit_file(session, name, read_output, '', job.pk, fingerprint)
    else:
        for version in count(1):
            suffix = '' if version == 1 else f'-v{version}'
            try:
                info = workspace.commit_file(session, f'{output_name}{suffix}{extension}', read_output, '', job.pk, fingerprint)
            except workspace.WorkspaceConflict:
                continue
            break
    return {'path': info['path'], 'version': info['version'], 'mime': info['mime'],
            'size': info['size'], 'model': job.payload['model']}


def execute_generation(job_id):
    from apps.workflows.node_executors.execute_image_generation import execute_image_generation
    from apps.workflows.node_executors.execute_video_generation import execute_video_generation

    now = timezone.now()
    queued = WorkspaceGeneration.objects.filter(pk=job_id, status='queued')
    if not update_generation(queued.filter(updated_at__gte=now - GENERATION_TIMEOUT),
        status='running', updated_at=now,
    ):
        expired = queued.filter(updated_at__lt=now - GENERATION_TIMEOUT).first()
        if expired is not None:
            refresh_generation(expired)
        return
    job = WorkspaceGeneration.objects.select_related('session').get(pk=job_id)
    provider_started = False
    try:
        session = job.session
        if (not session.user.is_active or session.project_id and session.project.user_id != session.user_id
                or not accepts_run_operations(session, job.run_id)):
            job.status = 'cancelled'
            job.error = '提交任务的会话执行已结束，尚未启动的生成已取消。'
            return
        payload = {k: v for k, v in job.payload.items() if k not in {
            'reference_paths', 'fingerprint', 'input_snapshot', 'request_fingerprint', 'budget', 'budget_decision', 'output_name'}}
        provider = ModelProvider.objects.filter(pk=payload['model'], provider_type=job.kind, is_active=True).first()
        if provider is None:
            raise MCPToolError('所选模型已停用，请重新选择；未切换到其他模型。')
        model_snapshot = job.payload.get('input_snapshot', {}).get('model')
        if model_snapshot and model_snapshot != {'id': str(provider.pk), 'model_name': provider.model_name,
                'executor_class': provider.executor_class, 'updated_at': provider.updated_at.isoformat()}:
            raise MCPToolError('模型配置已变化；原任务未调用供应商，请核对配置后明确重新生成。')
        versions = job.payload.get('input_snapshot', {}).get('reference_versions', {})
        images = [_image_input(session, path, versions.get(path)) for path in job.payload['reference_paths']]
        provider_started = True
        is_image = job.kind == 'text2image'
        with audit_context(
            user_id=session.user_id, project_id=str(session.project_id) if session.project_id else None,
            source='mcp', stage_type='workspace_image' if is_image else 'workspace_video',
            job_id=str(job.id), session_id=str(session.id), agent_run_id=job.run_id,
            request_id=job.request_id,
        ):
            if is_image:
                payload['images'] = images
                result = execute_image_generation(payload, user_id=session.user_id)
            else:
                payload['image_urls'] = images
                result = execute_video_generation(payload, user_id=session.user_id)
        url = (result.get('normalized_output') or {}).get('image_url' if is_image else 'video_url')
        job.result = _save_output(session, url, job)
        job.result['input_snapshot'] = job.payload.get('input_snapshot', {})
        job.status = 'succeeded'
    except MCPToolError as exc:
        job.status, job.error = 'failed', str(exc)
    except Exception as exc:
        job.status = 'failed'
        job.error = _generation_error(exc) + ' 不要自动重试付费生成；确认重试时使用新 request_id。'
        logger.warning('Workspace media job %s failed: %s', job.id, type(exc).__name__)
    finally:
        with transaction.atomic():
            WorkspaceSession.objects.select_for_update().get(pk=job.session_id)
            current = WorkspaceGeneration.objects.select_for_update().get(pk=job.pk)
            if 'budget' in job.payload:
                current_budget = current.result.get('budget', {})
                job.result['budget'] = (
                    current_budget if current_budget.get('state') == 'settled'
                    else settle_media_budget(job, provider_started)
                )
            job.save(update_fields=['status', 'result', 'error', 'updated_at'])
            record_transition(job, current.status)
