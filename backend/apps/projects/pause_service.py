"""Persist and finish project pauses independently of the HTTP request."""

import logging

from celery.result import AsyncResult
from django.db import transaction
from django.utils import timezone

from .models import EpisodeTaskQueue, Project
from .queue_service import QueuePausePending, cancel_running_queue_task
from .task_registry import get_project_task_ids


def revoke_project_tasks(project_id):
    try:
        cached_ids = get_project_task_ids(project_id)
    except Exception:
        logging.getLogger(__name__).exception("Could not read project task registry for %s", project_id)
        cached_ids = []
    queued_ids = EpisodeTaskQueue.objects.filter(
        project_id=project_id, status='running',
    ).exclude(celery_task_id='').values_list('celery_task_id', flat=True)
    task_ids = dict.fromkeys(task_id for task_id in [*cached_ids, *queued_ids] if task_id)
    revoked_task_ids = []
    failed_task_ids = []
    pending_task_ids = []
    terminal_task_ids = []

    for task_id in task_ids:
        try:
            result = AsyncResult(task_id)
            if result.state not in ('SUCCESS', 'FAILURE', 'REVOKED'):
                result.revoke(terminate=True)
                revoked_task_ids.append(task_id)
            if result.state in ('SUCCESS', 'FAILURE', 'REVOKED'):
                terminal_task_ids.append(task_id)
            else:
                pending_task_ids.append(task_id)
        except Exception:
            failed_task_ids.append(task_id)

    from .task_registry import update_project_task_ids

    if terminal_task_ids:
        try:
            update_project_task_ids(project_id, remove=terminal_task_ids)
        except Exception:
            logging.getLogger(__name__).exception("Could not update project task registry for %s", project_id)
    return revoked_task_ids, failed_task_ids, pending_task_ids, terminal_task_ids


def finish_project_pause(project_id):
    requested_at = Project.objects.filter(pk=project_id).values_list(
        'pause_requested_at', flat=True,
    ).first()
    if requested_at is None:
        return None

    revoked, failed, pending, terminal = revoke_project_tasks(project_id)
    result = {'revoked_task_ids': revoked, 'failed_task_ids': failed, 'pending_task_ids': pending}
    if failed or pending:
        return result

    with transaction.atomic():
        project = Project.objects.select_for_update().filter(pk=project_id).first()
        if project is None or project.pause_requested_at != requested_at:
            return None
        try:
            active_ids = set(get_project_task_ids(project_id))
        except Exception:
            logging.getLogger(__name__).exception("Could not verify project task registry for %s", project_id)
            return {**result, 'registry_unavailable': True}
        if active_ids - set(terminal):
            return result
        try:
            cancel_running_queue_task(project, confirmed_task_ids=set(terminal))
        except QueuePausePending:
            return result
        project.stages.filter(status='processing').update(
            status='pending', completed_at=None, error_message='',
        )
        project.status = 'paused'
        project.pause_requested_at = None
        project.save(update_fields=['status', 'pause_requested_at', 'updated_at'])
    return {**result, 'project': project}


def request_project_pause(project_id):
    with transaction.atomic():
        project = Project.objects.select_for_update().get(pk=project_id)
        if project.status == 'paused':
            return {'project': project, 'revoked_task_ids': []}
        if project.pause_requested_at is None:
            if project.status != 'processing':
                raise ValueError('只有处理中的项目才能暂停')
            project.pause_requested_at = timezone.now()
            project.save(update_fields=['pause_requested_at'])
    return finish_project_pause(project_id)
