"""Build ordinary Storyboard state from explicitly declared structure results.

Generation output remains an immutable source. Only commit_storyboards saves the
candidate; source identity never depends on a node title or model-written label.
"""
from copy import deepcopy
import math
import re
from uuid import UUID, uuid5

from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.projects.storyboard_state import read_storyboards, validate_candidate
from .expansion_service import _source, path_value, MISSING
from .models import WorkflowNodeSchema
from .state_service import owned_canvas

NAMESPACE = UUID('91246ff7-e20b-49df-8afe-276024cbd788')
TEXT_FIELDS = ('scene_description', 'narration_text', 'image_prompt')
PATH = re.compile(r'^[\w$]+(?:\.[\w$]+)*$')


def validate_output_contract(config):
    if not isinstance(config, dict):
        raise ValidationError('结构配置必须是对象。')
    output = config.get('output_schema', {})
    if not isinstance(output, dict):
        raise ValidationError('output_schema 必须是对象。')
    domain = output.get('domain', '')
    if domain not in ('', 'storyboard'):
        raise ValidationError('输出用途只能是通用内容或分镜表。')
    if domain != 'storyboard':
        return
    mapping = output.get('storyboard_fields', {})
    if not isinstance(mapping, dict) or set(mapping) - set(TEXT_FIELDS + ('duration_seconds',)):
        raise ValidationError('分镜字段映射包含不支持的字段。')
    paths = [output.get('item_key_path', 'sequence_number'), output.get('items_path', 'items'), *mapping.values()]
    if any(not isinstance(path, str) or not PATH.fullmatch(path) for path in paths):
        raise ValidationError('分镜标识、列表和字段映射必须使用非空点路径。')


def declared_output(schema):
    config = schema.get('schema_config') or {}
    validate_output_contract(config)
    return config.get('output_schema', {})


def source_rows(node, schema, output):
    declaration = declared_output(schema)
    if declaration.get('domain') != 'storyboard':
        # Older completed runs did not freeze a domain declaration. An owner
        # can explicitly configure it now without rerunning a paid generation.
        current = WorkflowNodeSchema.objects.filter(pk=schema['id'], key=schema['key']).first()
        declaration = declared_output({'schema_config': current.schema_config}) if current else {}
    if declaration.get('domain') != 'storyboard':
        raise ValidationError('该结构未声明输出分镜表，请先在结构定义中设置输出用途。')
    items_path = declaration.get('items_path') or 'items'
    items = path_value(output, items_path)
    if items is MISSING:
        items = path_value(output, 'parsed_output.' + items_path)
    if items is MISSING:
        items = path_value(output, 'schema_output.items')
    if not isinstance(items, list) or not 1 <= len(items) <= 2000 or any(not isinstance(item, dict) for item in items):
        raise ValidationError('分镜结果须包含 1 到 2000 条对象记录。')
    fields = declaration.get('storyboard_fields', {})
    key_path = declaration.get('item_key_path') or 'sequence_number'
    keys, rows = set(), []
    for item in items:
        identity = path_value(item, key_path)
        if (type(identity) not in (str, int) or not str(identity).strip()
                or len(str(identity)) > 200 or str(identity) in keys):
            raise ValidationError('每条分镜需要唯一且稳定的标识；请检查结构定义中的分镜标识字段。')
        keys.add(str(identity))
        row = {'id': str(uuid5(NAMESPACE, f'{node.pk}:{identity}'))}
        for field in TEXT_FIELDS:
            value = path_value(item, fields.get(field, field), '')
            if not isinstance(value, str) or len(value) > 20000:
                raise ValidationError(f'分镜 {identity} 的 {field} 须为不超过 20000 字符的文本。')
            row[field] = value
        duration = path_value(item, fields.get('duration_seconds', 'duration_seconds'), 3.0)
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0.1 <= duration <= 86400:
            raise ValidationError(f'分镜 {identity} 的计划时长无效。')
        row['duration_seconds'] = duration
        rows.append(row)
    return rows


@transaction.atomic
def preview_storyboard_source(user, canvas_id, node_id, run_id=None):
    canvas = owned_canvas(user, canvas_id)
    node, run, schema, output, _ = _source(user, canvas, node_id, run_id)
    generated = source_rows(node, schema, output)
    current = read_storyboards(user, canvas.project_id)
    document = deepcopy(current['document'])
    by_id = {row['id']: row for row in document['storyboards']}
    sequence = max([0] + [row['sequence_number'] for row in by_id.values()])
    saved = []
    for row in generated:
        if row['id'] in by_id:
            row['sequence_number'] = by_id[row['id']]['sequence_number']
            saved.append(deepcopy(by_id[row['id']]))
            by_id[row['id']].update(row)
        else:
            sequence += 1
            row['sequence_number'] = sequence
            document['storyboards'].append(row)
    submission = {'schema_version': 1, 'base_revision': current['revision'], 'document': document}
    validate_candidate(canvas.project, submission)
    saved_by_id = {row['id']: row for row in saved}
    return {**submission, 'source': {'node_id': str(node.pk), 'run_id': str(run.pk) if run else None,
                                    'schema_name': schema['name']},
            'generated_storyboards': generated, 'saved_storyboards': saved,
            'all_saved': all(saved_by_id.get(row['id']) == row for row in generated),
            'rules': ['只在确认后保存，保留其他分镜、稳定 ID 和已有素材关联。',
                      '计划时长未提供时使用 3 秒；不代表已生成媒体的实际时长。',
                      '保存生成结果可能替换这些分镜的后续人工修改，请核对预览。']}
