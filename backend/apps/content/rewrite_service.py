from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.content.models import ContentRewrite, ContentRewriteEvent, ContentRewriteReceipt
from apps.projects.models import Project
from apps.workflows.state_service import StateConflict, fingerprint

UNSPECIFIED_REVISION = object()


def rewrite_revision(project):
    updated_at = ContentRewrite.objects.filter(project=project).values_list('updated_at', flat=True).first()
    return updated_at.isoformat() if updated_at is not None else None


@transaction.atomic
def save_rewrite(project, fields, *, base_revision=UNSPECIFIED_REVISION):
    project = Project.objects.select_for_update().get(pk=project.pk)
    return _save_locked(project, fields, base_revision)


@transaction.atomic
def submit_rewrite(project, payload):
    project = get_object_or_404(Project.objects.select_for_update(), pk=project.pk, user_id=project.user_id)
    request_id = payload.get('request_id')
    if 'request_id' in payload:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100:
            raise ValidationError('request_id 长度必须为 1 到 100。')
        digest = fingerprint(payload)
        receipt = ContentRewriteReceipt.objects.filter(project=project, request_id=request_id).first()
        if receipt:
            if receipt.fingerprint != digest:
                raise StateConflict('request_id 已用于不同的文案提交。')
            return receipt.result
    original_text = payload.get('original_text')
    rewrite = _save_locked(project, {
        'original_text': project.original_topic if original_text is None else original_text,
        'rewritten_text': payload['rewritten_text'],
    }, payload.get('base_revision', UNSPECIFIED_REVISION))
    result = {
        'id': str(rewrite.pk), 'original_text': rewrite.original_text,
        'rewritten_text': rewrite.rewritten_text, 'updated_at': rewrite.updated_at.isoformat(),
    }
    if request_id is not None:
        ContentRewriteReceipt.objects.create(
            project=project, request_id=request_id, fingerprint=digest, result=result,
        )
    return result


def _save_locked(project, fields, base_revision):
    if base_revision is not UNSPECIFIED_REVISION:
        if rewrite_revision(project) != base_revision:
            raise StateConflict('文案版本已变化，请重新读取后提交。')
    rewrite, created = ContentRewrite.objects.get_or_create(project=project, defaults=fields)
    changes = {}
    if not created:
        changes = {key: value for key, value in fields.items() if getattr(rewrite, key) != value}
        if changes:
            for key, value in changes.items():
                setattr(rewrite, key, value)
            rewrite.save(update_fields=[*changes, 'updated_at'])
    if created or changes:
        ContentRewriteEvent.objects.create(rewrite=rewrite, revision=rewrite.updated_at)
    return rewrite
