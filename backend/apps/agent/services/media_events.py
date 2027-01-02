"""Transactional media events plus disposable wakeups; replay always reads SQL."""
import logging

import redis
from django.conf import settings
from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.agent.models import WorkspaceGenerationEvent, WorkspaceSession

logger = logging.getLogger(__name__)


def channel(session_id):
    return f'agent:media:{session_id}'


def notify(session_id):
    if not getattr(settings, 'AGENT_MEDIA_EVENT_PUSH_ENABLED', True):
        return
    client = None
    try:
        client = redis.from_url(settings.REDIS_PUBSUB_URL, socket_connect_timeout=0.2,
                                socket_timeout=0.2)
        client.publish(channel(session_id), 'changed')
    except Exception:
        # Notification loss cannot turn a committed job into an apparent failure.
        logger.debug('Media wakeup unavailable; durable event replay remains available.')
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.debug('关闭媒体事件资源失败', exc_info=True)


def record_transition(job, previous_status):
    """Caller must lock session before job and persist both job and event atomically."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('Media events require a transaction')
    if previous_status == job.status:
        return
    result = {key: job.result[key] for key in ('path', 'version', 'mime', 'size', 'budget') if key in job.result}
    if 'budget' in job.payload:
        result.setdefault('budget', job.payload['budget'])
    WorkspaceGenerationEvent.objects.create(
        job=job, session_id=job.session_id, previous_status=previous_status, status=job.status,
        snapshot={'job_id': str(job.pk), 'session_id': str(job.session_id), 'run_id': job.run_id,
                  'request_id': job.request_id, 'kind': job.kind, 'result': result, 'error': job.error},
    )
    transaction.on_commit(lambda: notify(job.session_id))


def update_generation(queryset, **values):
    """Conditional single-job update with its outbox event; preserve existing CAS filters."""
    if 'status' not in values:
        return queryset.update(**values)
    with transaction.atomic():
        session_id = queryset.values_list('session_id', flat=True).first()
        if session_id is None:
            return 0
        # One session serializes event commits, so an ID cursor cannot skip a late commit.
        # Always lock session before job, matching approvals and cancellations.
        if not WorkspaceSession.objects.select_for_update().filter(pk=session_id).first():
            return 0
        previous = queryset.select_for_update().first()
        if previous is None:
            return 0
        changed = queryset.update(**values)
        if changed:
            previous_status = previous.status
            previous.refresh_from_db()
            record_transition(previous, previous_status)
        return changed


def cursor_value(cursor):
    if not isinstance(cursor, str) or not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19 or int(cursor) >= 2**63:
        raise ValidationError('事件游标无效。')
    return int(cursor)


def event_page(session, after='0', *, run_id=None):
    rows = WorkspaceGenerationEvent.objects.filter(session=session, pk__gt=cursor_value(after))
    if run_id is not None:
        rows = rows.filter(job__run_id=run_id)
    rows = list(rows.order_by('pk')[:101])
    events = [{**row.snapshot, 'schema_version': 1, 'id': str(row.pk), 'type': 'media.status_changed',
               'previous_status': row.previous_status, 'status': row.status,
               'created_at': row.created_at.isoformat()} for row in rows[:100]]
    return {'schema_version': 1, 'events': events, 'next_cursor': events[-1]['id'] if events else after,
            'has_more': len(rows) > 100}


class MediaWakeup:
    """Bound to one request; close subscriptions on timeout, stop or disconnect."""
    def __init__(self, session_id):
        self.session_id = session_id
        self.client = None
        self.subscription = None

    def __enter__(self):
        if not getattr(settings, 'AGENT_MEDIA_EVENT_PUSH_ENABLED', True):
            return self
        try:
            self.client = redis.from_url(settings.REDIS_PUBSUB_URL, socket_connect_timeout=0.2,
                                         socket_timeout=2)
            self.subscription = self.client.pubsub(ignore_subscribe_messages=True)
            self.subscription.subscribe(channel(self.session_id))
        except Exception:
            self.close()
        return self

    def wait(self, seconds=1):
        import time
        started = time.monotonic()
        try:
            if self.subscription is not None:
                self.subscription.get_message(timeout=seconds)
            else:
                time.sleep(seconds)
        except Exception:
            self.close()
        # Pub/Sub subscription ACKs and failures must not create a busy loop.
        remaining = min(0.1, seconds) - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)

    def close(self):
        for resource in (self.subscription, self.client):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    logger.debug('关闭媒体事件资源失败', exc_info=True)
        self.subscription = self.client = None

    def __exit__(self, *args):
        self.close()


def event_head(session):
    cursor = WorkspaceGenerationEvent.objects.filter(session=session).order_by('-pk').values_list('pk', flat=True).first()
    return {'schema_version': 1, 'events': [], 'next_cursor': str(cursor or 0), 'has_more': False}
