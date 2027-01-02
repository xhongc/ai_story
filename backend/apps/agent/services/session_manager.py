from copy import deepcopy

from django.core.cache import cache
from django.db import transaction
from django.shortcuts import get_object_or_404

from apps.agent.models import WorkspaceSession
from .workspace import scope_session_id, WorkspaceConflict
from django.utils import timezone


SESSION_PREFIX = 'agent_session'
STREAM_PREFIX = 'agent_stream'


def _session_key(user_id, scope_key):
    return f'{SESSION_PREFIX}:{user_id}:{scope_key}'


def _stream_key(stream_token):
    return f'{STREAM_PREFIX}:{stream_token}'


class AgentSessionManager:
    session_timeout = 24 * 60 * 60
    stream_timeout = 5 * 60

    def get_session(self, user_id, scope_key):
        session_id = scope_session_id(scope_key)
        if session_id:
            return deepcopy(get_object_or_404(WorkspaceSession, pk=session_id, user_id=user_id).payload)
        return cache.get(_session_key(user_id, scope_key)) or None

    def save_session(self, user_id, scope_key, payload):
        session_id = scope_session_id(scope_key)
        if session_id:
            row = get_object_or_404(WorkspaceSession, pk=session_id, user_id=user_id)
            row.payload = payload
            row.save(update_fields=['payload', 'updated_at'])
            return payload
        cache.set(_session_key(user_id, scope_key), payload, timeout=self.session_timeout)
        return payload

    def update_session(self, user_id, scope_key, **fields):
        session_id = scope_session_id(scope_key)
        if session_id:
            with transaction.atomic():
                row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user_id=user_id)
                row.payload = {**row.payload, **fields, 'updated_at': timezone.now().isoformat()}
                row.save(update_fields=['payload', 'updated_at'])
                return deepcopy(row.payload)
        session = self.get_session(user_id, scope_key) or {}
        session.update(fields)
        session['updated_at'] = timezone.now().isoformat()
        self.save_session(user_id, scope_key, session)
        return session

    def init_session(self, user_id, scope_key, route_name='', route_params=None, ui_context=None, selected_model_provider_id=''):
        session_id = scope_session_id(scope_key)
        if session_id:
            with transaction.atomic():
                row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user_id=user_id)
                row.payload = {**row.payload, 'scope_key': scope_key,
                               'route_name': route_name or row.payload.get('route_name', ''),
                               'route_params': route_params or row.payload.get('route_params', {}),
                               'ui_context': ui_context or row.payload.get('ui_context', {}),
                               'selected_model_provider_id': selected_model_provider_id or row.payload.get('selected_model_provider_id', '')}
                row.save(update_fields=['payload', 'updated_at'])
                return deepcopy(row.payload), False
        existing = self.get_session(user_id, scope_key)
        created = False

        if not existing:
            existing = {
                'scope_key': scope_key,
                'route_name': route_name or '',
                'route_params': route_params or {},
                'ui_context': ui_context or {},
                'selected_model_provider_id': selected_model_provider_id or '',
                'messages': [],
                'created_at': timezone.now().isoformat(),
                'updated_at': timezone.now().isoformat(),
                'agent_session_id': None,
            }
            created = True
        else:
            existing['route_name'] = route_name or existing.get('route_name', '')
            existing['route_params'] = route_params or existing.get('route_params', {})
            existing['ui_context'] = ui_context or existing.get('ui_context', {})
            existing['selected_model_provider_id'] = selected_model_provider_id or existing.get('selected_model_provider_id', '')
            existing['updated_at'] = timezone.now().isoformat()

        self.save_session(user_id, scope_key, existing)
        return existing, created

    def append_message(self, user_id, scope_key, role, content, extra=None):
        session_id = scope_session_id(scope_key)
        if session_id:
            with transaction.atomic():
                row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user_id=user_id)
                messages = list(row.payload.get('messages') or [])
                messages.append({'role': role, 'content': content, 'extra': extra or {}, 'created_at': timezone.now().isoformat()})
                row.payload = {**row.payload, 'messages': messages}
                if role == 'user' and row.title == '新会话':
                    row.title = content[:60]
                row.save(update_fields=['payload', 'title', 'updated_at'])
                return deepcopy(row.payload)
        session = self.get_session(user_id, scope_key) or {}
        messages = list(session.get('messages') or [])
        messages.append({
            'role': role,
            'content': content,
            'extra': extra or {},
            'created_at': timezone.now().isoformat(),
        })
        session['messages'] = messages[-20:]
        session['updated_at'] = timezone.now().isoformat()
        self.save_session(user_id, scope_key, session)
        return session

    def begin_workspace_run(self, user_id, scope_key, run_id):
        session_id = scope_session_id(scope_key)
        if not session_id:
            return
        with transaction.atomic():
            row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user_id=user_id)
            if row.project_id:
                from apps.projects.models import Project
                Project.objects.select_for_update().get(pk=row.project_id)
                siblings = WorkspaceSession.objects.filter(project_id=row.project_id)
            else:
                siblings = [row]
            active = next((session for session in siblings if session.payload.get('running')), None)
            if active:
                detail = {'detail': '项目内已有会话在执行，请先处理该会话。'}
                if active.user_id == user_id:
                    detail['active_session_id'] = str(active.pk)
                    if (active.payload.get('run') or {}).get('status') == 'waiting':
                        detail['detail'] = '项目内有会话正在等待你选择，请打开该会话继续。'
                raise WorkspaceConflict(detail)
            row.payload = {**row.payload, 'running': True, 'run_id': run_id}
            row.save(update_fields=['payload', 'updated_at'])

    def settle_workspace_form(self, user_id, scope_key, form_id, answer):
        session_id = scope_session_id(scope_key)
        if not session_id:
            return
        with transaction.atomic():
            row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user_id=user_id)
            payload = row.payload
            payload['pending_forms'] = [form for form in payload.get('pending_forms', []) if form['id'] != form_id]
            for message in payload.get('messages', []):
                for form in message.get('extra', {}).get('forms', []):
                    if form['id'] == form_id:
                        form['state'] = {'status': 'answered', 'answer': answer}
            for form in payload.get('run', {}).get('message', {}).get('forms', []):
                if form['id'] == form_id:
                    form['state'] = {'status': 'answered', 'answer': answer}
                    payload['run']['status'] = 'running' if payload.get('running') else payload['run']['status']
            row.save(update_fields=['payload', 'updated_at'])

    def workspace_run_active(self, user_id, scope_key, run_id):
        if not scope_session_id(scope_key):
            from apps.workflows.state_auth import run_active
            return run_active(user_id, scope_key, run_id)
        payload = self.get_session(user_id, scope_key)
        return (payload.get('running') and payload.get('run_id') == run_id
                and payload.get('run', {}).get('status') != 'stopping')

    def finish_workspace_run(self, user_id, scope_key, run_id):
        session_id = scope_session_id(scope_key)
        if not session_id:
            return
        with transaction.atomic():
            row = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user_id=user_id)
            if row.payload.get('run_id') == run_id:
                row.payload = {**row.payload, 'running': False}
                row.save(update_fields=['payload', 'updated_at'])

    def save_stream_payload(self, stream_token, payload):
        cache.set(_stream_key(stream_token), payload, timeout=self.stream_timeout)

    def get_stream_payload(self, stream_token):
        return cache.get(_stream_key(stream_token)) or None

    def claim_stream(self, stream_token):
        return cache.add(f'{_stream_key(stream_token)}:claimed', True, timeout=3600)

    def delete_stream_payload(self, stream_token):
        cache.delete(_stream_key(stream_token))

    def snapshot_session(self, user_id, scope_key):
        session = self.get_session(user_id, scope_key)
        return deepcopy(session) if session else None

    def clear_session(self, user_id, scope_key):
        if scope_session_id(scope_key):
            self.update_session(user_id, scope_key, messages=[], agent_session_id=None,
                                run=None, run_id=None, pending_forms=[], running=False)
            return
        cache.delete(_session_key(user_id, scope_key))
