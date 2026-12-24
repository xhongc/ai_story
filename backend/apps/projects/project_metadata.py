from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.workflows.state_service import StateConflict, fingerprint
from .models import Project, ProjectMetadataChange
from .serializers import ProjectUpdateSerializer


def read_metadata(project):
    document = {'name': project.name, 'description': project.description}
    return {'id': str(project.pk), 'status': project.status, **document,
            'revision': fingerprint([document, project.updated_at.isoformat()])}


@transaction.atomic
def commit_metadata(user, project_id, payload, *, source='ui', check_authorization=None):
    request_id = payload.get('request_id')
    document = payload.get('document')
    if (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100
            or not isinstance(document, dict) or set(document) != {'name', 'description'}
            or any(not isinstance(value, str) for value in document.values())):
        raise ValidationError('需要请求 ID 及完整的项目名称和描述。')
    project = get_object_or_404(Project.objects.select_for_update(), pk=project_id, user=user)
    if check_authorization:
        check_authorization()
    digest = fingerprint(payload)
    previous = ProjectMetadataChange.objects.filter(project=project, request_id=request_id).first()
    if previous:
        if previous.fingerprint != digest:
            raise StateConflict('request_id 已用于其他项目修改。')
        return previous.after
    before = read_metadata(project)
    if payload.get('base_revision') != before['revision']:
        raise StateConflict({'current_revision': before['revision'], 'detail': '请重读项目后提交。'})
    serializer = ProjectUpdateSerializer(project, data=document, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    after = read_metadata(project)
    ProjectMetadataChange.objects.create(project=project, request_id=request_id, fingerprint=digest,
                                         source=source, before=before, after=after)
    return after
