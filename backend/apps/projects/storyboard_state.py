"""Edit authoritative Storyboard rows, never ProjectStage presentation snapshots."""
from contextlib import contextmanager
from uuid import UUID, uuid4

from django.db import models, transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from apps.content.models import CameraMovement, EditedImage, GeneratedImage, GeneratedVideo, MultiGridImageTask, Storyboard
from apps.workflows.director_contract import validate_value
from apps.workflows.state_service import fingerprint, StateConflict, json_snapshot
from .models import Project, StoryboardEvent, StoryboardStateChange

FIELDS = ('id', 'sequence_number', 'scene_description', 'narration_text', 'image_prompt', 'duration_seconds')
SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['storyboards'], 'properties': {
    'storyboards': {'type': 'array', 'maxItems': 2000, 'items': {
        'type': 'object', 'additionalProperties': False, 'required': list(FIELDS), 'properties': {
            'id': {'type': 'string'}, 'sequence_number': {'type': 'integer', 'minimum': 1},
            'scene_description': {'type': 'string', 'maxLength': 20000},
            'narration_text': {'type': 'string', 'maxLength': 20000},
            'image_prompt': {'type': 'string', 'maxLength': 20000},
            'duration_seconds': {'type': 'number', 'minimum': 0.1, 'maximum': 86400},
        }}}}}


def owned_project(user, project_id):
    return get_object_or_404(Project.objects.select_for_update(), pk=project_id, user=user)


def snapshot(project):
    def media_count(model):
        return model.objects.filter(storyboard_id=models.OuterRef('pk')).order_by().values(
            'storyboard_id',
        ).annotate(total=models.Count('pk')).values('total')

    rows = list(Storyboard.objects.filter(project=project).annotate(
        image_count=models.Subquery(media_count(GeneratedImage)),
        video_count=models.Subquery(media_count(GeneratedVideo)),
        grid_count=models.Subquery(media_count(MultiGridImageTask)),
        edit_count=models.Subquery(media_count(EditedImage)),
        latest_image_edit=models.Subquery(
            EditedImage.objects.filter(storyboard_id=models.OuterRef('pk'))
            .order_by('-updated_at').values('updated_at')[:1],
        ),
    ).order_by('id').values(
        *FIELDS, 'updated_at', 'camera_movement__updated_at', 'image_count', 'video_count',
        'grid_count', 'edit_count', 'latest_image_edit',
    ))
    for row in rows:
        if row['camera_movement__updated_at'] is None:
            row.pop('camera_movement__updated_at')
        for key in ('image_count', 'video_count', 'grid_count', 'edit_count', 'latest_image_edit'):
            if row[key] is None:
                row.pop(key)
    raw = json_snapshot(rows)
    return {'revision': fingerprint(raw), 'document': {'storyboards': [
        {key: row[key] for key in FIELDS} for row in sorted(raw, key=lambda row: row['sequence_number'])]}}


def save_generated_storyboard(project, sequence_number, fields):
    storyboard, created = Storyboard.objects.get_or_create(
        project=project, sequence_number=sequence_number, defaults=fields,
    )
    if not created and any(getattr(storyboard, key) != value for key, value in fields.items()):
        for key, value in fields.items():
            setattr(storyboard, key, value)
        storyboard.save(update_fields=[*fields, 'updated_at'])
    return storyboard


def save_camera_movement(storyboard, fields):
    camera, created = CameraMovement.objects.get_or_create(storyboard=storyboard, defaults=fields)
    if not created:
        changed = {key: value for key, value in fields.items() if getattr(camera, key) != value}
        if changed:
            for key, value in changed.items():
                setattr(camera, key, value)
            camera.save(update_fields=[*changed, 'updated_at'])
    return camera


def record_system_change(project, before, *, request_id, digest, record_unchanged=True):
    after = snapshot(project)
    if after['revision'] == before['revision'] and not record_unchanged:
        return
    change = StoryboardStateChange.objects.create(
        project=project, request_id=request_id, source='system', fingerprint=digest,
        base_revision=before['revision'], revision=after['revision'],
        before=before['document'], after=after['document'],
    )
    if after['revision'] != before['revision']:
        StoryboardEvent.objects.create(project=project, change=change)


@contextmanager
def record_generated_media(project, kind, results):
    from apps.content.state_guard import lock_projects

    with lock_projects([project.pk]):
        before = snapshot(project)
        yield
        record_system_change(project, before, request_id=f'stage-{kind}:{uuid4().hex}',
                             digest=fingerprint(results), record_unchanged=False)


def read_storyboards(user, project_id):
    with transaction.atomic():
        project = owned_project(user, project_id)
        return {**snapshot(project), 'project_id': str(project.pk), 'schema_version': 1,
                'contract': {'document_schema': SCHEMA, 'rules': [
                    'revision 为不透明字符串，包含系统更新；读取后原样回传，不可转为整数。',
                    '提交完整列表并保留已有 ID。新增分镜使用未占用的标准 UUID；不得写入生成元数据或媒体。',
                    '删除分镜须提交待审批候选，省略要删除的分镜。有关联产物、运镜或剪辑引用时拒绝删除。',
                    'sequence_number 必须唯一且为正数；可重排、修改文本和计划时长。',
                    '此处读取 Storyboard 领域记录；ProjectStage.domain_data 和任务输出不是编辑副本。',
                    '编辑不会重新生成图片/视频，已有产物仅保留关联，可能需要单独重新生成。',
                ]}}


def validate_candidate(project, payload, *, allow_delete=False):
    if type(payload.get('schema_version')) is not int or payload['schema_version'] != 1:
        raise ValidationError('不支持的分镜状态版本')
    from .models import ProjectStage
    from apps.workflows.models import WorkflowNodeRun
    if (ProjectStage.objects.filter(project=project, stage_type='storyboard', status='processing').exists()
            or WorkflowNodeRun.objects.filter(canvas__project=project, node_type='storyboard',
                status__in=['pending', 'queued', 'running', 'waiting_callback']).exists()):
        raise ValidationError('分镜正在生成，请完成或停止任务后再编辑')
    current = snapshot(project)
    if payload.get('base_revision') != current['revision']:
        raise StateConflict({'code': 'storyboard_conflict', 'current_revision': current['revision']})
    document = payload.get('document')
    fingerprint(document)  # Reject NaN/Infinity even for direct Python callers.
    validate_value(document, SCHEMA, 'document')
    rows = document['storyboards']
    ids = [row['id'] for row in rows]
    sequence = [row['sequence_number'] for row in rows]
    existing_ids = {row['id'] for row in current['document']['storyboards']}
    removed = existing_ids - set(ids)
    if len(ids) != len(set(ids)) or (removed and not allow_delete):
        raise ValidationError('必须保留当前项目的全部分镜 ID，且 ID 不得重复')
    if removed:
        from apps.workflows.models import WorkflowComposition

        if Storyboard.objects.filter(pk__in=removed).filter(
            models.Q(images__isnull=False) | models.Q(videos__isnull=False)
            | models.Q(multi_grid_tasks__isnull=False) | models.Q(edited_images__isnull=False)
            | models.Q(camera_movement__isnull=False)
        ).exists():
            raise ValidationError('分镜仍有关联产物或运镜记录。')
        for document in WorkflowComposition.objects.filter(canvas__project=project).values_list('document', flat=True):
            if (any(clip.get('storyboardId') in removed for clip in document.get('clips', []))
                    or any((asset.get('source') or {}).get('storyboard_id') in removed
                           for asset in document.get('assets', []))):
                raise ValidationError('分镜仍被项目剪辑引用。')
    new_ids = set(ids) - existing_ids
    try:
        canonical = {str(UUID(value)) for value in new_ids}
    except ValueError as exc:
        raise ValidationError('新增分镜 ID 必须是标准 UUID') from exc
    if canonical != new_ids or (new_ids and Storyboard.objects.filter(pk__in=new_ids).exists()):
        raise ValidationError('新增分镜 ID 无效或已被占用')
    if len(sequence) != len(set(sequence)):
        raise ValidationError('分镜序号不能重复')
    return current


def validate_storyboards(user, project_id, payload):
    with transaction.atomic():
        project = owned_project(user, project_id)
        current = validate_candidate(project, payload)
        return {'valid': True, 'revision': current['revision']}


def commit_storyboards(user, project_id, payload, *, source='agent', allow_delete=False):
    request_id = payload.get('request_id')
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100:
        raise ValidationError('需要 1 到 100 字符的 request_id')
    digest = fingerprint(payload)
    with transaction.atomic():
        project = owned_project(user, project_id)
        previous = project.storyboard_changes.filter(actor=user, request_id=request_id).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('request_id 已用于其他分镜内容')
            return {'revision': previous.revision, 'document': previous.after, 'schema_version': 1,
                    'project_id': str(project.pk)}
        before = validate_candidate(project, payload, allow_delete=allow_delete)
        if not project.storyboard_state_enforced:
            project.storyboard_state_enforced = True
            project.save(update_fields=['storyboard_state_enforced'])
        rows = list(Storyboard.objects.select_for_update().filter(project=project))
        by_id = {str(row.pk): row for row in rows}
        retained = {row['id'] for row in payload['document']['storyboards']}
        for identity in by_id.keys() - retained:
            by_id[identity].delete()
        rows = [row for identity, row in by_id.items() if identity in retained]
        # Vacate unique sequence numbers first so swaps do not violate the DB constraint.
        temporary_base = min([0] + [row.sequence_number for row in rows])
        for index, row in enumerate(rows):
            Storyboard.objects.filter(pk=row.pk).update(sequence_number=temporary_base - index - 1)
        for data in payload['document']['storyboards']:
            row = by_id.get(data['id'])
            if row is None:
                Storyboard.objects.create(project=project, **data)
                continue
            for key in FIELDS[1:]:
                setattr(row, key, data[key])
            row.save(update_fields=[*FIELDS[1:], 'updated_at'])
        after = snapshot(project)
        change = StoryboardStateChange.objects.create(project=project, actor=user, request_id=request_id,
            fingerprint=digest, base_revision=before['revision'], revision=after['revision'],
            source=source, before=before['document'], after=after['document'])
        StoryboardEvent.objects.create(project=project, change=change)
        return {**after, 'schema_version': 1, 'project_id': str(project.pk)}


def patch_storyboard(user, project_id, storyboard_id, updates, base_revision=None, request_id=None):
    import uuid
    with transaction.atomic():
        project = owned_project(user, project_id)
        previous = (project.storyboard_changes.filter(actor=user, request_id=request_id, source='ui').first()
                    if isinstance(request_id, str) and request_id else None)
        state = ({'revision': previous.base_revision, 'document': previous.before}
                 if previous else snapshot(project))
        if not previous and project.storyboard_state_enforced and base_revision != state['revision']:
            raise StateConflict({'code': 'storyboard_conflict', 'current_revision': state['revision']})
        row = next((row for row in state['document']['storyboards'] if row['id'] == str(storyboard_id)), None)
        if row is None:
            from django.http import Http404
            raise Http404
        row.update(updates)
        request_id = request_id or uuid.uuid4().hex
        receipt = commit_storyboards(user, project_id, {
            'schema_version': 1, 'base_revision': base_revision or state['revision'],
            'request_id': request_id, 'document': state['document'],
        }, source='ui')
        change = previous or project.storyboard_changes.get(actor=user, request_id=request_id)
        saved = next(item for item in receipt['document']['storyboards'] if item['id'] == str(storyboard_id))
        return {'revision': receipt['revision'],
                'storyboard': {**saved, 'updated_at': change.created_at.isoformat()}}
