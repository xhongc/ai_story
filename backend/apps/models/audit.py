"""One durable record per provider invocation, including streamed and MCP calls."""
import inspect
import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from functools import wraps
from uuid import uuid4
from django.core.exceptions import ValidationError
from django.db import transaction

from asgiref.sync import sync_to_async
from requests.exceptions import RequestException

from .models import ModelProvider, ModelUsageLog
from .vendor_catalog import get_vendor_identity

_context = ContextVar('model_audit_context', default={})
_active = ContextVar('active_model_call', default=None)
_synchronous_call = ContextVar('synchronous_model_call', default=None)
SECRET_KEYS = {
    'api_key', 'api_token', 'authorization', 'password', 'secret', 'session_token',
    'callback_token', 'headers', 'access_token', 'refresh_token', 'api_secret',
    'state_token', 'budget_approval', 'agent_grant',
    'image_base64', 'image_base64s', 'b64_json',
}


@contextmanager
def audit_context(**values):
    token = _context.set({**_context.get(), **values})
    try:
        yield
    finally:
        _context.reset(token)


def sanitize(value, secret='', depth=0):
    if depth > 8:
        return '[nested data omitted]'
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {str(k): '[redacted]' if str(k).lower() in SECRET_KEYS else sanitize(v, secret, depth + 1)
                for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [sanitize(v, secret, depth + 1) for v in value[:50]]
    if isinstance(value, str):
        if value.startswith('data:'):
            return '[inline media omitted]'
        return value.replace(secret, '[redacted]')[:8000] if secret else value[:8000]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:500]


def snapshot(provider):
    vendor = get_vendor_identity(provider.extra_config)
    return dict(model_provider=provider, provider_name=provider.name, model_name=provider.model_name,
                provider_type=provider.provider_type, vendor=vendor['key'], vendor_label=vendor['label'])


def usage_values(result):
    data = asdict(result) if is_dataclass(result) else result
    data = data if isinstance(data, dict) else {}
    metadata = data.get('metadata') or {}
    usage = data.get('usage') or metadata.get('usage') or {}
    usage = dict(usage) if isinstance(usage, dict) else {}
    if not usage and metadata.get('tokens_used') is not None:
        usage['total_tokens'] = metadata['tokens_used']
    for item in data.get('data') or []:
        if isinstance(item, dict) and isinstance(item.get('usage'), dict):
            usage.update(item['usage'])
    cost, unit = None, ''
    for values in (usage, metadata, data):
        amount = values.get('total_credits')
        currency = 'credits'
        if amount is None:
            amount = values.get('cost')
            currency = values.get('currency') or values.get('cost_unit') or ''
        if amount is not None and currency:
            try:
                parsed = Decimal(str(amount))
                if parsed.is_finite() and parsed >= 0:
                    cost, unit = parsed, str(currency)[:20]
                    break
            except (InvalidOperation, ValueError):
                pass
    def token_count(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0
    tokens = usage.get('total_tokens')
    if tokens is None:
        tokens = token_count(usage.get('prompt_tokens') or usage.get('input_tokens')) + token_count(usage.get('completion_tokens') or usage.get('output_tokens'))
    return usage, token_count(tokens), cost, unit


class ModelCall:
    def __init__(self, provider, request, user_id=None, call_id=None):
        self.provider, self.request = provider, request
        self.started = time.monotonic()
        context = _context.get()
        self.row, _ = ModelUsageLog.objects.get_or_create(call_id=call_id or str(uuid4()), defaults={
            **snapshot(provider), 'user_id': context.get('user_id') or user_id,
            'project_id': context.get('project_id'), 'source': context.get('source', 'backend'),
            'stage_type': context.get('stage_type', '')[:20], 'status': 'running',
            'request_data': {**sanitize(request, provider.api_key), 'context': sanitize(context)},
        })

    def finish(self, result=None, error='', cancelled=False):
        if (self.provider.provider_type == 'image2video'
                or (self.row.response_data.get('metadata') or {}).get('task_id')):
            with transaction.atomic():
                self.row = ModelUsageLog.objects.select_for_update().get(pk=self.row.pk)
                self._finish(result, error, cancelled)
            return
        self._finish(result, error, cancelled)

    def _finish(self, result, error, cancelled):
        data = asdict(result) if is_dataclass(result) else result
        data = data if isinstance(data, dict) else {}
        usage, tokens, cost, unit = usage_values(data)
        if self.provider.provider_type in {'text2image', 'image_edit', 'image2video'} and data.get('success', True) and not error and not data.get('error'):
            outputs = data.get('data')
            if isinstance(outputs, list):
                usage['output_count'] = len(outputs)
            if self.provider.provider_type == 'image2video' and self.request.get('duration_seconds'):
                usage.setdefault('requested_duration_seconds', self.request['duration_seconds'])
        error = error or data.get('error') or ''
        self.row.status = 'cancelled' if cancelled else 'failed' if error or data.get('success') is False or data.get('type') == 'error' else 'success'
        self.row.error_message = sanitize(str(error), self.provider.api_key)
        previous_metadata = self.row.response_data.get('metadata') or {}
        if previous_metadata:
            metadata = {**previous_metadata, **(data.get('metadata') or {})}
            if previous_metadata.get('provider_status_confirmed'):
                metadata['provider_status'] = previous_metadata['provider_status']
                metadata['provider_status_confirmed'] = True
                metadata.pop('outcome_unknown', None)
                usage = {**usage, **self.row.usage}
                tokens = max(tokens, self.row.tokens_used)
                if self.row.cost_source == 'reported':
                    cost, unit = self.row.cost, self.row.cost_unit
            data = {**data, 'metadata': metadata}
        self.row.response_data = sanitize(data, self.provider.api_key)
        self.row.usage = sanitize(usage)
        self.row.tokens_used = tokens
        self.row.cost, self.row.cost_unit = cost, unit
        self.row.cost_source = 'reported' if cost is not None else 'unknown'
        self.row.latency_ms = int((time.monotonic() - self.started) * 1000)
        self.row.save(update_fields=['status', 'error_message', 'response_data', 'usage', 'tokens_used', 'cost', 'cost_unit', 'cost_source', 'latency_ms'])


def record_provider_task(client, task_id, request_url, *, schedule_asset_preview=False):
    active = _synchronous_call.get()
    if active is None or active[0] is not client:
        return
    call = active[1]
    call.row.response_data = sanitize(
        {'metadata': {'task_id': task_id, 'provider_status': 'accepted', 'request_url': request_url}},
        call.provider.api_key,
    )
    if schedule_asset_preview:
        from apps.projects.asset_preview import schedule_preview_check

        with transaction.atomic():
            call.row.save(update_fields=['response_data'])
            schedule_preview_check(call.row)
    else:
        call.row.save(update_fields=['response_data'])


def audit_request(function):
    @wraps(function)
    def wrapped(view, request, *args, **kwargs):
        from uuid import UUID
        try:
            project_id = str(UUID(str(request.data.get('project_id'))))
        except (ValueError, TypeError, AttributeError):
            project_id = None
        with audit_context(user_id=request.user.pk, project_id=project_id, source='api'):
            return function(view, request, *args, **kwargs)
    return wrapped


def attach_audit(client, provider):
    if not isinstance(provider, ModelProvider):
        return client
    def wrap(method):
        def request_data(args, kwargs):
            return {'args': args, **kwargs}
        if inspect.isgeneratorfunction(method):
            @wraps(method)
            def stream(*args, **kwargs):
                if _active.get() is client or getattr(client, '_audit_skip', False):
                    yield from method(*args, **kwargs)
                    return
                call = ModelCall(provider, request_data(args, kwargs), getattr(client, '_audit_user_id', None))
                result, finished = {}, False
                iterator = method(*args, **kwargs)
                try:
                    while True:
                        token = _active.set(client)
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            break
                        finally:
                            _active.reset(token)
                        if chunk.get('type') in {'done', 'error'}:
                            result, finished = chunk, True
                        yield chunk
                except Exception as exc:
                    call.finish(error=str(exc))
                    raise
                finally:
                    iterator.close()
                    if call.row.status == 'running':
                        call.finish(result, cancelled=not finished)
            return stream
        if inspect.iscoroutinefunction(method):
            @wraps(method)
            async def asynchronous(*args, **kwargs):
                if _active.get() is client or getattr(client, '_audit_skip', False):
                    return await method(*args, **kwargs)
                call = await sync_to_async(ModelCall)(provider, request_data(args, kwargs), getattr(client, '_audit_user_id', None))
                token = _active.set(client)
                try:
                    result = await method(*args, **kwargs)
                    await sync_to_async(call.finish)(result)
                    return result
                except asyncio.CancelledError:
                    await sync_to_async(call.finish)(cancelled=True)
                    raise
                except Exception as exc:
                    await sync_to_async(call.finish)(error=str(exc))
                    raise
                finally:
                    _active.reset(token)
            return asynchronous
        @wraps(method)
        def synchronous(*args, **kwargs):
            if _active.get() is client or getattr(client, '_audit_skip', False):
                return method(*args, **kwargs)
            call = ModelCall(provider, request_data(args, kwargs), getattr(client, '_audit_user_id', None))
            token = _active.set(client)
            call_token = _synchronous_call.set((client, call))
            try:
                result = method(*args, **kwargs)
                call.finish(result)
                return result
            except Exception as exc:
                result = {'metadata': {'outcome_unknown': True}} if isinstance(exc, RequestException) else None
                call.finish(result, error=str(exc))
                raise
            finally:
                _synchronous_call.reset(call_token)
                _active.reset(token)
        return synchronous
    for name in ('_generate_text', 'generate_stream', '_generate_image', '_edit_image', '_generate_video',
                 'generate_from_text2image_request', 'generate_from_image_edit_request'):
        method = getattr(client, name, None)
        if callable(method):
            setattr(client, name, wrap(method))
    return client


def record_agent_message(message, *, user_id, session_id, project_id=None, provider_id=None):
    """OpenCode messages identify individual LLM invocations, including tool turns."""
    if not message.get('id') or not (message.get('time', {}).get('created') or message.get('time', {}).get('completed') or message.get('error')):
        return
    try:
        provider = ModelProvider.objects.filter(pk=provider_id).first() if provider_id else None
    except (ValueError, TypeError, ValidationError):
        provider = None
    model = message.get('model') or {}
    values = snapshot(provider) if provider else dict(
        model_provider=None, provider_name=model.get('providerID', 'OpenCode'),
        model_name=model.get('id', ''), provider_type='llm',
        vendor=model.get('providerID', ''), vendor_label=model.get('providerID', 'OpenCode'),
    )
    values['model_name'] = model.get('id') or values['model_name']
    tokens = message.get('tokens') or {}
    usage = {key: tokens[source] for key, source in (
        ('input_tokens', 'input'), ('output_tokens', 'output'), ('reasoning_tokens', 'reasoning'),
    ) if source in tokens}
    cache = tokens.get('cache') or {}
    usage.update({f'cache_{key}_tokens': value for key, value in cache.items()})
    if tokens:
        usage['total_tokens'] = (tokens.get('input') or 0) + (tokens.get('output') or 0) + (cache.get('read') or 0) + (cache.get('write') or 0)
    usage, total, cost, unit = usage_values({'usage': usage, 'cost': message.get('cost'), 'currency': 'USD'})
    timing = message.get('time') or {}
    text = '\n'.join(part.get('text', '') for part in message.get('content', []) if part.get('type') == 'text')
    row, created = ModelUsageLog.objects.update_or_create(call_id=f'agent:{session_id}:{message["id"]}', defaults={
        **values, 'user_id': user_id, 'project_id': project_id, 'source': 'agent',
        'status': 'failed' if message.get('error') else 'success' if timing.get('completed') else 'incomplete',
        'request_data': {'remote_session_id': session_id, 'remote_message_id': message['id']},
        'response_data': {'text': sanitize(text), 'usage': usage},
        'error_message': sanitize(message.get('error') or '', provider.api_key if provider else ''),
        'tokens_used': total, 'usage': usage, 'cost': cost, 'cost_unit': unit,
        'cost_source': 'runtime_estimate' if cost is not None else 'unknown',
        'latency_ms': max(0, (timing.get('completed') or timing.get('created', 0)) - timing.get('created', 0)),
    })
    if created and timing.get('created'):
        ModelUsageLog.objects.filter(pk=row.pk).update(created_at=datetime.fromtimestamp(timing['created'] / 1000, timezone.utc))


def visible_usage_logs(user):
    from django.db.models import Q
    from apps.projects.models import Project
    queryset = ModelUsageLog.objects.select_related('model_provider')
    if user.is_superuser:
        return queryset
    return queryset.filter(Q(user=user) | Q(user__isnull=True, project_id__in=Project.objects.filter(user=user).values('id')))
