from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from .models import CanvasDeleteProposal, CanvasDeleteReceipt, WorkflowCanvas
from .state_service import StateConflict, check_revision, fingerprint


@transaction.atomic
def delete_canvas(user, canvas_id, payload):
    request_id = payload.get('request_id')
    if request_id is not None and (
        not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100
    ):
        raise ValidationError('request_id 长度必须为 1 到 100')

    canvas = WorkflowCanvas.objects.select_for_update().filter(
        pk=canvas_id, project__user=user, created_by=user,
    ).first()
    digest = fingerprint(payload) if request_id else None
    if request_id:
        receipt = CanvasDeleteReceipt.objects.select_for_update().filter(
            actor=user, canvas_id=canvas_id, request_id=request_id,
        ).first()
        if receipt:
            if receipt.fingerprint != digest:
                raise StateConflict('request_id 已用于其他删除请求。')
            return
    if canvas is None:
        raise Http404
    if canvas.state_revision_enforced:
        check_revision(canvas, payload.get('base_revision'))
    if canvas.node_runs.filter(status__in=['pending', 'queued', 'running', 'waiting_callback']).exists():
        raise StateConflict('工作流正在执行，请停止任务后再删除。')
    if request_id:
        CanvasDeleteReceipt.objects.create(
            actor=user, canvas_id=canvas_id, request_id=request_id, fingerprint=digest,
        )
    canvas.delete()


def present_delete_proposal(proposal):
    return {'id': str(proposal.pk), 'canvas_id': str(proposal.canvas_id),
            'canvas_name': proposal.canvas_name, 'base_revision': proposal.base_revision,
            'status': proposal.status}


@transaction.atomic
def propose_canvas_delete(user, canvas_id, proposal_id, base_revision):
    canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(),
                               pk=canvas_id, created_by=user, project__user=user)
    if type(base_revision) is not int:
        raise ValidationError('需要画布基础版本。')
    proposal = CanvasDeleteProposal.objects.filter(pk=proposal_id).first()
    if proposal:
        if (proposal.actor_id, proposal.canvas_id, proposal.base_revision) != (user.pk, canvas_id, base_revision):
            raise StateConflict('候选 ID 已被使用。')
    else:
        check_revision(canvas, base_revision)
        proposal, created = CanvasDeleteProposal.objects.get_or_create(pk=proposal_id, defaults={
            'actor': user, 'canvas_id': canvas_id, 'canvas_name': canvas.name,
            'base_revision': base_revision,
        })
        if not created:
            raise StateConflict('候选 ID 已被使用。')
    return present_delete_proposal(proposal)


@transaction.atomic
def decide_canvas_delete(user, proposal_id, action):
    if action not in ('accept', 'reject'):
        raise ValidationError('候选处理方式无效。')
    proposal = get_object_or_404(CanvasDeleteProposal.objects.select_for_update(), pk=proposal_id, actor=user)
    status = 'accepted' if action == 'accept' else 'rejected'
    if proposal.status == status:
        return present_delete_proposal(proposal)
    if proposal.status != 'pending':
        raise StateConflict('候选已处理。')
    if action == 'accept':
        delete_canvas(user, proposal.canvas_id, {
            'base_revision': proposal.base_revision, 'request_id': f'delete-proposal:{proposal.pk}',
        })
    proposal.status = status
    proposal.save(update_fields=['status'])
    return present_delete_proposal(proposal)
