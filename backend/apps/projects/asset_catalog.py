from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.fields import UUIDField

from apps.prompts.models import GlobalVariable
from apps.prompts.serializers import GlobalVariableListSerializer
from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
from .models import Project, ProjectAssetBinding, ProjectAssetBindingChange
from .serializers import ProjectAssetBindingSerializer


def read_bindings(project, *, context=None):
    rows = list(project.asset_bindings.select_related('asset'))
    return {'results': ProjectAssetBindingSerializer(rows, many=True, context=context or {}).data,
            'count': len(rows), 'revision': fingerprint(sorted(str(row.pk) for row in rows))}


@transaction.atomic
def replace_bindings(user, project_id, asset_ids, *, base_revision=None, request_id=None, context=None,
                     check_authorization=None):
    project = get_object_or_404(Project.objects.select_for_update(), pk=project_id, user=user)
    if check_authorization:
        check_authorization()
    if request_id is not None:
        request_id = UUIDField().run_validation(request_id)
        if not isinstance(base_revision, str) or not base_revision:
            raise ValidationError('请求 ID 需要同时提供基础版本。')
        intent = [base_revision, sorted(set(map(str, asset_ids)))]
        if check_authorization:
            intent.append('agent')
        digest = fingerprint(intent)
        previous = ProjectAssetBindingChange.objects.filter(project=project, request_id=request_id).first()
        if previous:
            if not previous.belongs_to_submitter(user):
                raise Http404
            if previous.fingerprint != digest:
                raise StateConflict('request_id 已用于其他资产绑定请求。')
            return previous.result
    existing = dict(project.asset_bindings.values_list('asset_id', 'pk'))
    revision = fingerprint(sorted(map(str, existing.values())))
    if base_revision is not None and base_revision != revision:
        raise StateConflict({'current_revision': revision, 'detail': '资产绑定已变更，请重新读取。'})
    requested = set(asset_ids)
    allowed = set(accessible_assets(user).filter(pk__in=requested).values_list('pk', flat=True))
    if requested != allowed:
        raise ValidationError({'error': '存在不可访问的资产', 'asset_ids': sorted(map(str, requested - allowed))})
    removed = project.asset_bindings.exclude(asset_id__in=requested)
    if check_authorization:
        removed = removed.filter(asset_id__in=accessible_assets(user).values('pk'))
    removed.delete()
    ProjectAssetBinding.objects.bulk_create([
        ProjectAssetBinding(project=project, asset_id=asset_id)
        for asset_id in dict.fromkeys(asset_ids) if asset_id not in existing
    ])
    result = read_bindings(project, context=context)
    if request_id is not None:
        ProjectAssetBindingChange.objects.create(project=project, request_id=request_id,
                                                 submitter_id=str(user.pk),
                                                 fingerprint=digest, result=json_snapshot(result))
    return result


def binding_revision(project):
    return fingerprint(sorted(map(str, project.asset_bindings.values_list('pk', flat=True))))


def accessible_assets(user):
    return GlobalVariable.objects.filter(
        Q(created_by=user, scope='user', is_active=True) | Q(scope='system', is_active=True)
    ).order_by('group', 'key', 'pk')


def read_asset_catalog(user, project, *, bound_only=False, context=None, offset=0, limit=None):
    bound_ids = {str(pk) for pk in project.asset_bindings.values_list('asset_id', flat=True)}
    queryset = accessible_assets(user)
    if bound_only:
        queryset = queryset.filter(project_bindings__project=project)
    if limit is not None:
        queryset = queryset[offset:offset + limit + 1]
    rows = GlobalVariableListSerializer(queryset, many=True, context=context or {}).data
    results = [dict(row, is_bound=row['id'] in bound_ids) for row in rows[:limit]]
    response = {'results': results, 'count': len(results)}
    if limit is not None:
        response['next_offset'] = offset + limit if len(rows) > limit else None
    return response
