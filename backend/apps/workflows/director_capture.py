import json
import subprocess
from datetime import timedelta
from io import BytesIO
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image
from rest_framework.exceptions import ValidationError

from apps.agent.models import WorkspaceSession
from apps.agent.services.workspace import WorkspaceConflict, commit_file
from .models import DirectorCapture, WorkflowCanvas
from .state_service import StateConflict, fingerprint, read_capture_snapshot

CAPTURE_LEASE = timedelta(minutes=3)


def capture_receipt(job):
    return {'id': str(job.pk), 'status': job.status, 'result': job.result}


def read_capture(user, canvas, node_id, capture_id):
    return capture_receipt(get_object_or_404(
        DirectorCapture, pk=capture_id, canvas=canvas, intent__node_id=str(node_id),
        workspace__user=user, workspace__project_id=canvas.project_id,
    ))


def submit_capture(user, canvas_id, node_id, payload, *, check_authorization=None):
    from .tasks import execute_director_capture

    if set(payload) != {'request_id', 'workspace_id', 'base_revision', 'camera_id'}:
        raise ValidationError('拍摄请求字段无效。')
    try:
        request_id = UUID(str(payload['request_id']))
        workspace_id = UUID(str(payload['workspace_id']))
    except ValueError as exc:
        raise ValidationError('拍摄请求和工作区 ID 必须是 UUID。') from exc
    intent = {**payload, 'request_id': str(request_id), 'workspace_id': str(workspace_id),
              'node_id': str(node_id)}
    with transaction.atomic():
        canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=canvas_id,
                                   project__user=user, created_by=user)
        if check_authorization:
            check_authorization()
        workspace = get_object_or_404(WorkspaceSession, pk=workspace_id, user=user, project=canvas.project)
        job = DirectorCapture.objects.filter(canvas=canvas, request_id=request_id).first()
        if job:
            if fingerprint(job.intent) != fingerprint(intent):
                raise StateConflict('request_id 已用于不同拍摄请求。')
        else:
            snapshot = read_capture_snapshot(user, canvas_id, node_id, {
                'base_revision': payload['base_revision'], 'camera_id': payload['camera_id'],
            })
            job = DirectorCapture.objects.create(canvas=canvas, workspace=workspace,
                                                 request_id=request_id, intent=intent, snapshot=snapshot)
        if job.status == 'queued':
            transaction.on_commit(lambda: execute_director_capture.delay(str(job.pk)))
    return capture_receipt(job)


def run_capture(job_id):
    rows = DirectorCapture.objects.filter(pk=job_id)
    claimed_at = timezone.now()
    if not rows.filter(status='queued').update(status='running', updated_at=claimed_at):
        return
    claim = rows.filter(status='running', updated_at=claimed_at)
    job = rows.select_related('canvas__project', 'workspace__user').get()
    try:
        def check_owner():
            if not claim.exists():
                raise ValidationError('拍摄任务已重新分配。')
            if (not WorkspaceSession.objects.filter(
                    pk=job.workspace_id, project_id=job.canvas.project_id, user__is_active=True,
                    user_id=job.canvas.created_by_id, project__user_id=job.canvas.created_by_id,
            ).exists()):
                raise ValidationError('拍摄工作区已不可访问。')

        def render():
            if not settings.DIRECTOR_CAPTURE_SCRIPT:
                raise ValidationError('后台拍摄渲染器尚未配置。')
            completed = subprocess.run(
                ['node', settings.DIRECTOR_CAPTURE_SCRIPT],
                input=json.dumps(job.snapshot).encode(), capture_output=True, timeout=45, check=True,
            )
            with Image.open(BytesIO(completed.stdout), formats=['PNG']) as image:
                if max(image.size) != 1280 or min(image.size) < 1:
                    raise ValidationError('拍摄输出尺寸无效。')
                image.verify()
            return [completed.stdout]

        artifact = commit_file(job.workspace, f'director-{job.pk}.png', render, '', job.pk,
                               fingerprint(job.snapshot), check_authorization=check_owner)
        provenance = {key: job.snapshot[key] for key in ('canvas_id', 'node_id', 'revision', 'scene_fingerprint')}
        job.result = {**artifact, **provenance, 'camera_id': job.snapshot['camera']['id'],
                      'workspace_id': str(job.workspace_id)}
        job.status = 'completed'
    except (OSError, ValueError, subprocess.SubprocessError, ValidationError, WorkspaceConflict):
        job.status = 'failed'
        job.result = {'detail': '后台拍摄失败，请检查渲染器和工作区后重新发起。'}
    claim.update(status=job.status, result=job.result, updated_at=timezone.now())


def recover_captures():
    from .tasks import execute_director_capture

    now = timezone.now()
    stale = DirectorCapture.objects.filter(updated_at__lte=now - CAPTURE_LEASE)
    for job in stale.filter(status__in=('queued', 'running')).only('status', 'updated_at').iterator():
        if stale.filter(pk=job.pk, status=job.status, updated_at=job.updated_at).update(
                status='queued', updated_at=now):
            execute_director_capture.delay(str(job.pk))
