from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.fields import UUIDField

from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
from .models import Project, ProjectCreateReceipt, ProjectDeleteProposal, ProjectDeleteReceipt
from .serializers import ProjectCreateSerializer


@transaction.atomic
def create_project(actor, payload, *, check_authorization=None):
    body = payload.dict() if hasattr(payload, 'dict') else dict(payload)
    request_id = UUIDField().run_validation(body.pop('request_id'))
    digest = fingerprint(body)
    get_user_model().objects.select_for_update().get(pk=actor.pk)
    if check_authorization:
        check_authorization()
    receipt = ProjectCreateReceipt.objects.filter(actor=actor, request_id=request_id).first()
    if receipt:
        if receipt.fingerprint != digest or receipt.project_id is None:
            raise StateConflict('创建请求已使用或原项目已删除。')
        return receipt.result
    serializer = ProjectCreateSerializer(data=body, context={'actor': actor})
    serializer.is_valid(raise_exception=True)
    project = serializer.save()
    result = json_snapshot(serializer.data)
    ProjectCreateReceipt.objects.create(actor=actor, project=project, request_id=request_id,
                                        fingerprint=digest, result=result)
    return result


@transaction.atomic
def delete_project(actor, project_id, payload):
    from apps.agent.models import WorkspaceSession
    from apps.workflows.models import WorkflowNodeRun
    from .project_metadata import read_metadata

    request_id = UUIDField().run_validation(payload['request_id']) if 'request_id' in payload else None
    revision = payload.get('base_revision')
    project = Project.objects.select_for_update().filter(pk=project_id, user=actor).first()
    if request_id:
        receipt = ProjectDeleteReceipt.objects.select_for_update().filter(
            actor=actor, project_id=project_id, request_id=request_id,
        ).first()
        if receipt:
            if receipt.base_revision != revision:
                raise StateConflict('request_id 已用于其他删除请求。')
            return
    if project is None:
        raise Http404
    if request_id and revision != read_metadata(project)['revision']:
        raise StateConflict('项目已更新，请重新确认后删除。')
    if WorkspaceSession.objects.filter(project=project, payload__running=True).exists():
        raise StateConflict('项目有正在执行的漫剧会话，请先停止任务。')
    if WorkflowNodeRun.objects.filter(canvas__project=project,
            status__in=['pending', 'queued', 'running', 'waiting_callback']).exists():
        raise StateConflict('项目有未完成的工作流任务，请先停止或等待任务完成。')
    if request_id:
        ProjectDeleteReceipt.objects.create(actor=actor, project_id=project_id, request_id=request_id,
                                            base_revision=revision)
    project.delete()


def present_delete_proposal(proposal):
    return {'id': str(proposal.pk), 'project_id': str(proposal.project_id),
            'project_name': proposal.project_name, 'base_revision': proposal.base_revision,
            'status': proposal.status}


@transaction.atomic
def propose_project_delete(actor, project_id, proposal_id, base_revision, *, check_authorization):
    from .project_metadata import read_metadata

    project = get_object_or_404(Project.objects.select_for_update(), pk=project_id, user=actor)
    check_authorization()
    if not isinstance(base_revision, str) or len(base_revision) != 64:
        raise ValidationError('需要项目基础版本。')
    proposal = ProjectDeleteProposal.objects.filter(pk=proposal_id).first()
    if proposal is None:
        if read_metadata(project)['revision'] != base_revision:
            raise StateConflict('项目已更新，请重新读取。')
        proposal, _ = ProjectDeleteProposal.objects.get_or_create(pk=proposal_id, defaults={
            'actor': actor, 'project_id': project_id, 'project_name': project.name,
            'base_revision': base_revision,
        })
    if (proposal.actor_id, proposal.project_id, proposal.base_revision) != (actor.pk, project_id, base_revision):
        raise StateConflict('候选 ID 已被使用。')
    return present_delete_proposal(proposal)


@transaction.atomic
def decide_project_delete(actor, proposal_id, action):
    if action not in ('accept', 'reject'):
        raise ValidationError('候选处理方式无效。')
    proposal = get_object_or_404(ProjectDeleteProposal.objects.select_for_update(), pk=proposal_id, actor=actor)
    status = 'accepted' if action == 'accept' else 'rejected'
    if proposal.status == status:
        return present_delete_proposal(proposal)
    if proposal.status != 'pending':
        raise StateConflict('候选已处理。')
    if action == 'accept':
        delete_project(actor, proposal.project_id, {
            'request_id': str(proposal.pk), 'base_revision': proposal.base_revision,
        })
    proposal.status = status
    proposal.save(update_fields=['status'])
    return present_delete_proposal(proposal)
