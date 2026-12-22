from django.shortcuts import get_object_or_404
import json
import uuid
from datetime import date
from urllib.parse import quote

import requests

from django.contrib.auth import get_user_model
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
from .services.context_builder import AgentContextBuilder
from .services.gateway import AgentGateway
from .services.session_manager import AgentSessionManager
from .services.workspace import scope_session_id

ASSISTANT_MODEL_PREFERENCE_KEY = 'assistant_model_provider_id'
SERVICE_CUTOFF_DATE = date(2026, 12, 30)


def _service_expired():
    return timezone.localdate() > SERVICE_CUTOFF_DATE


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

        if scope_session_id(scope_key):
            return self._start_workspace(request, scope_key, text, ui_context, selected_model_provider_id)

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
        activate(request.user.id, scope_key, stream_token)
        if scope_session_id(scope_key):
            manager.begin_workspace_run(request.user.id, scope_key, stream_token)
            ui_context = {**ui_context, 'model_choices': session.get('models', {})}
        manager.append_message(request.user.id, scope_key, 'user', text)
        manager.save_stream_payload(stream_token, {
            'scope_key': scope_key,
            'user_id': request.user.id,
            'text': text,
            'run_id': stream_token,
            'ui_context': ui_context or session.get('ui_context') or {},
            'selected_model_provider_id': selected_model_provider_id or session.get('selected_model_provider_id') or '',
        })

        return Response({
            'accepted': True,
            'stream_token': stream_token,
        })

    def _start_workspace(self, request, scope_key, text, ui_context, model_id):
        from config.celery_app import app
        from .services.workspace_run import save_run
        from .services.workspace import reference_context
        from .models import WorkspaceSession
        row = get_object_or_404(WorkspaceSession, pk=scope_session_id(scope_key), user=request.user)
        reference_context(row, ui_context.get('references', []))
        manager = AgentSessionManager()
        run_id = uuid.uuid4().hex
        with transaction.atomic():
            session, _ = manager.init_session(request.user.id, scope_key,
                route_name=(request.data.get('route_name') or '').strip(),
                route_params=request.data.get('route_params') or {}, ui_context=ui_context,
                selected_model_provider_id=model_id)
            manager.begin_workspace_run(request.user.id, scope_key, run_id)
            manager.append_message(request.user.id, scope_key, 'user', text,
                                   extra={'references': ui_context.get('references', [])})
            message = {'id': run_id, 'role': 'assistant', 'content': '', 'reasoning': '', 'processParts': [], 'forms': []}
            manager.update_session(request.user.id, scope_key, run={
                'id': run_id, 'status': 'queued', 'event_id': '0-0', 'message': message,
                'updated_at': timezone.now().isoformat(),
                'request': {'text': text, 'ui_context': {**ui_context, 'model_choices': session.get('models', {})},
                            'selected_model_provider_id': model_id or session.get('selected_model_provider_id') or ''},
            })
        try:
            app.send_task('apps.agent.tasks.execute_workspace_agent',
                          args=[request.user.id, scope_key, run_id], task_id=run_id,
                          queue='agent', retry=False)
        except Exception:
            message['error'] = 'Agent 队列不可用，请检查 Redis 和 Agent worker。'
            save_run(request.user.id, scope_key, run_id, message, '0-0', 'failed', terminal=True)
            return Response({'error': message['error']}, status=503)
        return Response({'accepted': True, 'stream_token': run_id, 'run_id': run_id})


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
        stream_payload = manager.get_stream_payload(stream_token)
        if not stream_payload:
            return self._error_response('流式令牌无效或已过期', status.HTTP_400_BAD_REQUEST)
        if stream_payload.get('user_id') != user.id or stream_payload.get('scope_key') != scope_key:
            return self._error_response('无权访问该流式会话', status.HTTP_403_FORBIDDEN)

        session = manager.snapshot_session(user.id, scope_key)
        if not session:
            return self._error_response('会话不存在', status.HTTP_404_NOT_FOUND)

        context_builder = AgentContextBuilder()
        gateway = AgentGateway()
        gateway.bind_workspace(user.id, scope_key)

        def event_stream():
            final_message = ''
            extra = {'reasoning': '', 'processParts': [], 'forms': []}
            run_error = ''
            workspace_id = scope_session_id(scope_key)
            run_id = stream_payload.get('run_id')
            if not manager.workspace_run_active(user.id, scope_key, run_id):
                yield 'data: {"type":"error","message":"该执行已经停止或结束"}\n\n'
                return
            session['run_id'] = run_id
            try:
                context = context_builder.build(
                    user=user,
                    scope_key=scope_key,
                    route_name=session.get('route_name') or '',
                    route_params=session.get('route_params') or {},
                    ui_context=stream_payload.get('ui_context') or session.get('ui_context') or {},
                )

                if context.get('scene') == 'canvas_creation' and (context.get('entities') or {}).get('canvas_id'):
                    from apps.workflows.state_auth import issue_token
                    state_token = issue_token(user, context['entities']['canvas_id'], scope_key, run_id)
                    if state_token:
                        context['state_token'] = state_token

                for event in gateway.stream_response(
                    session=session,
                    user_message=stream_payload.get('text') or '',
                    context=context,
                    ui_context=stream_payload.get('ui_context') or session.get('ui_context') or {},
                    selected_model_provider_id=stream_payload.get('selected_model_provider_id') or session.get('selected_model_provider_id') or '',
                    manager=manager,
                    user_id=user.id,
                    scope_key=scope_key,
                ):
                    if context.get('state_token'):
                        # The token is a tool credential, never a user-visible process detail.
                        token = context['state_token']
                        event = json.loads(json.dumps(event, ensure_ascii=False).replace(token, '[状态授权已省略]'))
                    if event.get('type') == 'reasoning':
                        extra['reasoning'] = ('' if event.get('replace') else extra['reasoning']) + (event.get('content') or '')
                    if event.get('type') == 'tool_call':
                        part = event.get('part') or {}
                        part_id = part.get('id')
                        existing = next((item for item in extra['processParts'] if item.get('id') == part_id), {})
                        updated = {**existing, **part, 'tool': event.get('tool'), 'status': event.get('status')}
                        extra['processParts'] = [item for item in extra['processParts'] if item.get('id') != part_id] + [updated]
                    if event.get('type') == 'form':
                        form = event['form']
                        existing = next((item for item in extra['forms'] if item['id'] == form['id']), {})
                        extra['forms'] = [item for item in extra['forms'] if item['id'] != form['id']] + [{**existing, **form}]
                        if workspace_id:
                            manager.update_session(user.id, scope_key, pending_forms=[item for item in extra['forms'] if item['state']['status'] == 'pending'])
                    if workspace_id and event.get('type') == 'error':
                        run_error = event.get('message') or 'Agent 执行失败。'
                    if workspace_id and event.get('type') == 'token':
                        final_message += event.get('content') or ''
                    if event.get('type') == 'message':
                        final_message = event.get('content') or ''
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except Exception as exc:
                message = 'Agent 执行失败，请检查模型和运行时配置。' if workspace_id else str(exc)
                run_error = message
                yield f"data: {json.dumps({'type': 'error', 'message': message}, ensure_ascii=False)}\n\n"
            finally:
                # Revoke before saving history: a cache/history failure must not leave a write grant active.
                from apps.workflows.state_auth import revoke
                revoke(user.id, scope_key, run_id)
                if final_message or run_error or any(extra.values()):
                    manager.append_message(user.id, scope_key, 'assistant', final_message or run_error, extra=extra)
                manager.finish_workspace_run(user.id, scope_key, run_id)
                manager.delete_stream_payload(stream_token)

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream; charset=utf-8')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response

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
        path = f"/api/session/{quote(session['agent_session_id'], safe='')}/form/{quote(form_id, safe='')}"
        try:
            gateway._v2_request('POST', path + '/reply', json={'answer': answer})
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
        from apps.workflows.state_auth import revoke
        revoke(request.user.id, scope_key)
        manager = AgentSessionManager()
        session = manager.snapshot_session(request.user.id, scope_key)
        if session and scope_session_id(scope_key) and session.get('run') and session.get('running'):
            with transaction.atomic():
                from .models import WorkspaceSession
                row = WorkspaceSession.objects.select_for_update().get(pk=scope_session_id(scope_key), user=request.user)
                if row.payload.get('run_id') == session.get('run_id'):
                    row.payload['run']['status'] = 'stopping'
                    row.save(update_fields=['payload', 'updated_at'])
                    session = row.payload
        remote_session_id = (session or {}).get('agent_session_id')
        if remote_session_id:
            gateway = AgentGateway()
            gateway.bind_workspace(request.user.id, scope_key)
            try:
                gateway.abort_session(remote_session_id)
            except Exception:
                if scope_session_id(scope_key):
                    return Response({'error': '停止请求失败，请稍后重试。'}, status=503)
        if session and scope_session_id(scope_key) and session.get('run'):
            from .services.workspace_run import save_run
            from .services.run_events import RunEvents
            run = session['run']
            save_run(request.user.id, scope_key, run['id'], run['message'],
                     run.get('event_id', '0-0'), 'stopped', terminal=True)
            events = RunEvents(run['id'])
            try:
                events.publish({'type': 'done', 'status': 'stopped'})
            except Exception:
                pass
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
                pass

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
