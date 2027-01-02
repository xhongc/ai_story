from django.shortcuts import get_object_or_404
import json
import logging
import re
import uuid
from datetime import date
from time import monotonic, sleep

import requests

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken

from apps.models.models import ModelProvider
from apps.models.opencode_config import OpencodeConfigSyncService
from apps.users.models import UserPreference

from .services.builtin_models import BuiltinAgentModelRegistry
from .services.canvas_run import execute_canvas_events, expire_background_runs
from .services.gateway import AgentGateway
from .services.session_manager import AgentSessionManager
from .services.workspace import scope_session_id
from .services.working_context import canvas_working_context, comic_working_context

logger = logging.getLogger(__name__)
ASSISTANT_MODEL_PREFERENCE_KEY = 'assistant_model_provider_id'
SERVICE_CUTOFF_DATE = date(2027, 12, 30)


def _service_expired():
    cutoff = getattr(settings, 'SERVICE_CUTOFF_DATE', SERVICE_CUTOFF_DATE)
    return timezone.localdate() > cutoff


def _service_expired_response():
    return JsonResponse(
        {
            'error': '服务已到期，暂不可用',
            'code': 'service_expired',
        },
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
        json_dumps_params={'ensure_ascii': False},
    )


class ExpiringAgentAPIView(APIView):
    def dispatch(self, request, *args, **kwargs):
        if _service_expired():
            return _service_expired_response()
        return super().dispatch(request, *args, **kwargs)


def _is_supported_assistant_model(provider_id, require_opencode_support=False):
    normalized_provider_id = (provider_id or '').strip()
    if not normalized_provider_id:
        return True

    if BuiltinAgentModelRegistry.is_valid_selection(normalized_provider_id):
        return True

    try:
        provider = ModelProvider.objects.filter(
            id=normalized_provider_id,
            provider_type='llm',
            is_active=True,
        ).first()
    except (ValidationError, ValueError, TypeError):
        return False

    if not provider:
        return False

    if require_opencode_support and not OpencodeConfigSyncService.is_supported_provider(provider):
        return False
    return True


def _normalize_assistant_model_provider_id(provider_id, require_opencode_support=False):
    normalized_provider_id = (provider_id or '').strip()
    if not normalized_provider_id:
        return ''
    if _is_supported_assistant_model(
        normalized_provider_id,
        require_opencode_support=require_opencode_support,
    ):
        return normalized_provider_id
    return ''


class AgentStreamAuthMixin:
    def _authenticate_stream_user(self, request):
        token = (request.query_params.get('access_token') or '').strip()
        if not token:
            return None

        try:
            access_token = AccessToken(token)
            user_id = access_token.get('user_id')
            if not user_id:
                return None
            return get_user_model().objects.filter(id=user_id).first()
        except Exception:
            return None


class AgentSessionInitView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        scope_key = (request.data.get('scope_key') or '').strip()
        if request.data.get('recover_only') is True:
            return Response({'active_run': self._recover_canvas_run(request.user, scope_key)})
        route_name = (request.data.get('route_name') or '').strip()
        route_params = request.data.get('route_params') or {}
        ui_context = request.data.get('ui_context') or {}
        selected_model_provider_id = (request.data.get('selected_model_provider_id') or '').strip()
        if not selected_model_provider_id:
            selected_model_provider_id = self._get_persisted_model_provider_id(request.user)

        if not scope_key:
            return Response({'error': '缺少 scope_key'}, status=status.HTTP_400_BAD_REQUEST)

        if not _is_supported_assistant_model(selected_model_provider_id):
            return Response({'error': '所选助手模型不可用'}, status=status.HTTP_400_BAD_REQUEST)

        manager = AgentSessionManager()
        _, created = manager.init_session(
            user_id=request.user.id,
            scope_key=scope_key,
            route_name=route_name,
            route_params=route_params,
            ui_context=ui_context,
            selected_model_provider_id=selected_model_provider_id,
        )

        return Response({
            'scope_key': scope_key,
            'created': created,
            'selected_model_provider_id': selected_model_provider_id,
            'stream_url': f'/api/v1/agent/session/{scope_key}/stream/',
        })

    @staticmethod
    def _recover_canvas_run(user, scope_key):
        if not scope_key.startswith('linknow:studio_chat:'):
            return None
        from .models import CanvasAgentRun

        rows = CanvasAgentRun.objects.filter(user=user, scope_key=scope_key, dismissed=False)
        run = rows.order_by('-created_at', '-pk').first()
        if not run or not run.request.get('background'):
            return None
        if run.status in ('queued', 'running', 'stop_requested'):
            expire_background_runs(rows.filter(pk=run.pk))
            run.refresh_from_db(fields=['status'])
        context = run.request['working_context']
        return {'id': run.pk, 'status': run.status, 'text': run.request['text'],
                'surface': context['surface'], 'director_node_id': context.get('director_node_id')}

    @staticmethod
    def _get_persisted_model_provider_id(user):
        preference = UserPreference.objects.filter(
            user=user,
            key=ASSISTANT_MODEL_PREFERENCE_KEY,
        ).first()
        return _normalize_assistant_model_provider_id(preference.value if preference else '')


class AgentSessionMessageView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, scope_key):
        text = (request.data.get('text') or '').strip()
        ui_context = request.data.get('ui_context') or {}
        selected_model_provider_id = (request.data.get('selected_model_provider_id') or '').strip()
        if not text:
            return Response({'error': '缺少 text'}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(ui_context, dict):
            return Response({'error': 'ui_context 必须是对象'}, status=status.HTTP_400_BAD_REQUEST)

        if not _is_supported_assistant_model(selected_model_provider_id):
            return Response({'error': '所选助手模型不可用'}, status=status.HTTP_400_BAD_REQUEST)

        create_canvas = request.data.get('authorize_canvas_create', False)
        create_project = request.data.get('authorize_project_create', False)
        if type(create_project) is not bool:
            return Response({'error': '项目创建授权必须是布尔值'}, status=400)
        edit_project = request.data.get('authorize_project_metadata', False)
        edit_bindings = request.data.get('authorize_project_asset_bindings', False)
        if type(edit_bindings) is not bool:
            return Response({'error': '资产绑定授权必须是布尔值'}, status=400)
        if type(edit_project) is not bool:
            return Response({'error': '项目编辑授权必须是布尔值'}, status=400)
        if type(create_canvas) is not bool:
            return Response({'error': '画布创建授权必须是布尔值'}, status=400)
        if scope_session_id(scope_key):
            if edit_bindings:
                return Response({'error': '资产绑定授权仅用于画布对话'}, status=400)
            if create_project:
                return Response({'error': '项目创建授权仅用于画布对话'}, status=400)
            if edit_project:
                return Response({'error': '项目编辑授权仅用于画布对话'}, status=400)
            if create_canvas:
                return Response({'error': '画布创建授权仅用于画布对话'}, status=400)
            if request.data.get('image_batch_authorization') is not None:
                return Response({'error': '图片批次授权仅用于画布对话'}, status=400)
            return self._start_workspace(request, scope_key, text, ui_context, selected_model_provider_id)

        working_context = None
        if 'working_context' in request.data:
            working_context = canvas_working_context(
                request.user, scope_key, request.data['working_context'], selected_model_provider_id)
            if working_context.get('draft_id') and any(request.data.get(key) is not None for key in (
                'node_execution_authorization', 'image_batch_authorization',
            )):
                return Response({'error': '分享草稿的对话无法同时授权付费执行。'}, status=400)
            ui_context = {'canvas_id': working_context['canvas_id'], 'app': 'linknow',
                          'scene': 'canvas_creation'}

        if create_canvas and (not working_context or working_context['surface'] != 'canvas'
                              or working_context.get('draft_id')):
            return Response({'error': '画布创建授权需要当前画布上下文'}, status=400)
        if edit_project and (not working_context or working_context['surface'] != 'canvas'
                             or working_context.get('draft_id')):
            return Response({'error': '项目编辑授权需要当前画布上下文'}, status=400)

        if edit_bindings and (not working_context or working_context['surface'] != 'canvas'
                              or working_context.get('draft_id')):
            return Response({'error': '资产绑定授权需要当前画布上下文'}, status=400)
        node_execution_authorization = None
        if create_project and (not working_context or working_context['surface'] != 'canvas'
                               or working_context.get('draft_id')):
            return Response({'error': '项目创建授权需要当前画布上下文'}, status=400)
        if request.data.get('node_execution_authorization') is not None:
            from apps.workflows.state_auth import prepare_execution_authorization
            node_execution_authorization = prepare_execution_authorization(
                request.user, ui_context.get('canvas_id'), request.data['node_execution_authorization'])

        image_batch_authorization = None
        if request.data.get('image_batch_authorization') is not None:
            if node_execution_authorization:
                return Response({'error': '同一轮只能选择一种执行授权'}, status=400)
            from apps.workflows.state_auth import prepare_image_batch_authorization
            image_batch_authorization = prepare_image_batch_authorization(
                request.user, ui_context.get('canvas_id'), request.data['image_batch_authorization'])

        manager = AgentSessionManager()
        session, _ = manager.init_session(
            user_id=request.user.id,
            scope_key=scope_key,
            route_name=(request.data.get('route_name') or '').strip(),
            route_params=request.data.get('route_params') or {},
            ui_context=ui_context,
            selected_model_provider_id=selected_model_provider_id,
        )
        from apps.workflows.state_auth import activate
        stream_token = uuid.uuid4().hex
        effective_model = selected_model_provider_id or session.get('selected_model_provider_id') or ''
        if working_context:
            working_context['assistant_model'] = effective_model
        stream_payload = {
            'project_metadata_authorized': edit_project,
            'project_asset_bindings_authorized': edit_bindings,
            'canvas_create_request_id': stream_token if create_canvas else None,
            'project_create_request_id': stream_token if create_project else None,
            'node_execution_authorization': node_execution_authorization,
            'image_batch_authorization': image_batch_authorization,
            'scope_key': scope_key,
            'user_id': request.user.id,
            'text': text,
            'run_id': stream_token,
            'working_context': working_context,
            'route_name': session.get('route_name'),
            'route_params': session.get('route_params'),
            'ui_context': ui_context or session.get('ui_context') or {},
            'selected_model_provider_id': effective_model,
        }
        if working_context and settings.AGENT_CANVAS_BACKGROUND:
            from .models import CanvasAgentRun

            stream_payload['background'] = True
            runs = CanvasAgentRun.objects.filter(user=request.user, request__background=True)
            expire_background_runs(runs)
            with transaction.atomic():
                get_user_model().objects.select_for_update().only('pk').get(pk=request.user.pk)
                active = runs.filter(status__in=('queued', 'running', 'stop_requested'))
                if active.count() >= settings.AGENT_CANVAS_MAX_ACTIVE_PER_USER:
                    return Response({'error': '后台画布对话已达到并发上限，请稍后重试。'}, status=429)
                run = CanvasAgentRun.objects.create(id=stream_token, user=request.user, scope_key=scope_key,
                                                    request=stream_payload)
                activate(request.user.id, scope_key, stream_token)
                manager.append_message(request.user.id, scope_key, 'user', text)
        else:
            activate(request.user.id, scope_key, stream_token)
            manager.append_message(request.user.id, scope_key, 'user', text)
        if working_context:
            from .models import CanvasAgentRun
            if stream_payload.get('background'):
                from config.celery_app import app
                try:
                    app.send_task('apps.agent.tasks.execute_canvas_agent', args=[run.pk],
                                  task_id=run.pk, queue='agent', retry=False)
                except Exception:
                    error = 'Agent 队列暂不可用，请重试。'
                    with transaction.atomic():
                        failed = CanvasAgentRun.objects.filter(pk=run.pk, status='queued').update(
                            status='failed', result={'error': error}, updated_at=timezone.now(),
                        )
                        if failed:
                            run.events.create(payload={'type': 'error', 'message': error})
                    if failed:
                        from apps.workflows.state_auth import revoke
                        revoke(request.user.id, scope_key, run.pk)
                        return Response({'error': error}, status=503)
                return Response({'accepted': True, 'stream_token': run.pk, 'run_id': run.pk,
                                 'background': True, 'working_context': working_context})
            CanvasAgentRun.objects.create(id=stream_token, user=request.user, scope_key=scope_key,
                                          request=stream_payload)
        manager.save_stream_payload(stream_token, stream_payload)

        return Response({
            'accepted': True,
            'stream_token': stream_token,
            **({'working_context': working_context} if working_context else {}),
        })

    def _start_workspace(self, request, scope_key, text, ui_context, model_id):
        from config.celery_app import app
        from .services.workspace_run import save_run
        from .services.workspace import reference_context
        from .models import WorkspaceSession
        manager = AgentSessionManager()
        run_id = uuid.uuid4().hex
        with transaction.atomic():
            row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=scope_session_id(scope_key), user=request.user)
            request_id = request.data.get('request_id')
            from apps.workflows.state_service import fingerprint
            from .services.workspace import WorkspaceConflict
            digest = fingerprint(dict(request.data))
            if request_id:
                try:
                    request_id = str(uuid.UUID(str(request_id)))
                except (ValueError, TypeError, AttributeError):
                    return Response({'error': 'request_id 必须是 UUID'}, status=400)
                previous = (row.payload.get('message_receipts') or {}).get(request_id)
                if previous:
                    if previous['fingerprint'] != digest:
                        raise WorkspaceConflict('消息请求标识已用于其他内容')
                    return Response(previous['result'])
            references = reference_context(row, ui_context.get('references', []))
            session, _ = manager.init_session(request.user.id, scope_key,
                route_name=(request.data.get('route_name') or '').strip(),
                route_params=request.data.get('route_params') or {}, ui_context=ui_context,
                selected_model_provider_id=model_id)
            effective_model = model_id or session.get('selected_model_provider_id') or ''
            working_context = None
            if 'working_context' in request.data:
                working_context = comic_working_context(
                    row, request.data['working_context'], session, references, effective_model)
                ui_context = {'references': working_context['references']}
            manager.begin_workspace_run(request.user.id, scope_key, run_id)
            manager.append_message(request.user.id, scope_key, 'user', text,
                                   extra={'references': ui_context.get('references', [])})
            message = {'id': run_id, 'role': 'assistant', 'created_at': timezone.now().isoformat(),
                       'content': '', 'reasoning': '', 'processParts': [], 'forms': []}
            manager.update_session(request.user.id, scope_key, run={
                'id': run_id, 'status': 'queued', 'event_id': '0-0', 'message': message,
                'updated_at': timezone.now().isoformat(),
                'request': {'text': text, 'ui_context': {**ui_context, 'model_choices': session.get('models', {})},
                            'working_context': working_context,
                            'creation_settings': session.get('creation_settings', {}),
                            'max_media_jobs': settings.AGENT_MAX_MEDIA_JOBS_PER_RUN,
                            'selected_model_provider_id': effective_model},
            })
            if request_id:
                row.refresh_from_db()
                receipts = dict(row.payload.get('message_receipts') or {})
                receipts[request_id] = {'fingerprint': digest, 'result': {
                    'accepted': True, 'stream_token': run_id, 'run_id': run_id,
                    **({'working_context': working_context} if working_context else {}),
                }}
                row.payload = {**row.payload, 'message_receipts': receipts}
                row.save(update_fields=['payload', 'updated_at'])
        try:
            app.send_task('apps.agent.tasks.execute_workspace_agent',
                          args=[request.user.id, scope_key, run_id], task_id=run_id,
                          queue='agent', retry=False)
        except Exception:
            message['error'] = 'Agent 队列不可用，请检查 Redis 和 Agent worker。'
            save_run(request.user.id, scope_key, run_id, message, '0-0', 'failed', terminal=True)
            return Response({'error': message['error']}, status=503)
        return Response({'accepted': True, 'stream_token': run_id, 'run_id': run_id,
                         **({'working_context': working_context} if working_context else {})})


class AgentSessionStreamView(ExpiringAgentAPIView, AgentStreamAuthMixin):
    permission_classes = [AllowAny]

    @staticmethod
    def _error_response(message, status_code):
        return JsonResponse({'error': message}, status=status_code, json_dumps_params={'ensure_ascii': False})

    def get(self, request, scope_key):
        user = self._authenticate_stream_user(request)
        if not user:
            return self._error_response('未授权访问', status.HTTP_401_UNAUTHORIZED)

        stream_token = (request.query_params.get('stream_token') or '').strip()
        if not stream_token:
            return self._error_response('缺少 stream_token', status.HTTP_400_BAD_REQUEST)

        if scope_session_id(scope_key):
            return self._workspace_stream(request, user, scope_key, stream_token)

        manager = AgentSessionManager()
        from .models import CanvasAgentRun
        run_rows = CanvasAgentRun.objects.filter(id=stream_token, user=user, scope_key=scope_key)
        persisted = run_rows.first()
        if persisted:
            stream_payload = persisted.request
            if stream_payload.get('background'):
                return self._background_stream(request, persisted, run_rows)
        else:
            stream_payload = manager.get_stream_payload(stream_token)
        if not stream_payload:
            return self._error_response('流式令牌无效或已过期', status.HTTP_400_BAD_REQUEST)
        if stream_payload.get('user_id') != user.id or stream_payload.get('scope_key') != scope_key:
            return self._error_response('无权访问该流式会话', status.HTTP_403_FORBIDDEN)

        session = manager.snapshot_session(user.id, scope_key)
        if not session:
            return self._error_response('会话不存在', status.HTTP_404_NOT_FOUND)

        gateway = AgentGateway()

        def event_stream():
            if persisted:
                recorded = run_rows.values('status', 'result').first()
                if recorded and recorded['status'] in ('completed', 'failed', 'interrupted'):
                    result = recorded['result']
                    if result.get('content'):
                        yield f"data: {json.dumps({'type': 'message', 'role': 'assistant', 'content': result['content']}, ensure_ascii=False)}\n\n"
                    if result.get('error') or recorded['status'] == 'interrupted':
                        message = result.get('error') or '该执行已中断。'
                        yield f"data: {json.dumps({'type': 'error', 'message': message}, ensure_ascii=False)}\n\n"
                    yield f"data: {json.dumps({'type': 'done', 'status': recorded['status']})}\n\n"
                    return
            claim = manager.claim_stream if not persisted else None
            events = execute_canvas_events(
                user, scope_key, stream_token, stream_payload, session, manager, gateway,
                lambda: claim(stream_token) if claim else run_rows.filter(status='queued').update(
                    status='running', updated_at=timezone.now()),
                run_rows if persisted else None,
            )
            for event in events:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return self._sse_response(event_stream())

    @staticmethod
    def _sse_response(events):
        response = StreamingHttpResponse(events, content_type='text/event-stream; charset=utf-8')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response

    def _background_stream(self, request, run, run_rows):
        cursor = request.headers.get('Last-Event-ID') or request.query_params.get('last_event_id') or '0'
        if not re.fullmatch(r'[0-9]{1,19}', cursor):
            return self._error_response('无效的事件位置', 400)
        position = int(cursor)
        if position and (position > 2**63 - 1 or not run.events.filter(pk=position).exists()):
            return self._error_response('无效的事件位置', 400)

        def event_stream():
            position = int(cursor)
            last_heartbeat = monotonic()
            expire_background_runs(run_rows)
            while True:
                # Read status before the events so a terminal observation includes the last batch.
                recorded = run_rows.values('status', 'result').first()
                if not recorded:
                    return
                batch = list(run.events.filter(pk__gt=position).order_by('pk')[:100])
                for item in batch:
                    position = item.pk
                    yield f"id: {position}\ndata: {json.dumps(item.payload, ensure_ascii=False)}\n\n"
                if len(batch) == 100:
                    continue
                if recorded['status'] in ('completed', 'failed', 'interrupted', 'stopped'):
                    yield f"data: {json.dumps({'type': 'done', 'status': recorded['status']})}\n\n"
                    return
                if monotonic() - last_heartbeat >= 10:
                    expire_background_runs(run_rows)
                    yield ': heartbeat\n\n'
                    last_heartbeat = monotonic()
                sleep(0.5)

        return self._sse_response(event_stream())

    def _workspace_stream(self, request, user, scope_key, run_id):
        import re
        from .services.run_events import RunEvents
        manager = AgentSessionManager()
        session = manager.get_session(user.id, scope_key)
        run = session.get('run') or {}
        if run.get('id') != run_id:
            return self._error_response('执行已结束或已被后续任务替代，请刷新会话。', 409)
        cursor = request.headers.get('Last-Event-ID') or request.query_params.get('last_event_id') or ''
        if cursor and not re.fullmatch(r'[0-9]+-[0-9]+', cursor):
            return self._error_response('无效的事件位置', 400)

        def event_stream():
            events = RunEvents(run_id)
            try:
                # The DB snapshot and its cursor travel together; this also recovers expired Redis history.
                latest = manager.get_session(user.id, scope_key).get('run') or {}
                position = latest.get('event_id', '0-0')
                yield f"id: {position}\ndata: {json.dumps({'type': 'snapshot', 'run': {key: value for key, value in latest.items() if key != 'request'}}, ensure_ascii=False)}\n\n"
                while True:
                    if latest.get('id') != run_id or latest.get('status') in ('completed', 'failed', 'stopped'):
                        yield f"data: {json.dumps({'type': 'done', 'status': latest.get('status')})}\n\n"
                        return
                    batch = events.read(position)
                    for event_id, event in batch:
                        position = event_id
                        yield f"id: {event_id}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                        if event.get('type') == 'done':
                            return
                    if not batch:
                        yield ': heartbeat\n\n'
                    latest = manager.get_session(user.id, scope_key).get('run') or {}
            except Exception:
                yield 'data: {"type":"reconnect","message":"事件连接中断，正在重新连接。"}\n\n'
            finally:
                events.close()
        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream; charset=utf-8')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response


class AgentSessionFormView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, scope_key, form_id):
        manager = AgentSessionManager()
        session = manager.get_session(request.user.id, scope_key)
        if not session or not session.get('agent_session_id'):
            return Response({'error': '会话不存在'}, status=404)
        answer = request.data.get('answer')
        if not isinstance(answer, dict) or any(
            not isinstance(key, str) or not (
                isinstance(value, (str, bool, int, float)) or
                isinstance(value, list) and all(isinstance(item, str) for item in value)
            ) for key, value in answer.items()
        ):
            return Response({'error': '无效的表单答案'}, status=400)
        gateway = AgentGateway()
        gateway.bind_workspace(request.user.id, scope_key)
        try:
            gateway.reply_form(session['agent_session_id'], form_id, answer)
        except requests.HTTPError as exc:
            code = exc.response.status_code
            message = {400: '答案不符合表单要求，请检查后重试。', 404: '表单不存在或已失效。',
                       409: '表单已处理，请刷新会话。'}.get(code, '提交失败，请稍后重试。')
            return Response({'error': message}, status=code if code in (400, 404, 409) else 502)
        except requests.RequestException:
            return Response({'error': '无法连接 Agent，请稍后重试。'}, status=502)
        manager.settle_workspace_form(request.user.id, scope_key, form_id, answer)
        return Response({'status': 'answered'})


class AgentSessionUiResultView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, scope_key):
        action_id = (request.data.get('action_id') or '').strip()
        intent = (request.data.get('intent') or '').strip()
        success = bool(request.data.get('success'))
        result = request.data.get('result') or ''

        manager = AgentSessionManager()
        manager.append_message(
            request.user.id,
            scope_key,
            'tool',
            result or f'{intent or action_id} 已执行',
            extra={
                'action_id': action_id,
                'intent': intent,
                'success': success,
            }
        )
        return Response({'accepted': True})


class AgentSessionAbortView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, scope_key):
        from django.core.cache import cache
        from apps.workflows.state_auth import grant_key, revoke
        from .models import CanvasAgentRun

        workspace_id = scope_session_id(scope_key)
        run_id = cache.get(grant_key(request.user.id, scope_key)) if not workspace_id else None
        expected_run_id = request.data.get('run_id')
        if not workspace_id and expected_run_id is not None and (
            not expected_run_id or expected_run_id != run_id or not CanvasAgentRun.objects.filter(
                pk=expected_run_id, user=request.user, scope_key=scope_key, request__background=True,
            ).exists()
        ):
            return Response({'error': '该运行已被替换，请刷新会话。'}, status=409)
        background_status = None
        if run_id:
            run_rows = CanvasAgentRun.objects.filter(
                pk=run_id, user=request.user, scope_key=scope_key,
                request__background=True,
            )
            stopped = run_rows.filter(status='queued').update(status='stopped', updated_at=timezone.now())
            run_rows.filter(status='running').update(status='stop_requested', updated_at=timezone.now())
            revoke(request.user.id, scope_key, run_id)
            if stopped:
                return Response({'accepted': True, 'status': 'stopped'})
            background_status = run_rows.values_list('status', flat=True).first()
        if background_status in ('completed', 'failed', 'interrupted', 'stopped'):
            return Response({'accepted': True, 'status': background_status})
        background_running = background_status == 'stop_requested'
        manager = AgentSessionManager()
        session = manager.snapshot_session(request.user.id, scope_key)
        if workspace_id:
            with transaction.atomic():
                from .models import WorkspaceSession
                row = get_object_or_404(
                    WorkspaceSession.objects.select_for_update(), pk=workspace_id, user=request.user,
                )
                session = row.payload
                run = session.get('run') or {}
                if expected_run_id is not None and (not expected_run_id or expected_run_id != run.get('id')):
                    return Response({'error': '该运行已被替换，请刷新会话。'}, status=409)
                if not session.get('running'):
                    return Response({'accepted': True, 'status': run.get('status') or 'stopped'})
                if run:
                    run['status'] = 'stopping'
                    row.save(update_fields=['payload', 'updated_at'])
        remote_session_id = (run_rows.values_list('remote_session_id', flat=True).first() if background_running
                             else (session or {}).get('agent_session_id'))
        if remote_session_id:
            gateway = AgentGateway()
            gateway.bind_workspace(request.user.id, scope_key)
            try:
                accepted = gateway.abort_session(remote_session_id)
            except Exception:
                accepted = False
                if workspace_id:
                    return Response({'error': '停止请求失败，请稍后重试。'}, status=503)
        if background_running:
            current_status = run_rows.values_list('status', flat=True).first()
            if current_status in ('completed', 'failed', 'interrupted', 'stopped'):
                return Response({'accepted': True, 'status': current_status})
            if remote_session_id and not accepted:
                return Response({'error': '运行服务未接受停止请求，请稍后重试。'}, status=503)
            return Response({'accepted': True, 'status': 'stop_requested'}, status=202)
        if session and workspace_id and session.get('run'):
            from .services.workspace_run import save_run
            from .services.run_events import RunEvents
            run = session['run']
            save_run(request.user.id, scope_key, run['id'], run['message'],
                     run.get('event_id', '0-0'), 'stopped', terminal=True)
            events = RunEvents(run['id'])
            try:
                events.publish({'type': 'done', 'status': 'stopped'})
            except Exception:
                logger.warning('推送停止事件失败', exc_info=True)
            finally:
                events.close()
        if session:
            manager.finish_workspace_run(request.user.id, scope_key, session.get('run_id'))
        return Response({'accepted': True})


class AgentSessionClearView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, scope_key):
        from apps.workflows.state_auth import revoke
        revoke(request.user.id, scope_key)
        manager = AgentSessionManager()
        session = manager.snapshot_session(request.user.id, scope_key)
        if scope_session_id(scope_key) and session and session.get('running'):
            return Response({'error': '请先停止当前执行，再清空会话。'}, status=409)
        remote_session_id = (session or {}).get('agent_session_id')
        if remote_session_id:
            gateway = AgentGateway()
            gateway.bind_workspace(request.user.id, scope_key)
            try:
                gateway.abort_session(remote_session_id)
            except Exception:
                logger.warning('推送停止事件失败', exc_info=True)

        from .models import CanvasAgentRun
        CanvasAgentRun.objects.filter(user=request.user, scope_key=scope_key, dismissed=False).update(dismissed=True)
        manager.clear_session(request.user.id, scope_key)
        return Response({'accepted': True})


class AgentModelListView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        gateway = AgentGateway()
        runtime_provider_map = gateway.fetch_runtime_provider_map_safe()
        queryset = ModelProvider.objects.filter(
            provider_type='llm',
            is_active=True,
        ).order_by('-priority', '-created_at')
        queryset = [item for item in queryset if OpencodeConfigSyncService.is_supported_provider(item)]

        builtin_models = []
        for item in BuiltinAgentModelRegistry.list_models(provider_map=runtime_provider_map):
            runtime_status = gateway.get_runtime_model_status(
                item['provider_id'],
                item['model_id'],
                provider_map=runtime_provider_map,
            )
            builtin_models.append({
                **item,
                **runtime_status,
            })

        selected_model_provider_id = AgentSessionInitView._get_persisted_model_provider_id(request.user)
        return Response({
            'count': len(queryset) + len(builtin_models),
            'selected_model_provider_id': selected_model_provider_id,
            'results': [
                {
                    'id': str(item.id),
                    'name': item.name,
                    'model_name': item.model_name,
                    'api_url': item.api_url,
                    **gateway.get_selection_runtime_status(
                        str(item.id),
                        provider_map=runtime_provider_map,
                    ),
                }
                for item in queryset
            ] + builtin_models,
        })

    def post(self, request):
        selected_model_provider_id = (request.data.get('selected_model_provider_id') or '').strip()
        if not selected_model_provider_id:
            return Response({'error': '缺少 selected_model_provider_id'}, status=status.HTTP_400_BAD_REQUEST)

        if not _is_supported_assistant_model(selected_model_provider_id, require_opencode_support=True):
            return Response({'error': '所选助手模型不可用'}, status=status.HTTP_400_BAD_REQUEST)

        gateway = AgentGateway()
        runtime_status = gateway.get_selection_runtime_status(selected_model_provider_id)
        if not runtime_status['runtime_available']:
            if runtime_status['runtime_status'] == 'restart_required':
                return Response({'error': '所选助手模型尚未被 opencode serve 加载，请重启 opencode serve 后重试。'}, status=status.HTTP_400_BAD_REQUEST)
            return Response({'error': '暂时无法确认所选助手模型的运行时状态，请稍后重试。'}, status=status.HTTP_400_BAD_REQUEST)

        UserPreference.objects.update_or_create(
            user=request.user,
            key=ASSISTANT_MODEL_PREFERENCE_KEY,
            defaults={'value': selected_model_provider_id},
        )
        return Response({'accepted': True, 'selected_model_provider_id': selected_model_provider_id})
