"""Persistent conversations for the filesystem-backed creation workspace."""
import uuid

from django.conf import settings
from django.db import models


class WorkspaceSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    # shortcut: permit legacy internal callers without a project; require it once those callers are migrated.
    project = models.ForeignKey(
        'projects.Project', on_delete=models.CASCADE, related_name='workspace_sessions',
        null=True, blank=True,
    )
    title = models.CharField(max_length=120, default='新会话')
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    @property
    def scope_key(self):
        return f'linknow:comic:{self.id}'


class WorkspaceGeneration(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(WorkspaceSession, on_delete=models.CASCADE)
    request_id = models.CharField(max_length=100)
    kind = models.CharField(max_length=16)
    run_id = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default='queued')
    payload = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['session', 'request_id'], name='unique_workspace_generation_request')]
