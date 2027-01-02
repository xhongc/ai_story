"""Workspace execution belongs to the worker; HTTP connections only observe it."""
import json
import logging
import random
import time
from copy import deepcopy

from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.utils import timezone

from apps.agent.models import WorkspaceSession
from .context_builder import AgentContextBuilder
from .gateway import AgentGateway
from .opencode_runtime import AgentRuntimeError
from .run_events import RunEvents
from .session_manager import AgentSessionManager
from .workspace import scope_session_id

logger = logging.getLogger(__name__)


def apply_event(message, event):
    kind = event.get('type')
    if kind == 'token':
        message['content'] += event.get('content') or ''
    elif kind == 'message':
        message['content'] = event.get('content') or ''
        if event.get('next_message_suggestion'):
            message['next_message_suggestion'] = event['next_message_suggestion']
    elif kind == 'reasoning':
        message['reasoning'] = ('' if event.get('replace') else message['reasoning']) + (event.get('content') or '')
    elif kind in ('form', 'tool_call'):
        key = 'forms' if kind == 'form' else 'processParts'
        part = dict(event['form'] if kind == 'form' else event.get('part') or {})
        if kind == 'tool_call':
            part.update(id=part.get('id') or event.get('tool'), tool=event.get('tool'), status=event.get('status'))
        previous = next((item for item in message[key] if item['id'] == part['id']), None)
        if kind == 'form':
            if previous is None:
                part['text_offset'] = len(message['content'])
                event['form'] = part
                message[key].append(part)
            else:
                message[key] = [{**item, **part} if item['id'] == part['id'] else item for item in message[key]]
        else:
            message[key] = [item for item in message[key] if item['id'] != part['id']] + [{**(previous or {}), **part}]
    elif kind == 'error':
        message['error'] = event.get('message') or 'Agent 执行失败。'


def save_run(user_id, scope_key, run_id, message, event_id, status, terminal=False, expected_status=None):
    # SQLite ignores select_for_update. Retry the entire transaction after
    # rollback so a read-to-write lock upgrade gets a fresh snapshot, including
    # any stop/replacement committed while we were waiting. Never replay Agent IO.
    for attempt in range(6):
        try:
            return _save_run(user_id, scope_key, run_id, message, event_id, status,
                             terminal=terminal, expected_status=expected_status)
        except OperationalError as exc:
            if (connection.vendor != 'sqlite' or
                    str(exc).lower() not in ('database is locked', 'database table is locked') or
                    attempt == 5 or connection.in_atomic_block):
                raise
            time.sleep(0.05 * (2 ** attempt) + random.uniform(0, 0.05))


def _save_run(user_id, scope_key, run_id, message, event_id, status, terminal=False, expected_status=None):
    """Atomically commit the cursor and exactly the message it describes."""
    with transaction.atomic():
        row = WorkspaceSession.objects.select_for_update().get(pk=scope_session_id(scope_key), user_id=user_id)
        run = row.payload.get('run') or {}
        if (run.get('id') != run_id or run.get('status') in ('completed', 'failed', 'stopped')
                or expected_status and run.get('status') != expected_status
                or run.get('status') == 'stopping' and status != 'stopped'):
            return False
        run.update(message=deepcopy(message), event_id=event_id, status=status,
                   updated_at=timezone.now().isoformat())
        row.payload = {**row.payload, 'run': run, 'pending_forms': [
            form for form in message['forms'] if form.get('state', {}).get('status') == 'pending'
        ]}
        if terminal:
            row.payload['running'] = False
            messages = list(row.payload.get('messages') or [])
            messages.append({'role': 'assistant', 'content': message['content'],
                             'extra': {key: value for key, value in message.items() if key != 'content'},
                             'run_id': run_id, 'created_at': message.get('created_at') or timezone.now().isoformat()})
            row.payload['messages'] = messages
            run.pop('request', None)
        row.save(update_fields=['payload', 'updated_at'])
        return True


def execute_workspace_run(user_id, scope_key, run_id):
    manager = AgentSessionManager()
    session = manager.get_session(user_id, scope_key)
    run = (session or {}).get('run') or {}
    if run.get('id') != run_id or run.get('status') != 'queued' or not manager.workspace_run_active(user_id, scope_key, run_id):
        return
    events = RunEvents(run_id)
    gateway = AgentGateway()
    message = deepcopy(run['message'])
    cursor = run.get('event_id', '0-0')
    status = 'running'
    try:
        if not events.claim():
            return
        if not save_run(user_id, scope_key, run_id, message, cursor, status, expected_status='queued'):
            return
        request = run['request']
        gateway.bind_workspace(user_id, scope_key)
        user = get_user_model().objects.get(pk=user_id)
        context = AgentContextBuilder().build(user=user, scope_key=scope_key,
            route_name=session.get('route_name') or '', route_params=session.get('route_params') or {},
            ui_context=request.get('ui_context') or {}, working_context=request.get('working_context'),
            run_id=run_id)
        session['run_id'] = run_id
        ended = False
        interrupted = False
        for event in gateway.stream_response(session=session, user_message=request['text'], context=context,
                ui_context=request.get('ui_context') or {},
                selected_model_provider_id=request.get('selected_model_provider_id') or '',
                manager=manager, user_id=user_id, scope_key=scope_key):
            if not manager.workspace_run_active(user_id, scope_key, run_id):
                return
            if event.get('type') == 'done':
                ended = True
                interrupted = event.get('status') == 'interrupted'
                break
            encoded = json.dumps(event, ensure_ascii=False)
            for key in ('text_session_token', 'media_session_token', 'project_read_token'):
                if context.get(key):
                    encoded = encoded.replace(context[key], '[会话授权已省略]')
            event = json.loads(encoded)
            apply_event(message, event)
            status = 'waiting' if any(form.get('state', {}).get('status') == 'pending' for form in message['forms']) else 'running'
            cursor = events.publish(event)
            if not save_run(user_id, scope_key, run_id, message, cursor, status):
                return
            if event.get('type') == 'error':
                break
        if not ended and not message.get('error'):
            message['error'] = 'Agent 连接中断，请检查已生成的内容后重试。'
        status = 'failed' if message.get('error') else 'stopped' if interrupted else 'completed'
    except Exception as exc:
        logger.exception('Workspace Agent run failed: %s', run_id)
        message['error'] = (str(exc) if isinstance(exc, AgentRuntimeError)
                            else 'Agent 执行失败，请检查运行服务与 Redis/Celery。')
        status = 'failed'
        try:
            current = manager.get_session(user_id, scope_key)
            if current.get('run_id') == run_id and current.get('agent_session_id'):
                gateway.abort_session(current['agent_session_id'])
        except Exception:
            logger.warning('Unable to interrupt failed workspace run: %s', run_id)
    finally:
        # Only the claimed, current run may finish; duplicate deliveries do nothing.
        events.close()
    if save_run(user_id, scope_key, run_id, message, cursor, status, terminal=True):
        events = RunEvents(run_id)
        try:
            events.publish({'type': 'done', 'status': status})
        except Exception:
            logger.warning('Terminal event unavailable; readers recover from DB: %s', run_id)
        finally:
            events.close()
