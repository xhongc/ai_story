import uuid

from django.conf import settings
from django.db import models


class VideoAnalysisJob(models.Model):
    """Private source facts and a versioned candidate, never a second Storyboard store."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='video_analyses')
    provider = models.ForeignKey('models.ModelProvider', on_delete=models.PROTECT)
    request_id = models.UUIDField()
    source_name = models.CharField(max_length=255)
    source_hash = models.CharField(max_length=64)
    source_extension = models.CharField(max_length=10)
    source_size = models.PositiveIntegerField()
    options = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default='queued')
    phase = models.CharField(max_length=30, default='queued')
    facts = models.JSONField(default=dict)
    shots = models.JSONField(default=list)
    candidate = models.JSONField(default=dict)
    characters = models.JSONField(default=dict)
    error = models.CharField(max_length=500, blank=True)
    run_token = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'request_id'], name='video_analysis_request_unique')]


class VideoStoryboardSource(models.Model):
    storyboard = models.OneToOneField('content.Storyboard', on_delete=models.CASCADE, related_name='video_source')
    job = models.ForeignKey(VideoAnalysisJob, on_delete=models.CASCADE, related_name='imported_shots')
    shot_id = models.UUIDField()
    source_hash = models.CharField(max_length=64)
    start_seconds = models.FloatField()
    end_seconds = models.FloatField()
    evidence = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['job', 'shot_id'], name='video_shot_import_unique')]


class VideoImportReceipt(models.Model):
    project = models.ForeignKey('projects.Project', on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'actor', 'request_id'], name='video_import_request_unique')]


class VideoCandidateReceipt(models.Model):
    job = models.ForeignKey(VideoAnalysisJob, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['job', 'request_id'], name='video_candidate_request_unique')]


class VideoCreativeRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(VideoAnalysisJob, on_delete=models.CASCADE, related_name='creative_runs')
    request_id = models.UUIDField()
    kind = models.CharField(max_length=16)
    fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=24, default='queued')
    phase = models.CharField(max_length=32, default='queued')
    snapshot = models.JSONField(default=dict)
    progress = models.JSONField(default=dict)
    error = models.CharField(max_length=500, blank=True)
    cancel_requested = models.BooleanField(default=False)
    run_token = models.UUIDField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['job', 'request_id'], name='video_creative_request_unique')]


class VideoIntegrationReceipt(models.Model):
    run = models.ForeignKey(VideoCreativeRun, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['run', 'request_id'], name='video_integration_request_unique')]
