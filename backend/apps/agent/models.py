"""Persistent conversations for the filesystem-backed creation workspace."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class CanvasAgentRun(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    scope_key = models.CharField(max_length=255)
    status = models.CharField(max_length=16, default='queued')
    request = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    dismissed = models.BooleanField(default=False)
    remote_session_id = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['user', 'scope_key', 'dismissed', '-created_at'],
                                name='canvas_agent_run_created')]


class CanvasAgentEvent(models.Model):
    run = models.ForeignKey(CanvasAgentRun, on_delete=models.CASCADE, related_name='events')
    payload = models.JSONField()

    class Meta:
        indexes = [models.Index(fields=['run', 'id'], name='canvas_agent_event_cursor')]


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


class WorkspaceFileCommit(models.Model):
    session = models.ForeignKey(WorkspaceSession, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    staged = models.JSONField(default=dict)
    receipt = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['session', 'request_id'], name='unique_workspace_file_commit')]


class WorkspaceFileEvent(models.Model):
    commit = models.OneToOneField(WorkspaceFileCommit, on_delete=models.CASCADE)


class WorkspaceFileDraft(models.Model):
    id = models.UUIDField(primary_key=True)
    session = models.ForeignKey(WorkspaceSession, on_delete=models.CASCADE)
    path = models.TextField()
    base_version = models.CharField(max_length=128)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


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
        indexes = [
            models.Index(fields=['session', '-created_at', '-id'], name='agent_gen_session_created_idx'),
            models.Index(fields=['session', 'run_id'], name='agent_gen_session_run_idx'),
            models.Index(fields=['status', 'updated_at', 'id'], name='agent_gen_status_time_idx'),
        ]


class WorkspaceGenerationEvent(models.Model):
    """Durable status edges, committed with the media job; Redis is only a wakeup."""
    job = models.ForeignKey(WorkspaceGeneration, on_delete=models.CASCADE, related_name='status_events')
    session = models.ForeignKey(WorkspaceSession, on_delete=models.CASCADE)
    previous_status = models.CharField(max_length=16, blank=True)
    status = models.CharField(max_length=16)
    snapshot = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['session', 'id'], name='agent_media_event_cursor_idx')]
