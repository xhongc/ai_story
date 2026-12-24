import json
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.db.models import Q
from rest_framework.exceptions import APIException

from .context_builder import AgentContextBuilder
from .working_context import canvas_working_context, load_shared_draft

QUEUE_TIMEOUT = timedelta(minutes=5)
RUN_HARD_LIMIT_SECONDS = 3550
RUN_EXPIRY = timedelta(seconds=RUN_HARD_LIMIT_SECONDS + 20)


def expire_background_runs(rows=None):
    from apps.workflows.state_auth import revoke
    from ..models import CanvasAgentRun

    now = timezone.now()
    if rows is None:
        rows = CanvasAgentRun.objects.filter(request__background=True)
    expired = rows.filter(
        Q(status='queued', updated_at__lte=now - QUEUE_TIMEOUT)
        | Q(status__in=('running', 'stop_requested'), updated_at__lte=now - RUN_EXPIRY)
    )
    for run in expired.only('id', 'status', 'scope_key', 'user_id').iterator():
        message = ('Agent 排队超时，请重新发起。' if run.status == 'queued'
                   else 'Agent 执行已中断，请检查画布和任务记录后再决定是否重试。')
        with transaction.atomic():
            if not expired.filter(pk=run.pk, status=run.status).update(
                status='interrupted', result={'error': message}, updated_at=now,
            ):
                continue
            run.events.create(payload={'type': 'error', 'message': message})
        revoke(run.user_id, run.scope_key, run.pk)


def execute_background_run(run_id):
    from apps.workflows.state_auth import revoke
    from ..models import CanvasAgentRun
    from .gateway import AgentGateway
    from .session_manager import AgentSessionManager

    rows = CanvasAgentRun.objects.filter(pk=run_id)
    run = rows.select_related('user').first()
    if not run or not run.request.get('background'):
        return
    now = timezone.now()
    if not rows.filter(status='queued', updated_at__gt=now - QUEUE_TIMEOUT).update(
        status='running', updated_at=now,
    ):
        expire_background_runs(rows)
        return
    manager = AgentSessionManager()
    try:
        session = manager.snapshot_session(run.user_id, run.scope_key)
        if not session or not run.user.is_active:
            return
        session['agent_session_id'] = run.remote_session_id
        session['background_canvas_run'] = True
        events = execute_canvas_events(run.user, run.scope_key, run_id, run.request, session,
                                       manager, AgentGateway(), lambda: True, rows)
        try:
            for event in events:
                if event['type'] != 'done':
                    run.events.create(payload=event)
        finally:
            events.close()
    finally:
        revoke(run.user_id, run.scope_key, run_id)
        rows.filter(status='running').update(status='interrupted', updated_at=timezone.now())
        rows.filter(status='stop_requested').update(status='stopped', updated_at=timezone.now())


def execute_canvas_events(user, scope_key, stream_token, stream_payload, session, manager, gateway, claim, run_rows=None):
    final_message = ''
    extra = {'reasoning': '', 'processParts': [], 'forms': []}
    run_error = ''
    run_id = stream_payload.get('run_id')
    if not manager.workspace_run_active(user.id, scope_key, run_id):
        yield {"type":"error","message":"该执行已经停止或结束"}
        return
    if not claim():
        yield {"type":"error","message":"该执行已由另一个连接启动"}
        return
    session['run_id'] = run_id
    completed = False
    try:
        working_context = stream_payload.get('working_context')
        if working_context:
            working_context = canvas_working_context(
                user, scope_key, working_context, working_context['assistant_model'])
        run_ui = stream_payload.get('ui_context') or {}
        context = AgentContextBuilder().build(
            user=user,
            scope_key=scope_key,
            route_name=stream_payload.get('route_name', session.get('route_name')) or '',
            route_params={} if working_context else stream_payload.get('route_params', session.get('route_params')) or {},
            ui_context=run_ui,
            working_context=working_context,
        )
        if working_context and working_context.get('draft_id'):
            context['shared_draft'] = load_shared_draft(user, working_context)

        if context.get('scene') == 'canvas_creation' and (context.get('entities') or {}).get('canvas_id'):
            from apps.workflows.state_auth import issue_token, token_reference
            state_token = issue_token(user, context['entities']['canvas_id'], scope_key, run_id)
            if state_token:
                context['state_token'] = token_reference(state_token)
                if stream_payload.get('project_asset_bindings_authorized'):
                    context['project_asset_bindings_authorized'] = True
                if stream_payload.get('project_metadata_authorized'):
                    context['project_metadata_authorized'] = True
                if stream_payload.get('canvas_create_request_id'):
                    context['canvas_create_authorized'] = True
                if stream_payload.get('project_create_request_id'):
                    context['project_create_authorized'] = True
                context['node_execution_authorization'] = stream_payload.get('node_execution_authorization')
                batch = stream_payload.get('image_batch_authorization')
                if batch:
                    context['image_batch_authorization'] = {
                        key: batch[key] for key in ('node_id', 'count', 'base_revision')
                    }

        for event in gateway.stream_response(
            session=session,
            user_message=stream_payload.get('text') or '',
            context=context,
            ui_context=run_ui,
            selected_model_provider_id=stream_payload.get('selected_model_provider_id') or session.get('selected_model_provider_id') or '',
            manager=manager,
            user_id=user.id,
            scope_key=scope_key,
        ):
            if event.get('type') == 'done' and event.get('status') == 'interrupted':
                yield event
                return
            if not manager.workspace_run_active(user.id, scope_key, run_id):
                if stream_payload.get('background'):
                    continue
                return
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
            if event.get('type') == 'message':
                final_message = event.get('content') or ''
            if event.get('type') == 'error':
                run_error = event.get('message') or 'Agent 执行失败。'
            if event.get('type') == 'done':
                completed = not run_error
            yield event
    except Exception as exc:
        if isinstance(exc, APIException) and isinstance(exc.detail, dict):
            message = str(exc.detail.get('detail') or exc)
        else:
            message = str(exc)
        run_error = message
        yield {'type': 'error', 'message': message}
    finally:
        # Revoke before saving history: a cache/history failure must not leave a write grant active.
        from apps.workflows.state_auth import revoke
        revoke(user.id, scope_key, run_id)
        if run_rows is not None:
            result = {'content': final_message, 'error': run_error, **extra}
            run_rows.filter(status='running').update(
                status='completed' if completed else 'failed' if run_error else 'interrupted',
                result=result,
                updated_at=timezone.now(),
            )
            run_rows.filter(status='stop_requested').update(
                status='stopped', result=result,
                updated_at=timezone.now(),
            )
        if final_message or run_error or any(extra.values()):
            manager.append_message(user.id, scope_key, 'assistant', final_message or run_error, extra=extra)
        manager.delete_stream_payload(stream_token)
