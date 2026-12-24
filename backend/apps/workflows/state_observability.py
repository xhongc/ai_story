"""Correlate authorized state tool requests without logging grants or documents."""
from contextvars import ContextVar
from functools import wraps
import json
import logging
import time

logger = logging.getLogger('apps.workflows.state_audit')
_context = ContextVar('state_tool_audit', default=None)


def capture_authorized_context(user, canvas, claims):
    context = _context.get()
    if context is not None:
        context.update(user_id=user.pk, canvas_id=str(canvas.pk), project_id=str(canvas.project_id),
                       run_id=claims['run_id'])


def audit_state_tool(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        token = _context.set({})
        started = time.monotonic()
        result = None
        error = None
        arguments = args[-1] if args and isinstance(args[-1], dict) else kwargs.get('arguments', {})
        action = ':'.join(value for value in args[:-1] if isinstance(value, str))
        try:
            result = function(*args, **kwargs)
            return result
        except Exception as exc:
            error = exc
            raise
        finally:
            event = {**_context.get(), 'toolset': function.__module__.rsplit('.', 1)[-1],
                     'action': action, 'outcome': 'request_failed' if error else 'response_returned',
                     'elapsed_ms': round((time.monotonic() - started) * 1000)}
            for key in ('request_id', 'base_revision'):
                value = arguments.get(key)
                if type(value) is int or isinstance(value, str) and len(value) <= 100:
                    event[key] = value
            if isinstance(result, dict):
                for key in ('revision', 'change_id', 'valid'):
                    value = result.get(key)
                    if type(value) in (int, bool) or isinstance(value, str) and len(value) <= 200:
                        event[key] = value
            if error:
                cause = error.__cause__ or error
                event['error_type'] = type(cause).__name__
                event['http_status'] = getattr(cause, 'status_code', None)
            try:
                logger.info('state_tool %s', json.dumps(event, ensure_ascii=False))
            except Exception:
                # An unavailable log sink must not turn a committed state into
                # an apparent failed save. Database history remains authoritative.
                pass
            finally:
                _context.reset(token)
    return wrapped
