"""Pin a validated provider during a managed workflow execution, without globals."""

from contextlib import contextmanager
from contextvars import ContextVar

_provider = ContextVar("workflow_execution_provider", default=None)


def current_provider():
    return _provider.get()


@contextmanager
def provider_scope(provider):
    token = _provider.set(provider)
    try:
        yield
    finally:
        _provider.reset(token)
