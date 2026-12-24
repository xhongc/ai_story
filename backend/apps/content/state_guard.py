"""Order storyboard writes behind their project aggregate lock."""
from contextlib import contextmanager
from django.db import models, transaction
from django.core.exceptions import ValidationError


@contextmanager
def lock_projects(project_ids):
    from apps.projects.models import Project
    with transaction.atomic():
        list(Project.objects.select_for_update().filter(pk__in=set(project_ids)).order_by('pk'))
        yield


class StoryboardQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if 'project' in kwargs or 'project_id' in kwargs:
            raise ValidationError('不能移动分镜所属项目')
        with lock_projects(self.values_list('project_id', flat=True)):
            return super().update(**kwargs)

    def delete(self):
        with lock_projects(self.values_list('project_id', flat=True)):
            return super().delete()

    def bulk_create(self, objs, **kwargs):
        objs = list(objs)
        with lock_projects(obj.project_id for obj in objs):
            return super().bulk_create(objs, **kwargs)

    def bulk_update(self, objs, fields, **kwargs):
        if 'project' in fields or 'project_id' in fields:
            raise ValidationError('不能移动分镜所属项目')
        objs = list(objs)
        with lock_projects(obj.project_id for obj in objs):
            return super().bulk_update(objs, fields, **kwargs)

    def update_or_create(self, defaults=None, **kwargs):
        project_id = kwargs.get('project_id') or getattr(kwargs.get('project'), 'pk', None)
        if project_id is None:
            project_ids = list(self.filter(**kwargs).values_list('project_id', flat=True))
        else:
            project_ids = [project_id]
        with lock_projects(project_ids):
            return super().update_or_create(defaults=defaults, **kwargs)


def locked_storyboard_result(function):
    from functools import wraps
    @wraps(function)
    def wrapped(processor, project, *args, **kwargs):
        if processor.stage_type not in ('storyboard', 'camera_movement'):
            return function(processor, project, *args, **kwargs)
        with lock_projects([project.pk]):
            return function(processor, project, *args, **kwargs)
    return wrapped
