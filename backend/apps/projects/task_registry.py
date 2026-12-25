from django.core.cache import cache
from django.db import transaction

from .models import Project

REGISTRY_TTL = 24 * 60 * 60


def project_task_cache_key(project_id):
    return f'project_active_tasks:{project_id}'


def get_project_task_ids(project_id):
    return cache.get(project_task_cache_key(project_id), [])


def _worker_removal_key(project_id, task_id):
    return f'project_task_removed:{project_id}:{task_id}'


@transaction.atomic
def update_project_task_ids(project_id, *, add=None, remove=(), worker_finished=None):
    if not Project.objects.select_for_update().filter(pk=project_id).exists():
        return
    current = get_project_task_ids(project_id)
    removed = set(remove)
    if worker_finished is not None:
        cache.set(_worker_removal_key(project_id, worker_finished), True, timeout=REGISTRY_TTL)
        removed.add(worker_finished)
    ids = [task_id for task_id in current if task_id not in removed]
    if add is not None and add not in ids and not cache.get(_worker_removal_key(project_id, add)):
        ids.append(add)
    if ids == current:
        return
    key = project_task_cache_key(project_id)
    if ids:
        cache.set(key, ids, timeout=REGISTRY_TTL)
    else:
        cache.delete(key)
