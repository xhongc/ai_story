"""Read existing immutable receipts; never create a parallel Agent memory store."""
from uuid import UUID

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from .models import WorkflowCompositionChange
from .state_service import json_snapshot, owned_canvas


def history_rows(user, canvas_id, surface):
    canvas = owned_canvas(user, canvas_id)
    if surface == 'graph':
        return canvas.state_changes.exclude(kind='director')
    if surface == 'director':
        return canvas.state_changes.filter(kind='director')
    if surface == 'storyboard':
        return canvas.project.storyboard_changes.all()
    if surface == 'composition':
        return WorkflowCompositionChange.objects.filter(composition__canvas=canvas)
    raise ValidationError('历史领域必须为 graph、director、storyboard 或 composition。')


def identity(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError('变更 ID 无效。') from exc


def summary(row, surface):
    return json_snapshot({
        'schema_version': 1, 'change_id': str(row.pk), 'surface': surface,
        'base_revision': row.base_revision, 'revision': row.revision,
        'source': getattr(row, 'source', getattr(row, 'origin', '')),
        'request_id': row.request_id, 'created_at': row.created_at,
        'target_id': getattr(row, 'target_id', ''),
    })


def read_history(user, canvas_id, surface, *, before=None, change_id=None):
    rows = history_rows(user, canvas_id, surface)
    if change_id is not None:
        row = get_object_or_404(rows, pk=identity(change_id))
        data = summary(row, surface)
        if surface == 'composition':
            data['document'] = row.document
        else:
            data.update(before=row.before, after=row.after)
        data['guidance'] = {'next_steps': ['历史只证明当时的提交；恢复或继续编辑须读取当前状态并重新校验，不能直接覆盖。']}
        return data
    if before is not None:
        anchor = get_object_or_404(rows, pk=identity(before))
        rows = rows.filter(Q(created_at__lt=anchor.created_at) |
                           Q(created_at=anchor.created_at, pk__lt=anchor.pk))
    page = list(rows.order_by('-created_at', '-pk').defer(
        *(['document'] if surface == 'composition' else
          ['before', 'after', 'result'] if surface in ('graph', 'director') else ['before', 'after'])
    )[:21])
    items = [summary(row, surface) for row in page[:20]]
    return {'schema_version': 1, 'surface': surface, 'items': items, 'has_more': len(page) > 20,
            'next_before': items[-1]['change_id'] if len(page) > 20 else None}
