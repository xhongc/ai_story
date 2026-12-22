"""Edit authoritative Storyboard rows, never ProjectStage presentation snapshots."""
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from apps.content.models import Storyboard
from apps.workflows.director_contract import validate_value
from apps.workflows.state_service import fingerprint, StateConflict, json_snapshot
from .models import Project, StoryboardStateChange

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
    rows = list(Storyboard.objects.filter(project=project).order_by('id').values(*FIELDS, 'updated_at'))
    raw = json_snapshot(rows)
    return {'revision': fingerprint(raw), 'document': {'storyboards': [
        {key: row[key] for key in FIELDS} for row in sorted(raw, key=lambda row: row['sequence_number'])]}}


def read_storyboards(user, project_id):
    with transaction.atomic():
        project = owned_project(user, project_id)
        return {**snapshot(project), 'project_id': str(project.pk), 'schema_version': 1,
                'contract': {'document_schema': SCHEMA, 'rules': [
                    'revision 为不透明字符串，包含系统更新；读取后原样回传，不可转为整数。',
                    '只编辑已有分镜，提交完整列表；不得增删 ID、生成元数据或媒体。',
                    'sequence_number 必须唯一且为正数；可重排、修改文本和计划时长。',
                    '此处读取 Storyboard 领域记录；ProjectStage.domain_data 和任务输出不是编辑副本。',
                    '编辑不会重新生成图片/视频，已有产物仅保留关联，可能需要单独重新生成。',
                ]}}


def validate_candidate(project, payload):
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
    if len(ids) != len(set(ids)) or set(ids) != {row['id'] for row in current['document']['storyboards']}:
        raise ValidationError('必须保留当前项目的完整分镜 ID 集合')
    if len(sequence) != len(set(sequence)):
        raise ValidationError('分镜序号不能重复')
    return current


def validate_storyboards(user, project_id, payload):
    with transaction.atomic():
        project = owned_project(user, project_id)
        current = validate_candidate(project, payload)
        return {'valid': True, 'revision': current['revision']}


def commit_storyboards(user, project_id, payload, *, source='agent'):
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
        before = validate_candidate(project, payload)
        if not project.storyboard_state_enforced:
            project.storyboard_state_enforced = True
            project.save(update_fields=['storyboard_state_enforced'])
        rows = list(Storyboard.objects.select_for_update().filter(project=project))
        by_id = {str(row.pk): row for row in rows}
        # Vacate unique sequence numbers first so swaps do not violate the DB constraint.
        temporary_base = min([0] + [row.sequence_number for row in rows])
        for index, row in enumerate(rows):
            Storyboard.objects.filter(pk=row.pk).update(sequence_number=temporary_base - index - 1)
        for data in payload['document']['storyboards']:
            row = by_id[data['id']]
            for key in FIELDS[1:]:
                setattr(row, key, data[key])
            row.save(update_fields=[*FIELDS[1:], 'updated_at'])
        after = snapshot(project)
        StoryboardStateChange.objects.create(project=project, actor=user, request_id=request_id,
            fingerprint=digest, base_revision=before['revision'], revision=after['revision'],
            source=source, before=before['document'], after=after['document'])
        return {**after, 'schema_version': 1, 'project_id': str(project.pk)}


def patch_storyboard(user, project_id, storyboard_id, updates, base_revision=None, request_id=None):
    import uuid
    with transaction.atomic():
        project = owned_project(user, project_id)
        state = snapshot(project)
        if project.storyboard_state_enforced and base_revision != state['revision']:
            raise StateConflict({'code': 'storyboard_conflict', 'current_revision': state['revision']})
        row = next((row for row in state['document']['storyboards'] if row['id'] == str(storyboard_id)), None)
        if row is None:
            from django.http import Http404
            raise Http404
        row.update(updates)
        return commit_storyboards(user, project_id, {
            'schema_version': 1, 'base_revision': base_revision or state['revision'],
            'request_id': request_id or uuid.uuid4().hex, 'document': state['document'],
        }, source='ui')
