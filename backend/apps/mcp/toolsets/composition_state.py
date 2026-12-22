"""Canvas-scoped timeline state tools, sharing the UI persistence service."""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import Http404
from rest_framework.exceptions import APIException, ValidationError

from apps.mcp.errors import MCPToolError
from apps.workflows.state_auth import authorize
from apps.workflows.state_service import StateConflict
from apps.workflows.composition_service import (
    SCHEMA, composition_assets, read_composition, save_composition,
    validate_agent_assets, validate_document,
)


def handle(action, arguments):
    try:
        user, canvas = authorize(arguments.get('state_token'), capability='composition')
        if action == 'read':
            return {**read_composition(user, canvas.id), 'contract': {
                'schema_version': 1, 'document_schema': SCHEMA, 'time_unit': 'seconds',
                'rules': [
                    '提交完整文档，保留未要求修改的字段、ID和素材记录。',
                    '素材必须原样引用 list_composition_assets 的记录。不得编造媒体地址或时长。',
                    'duration 是记录元数据，不是服务端探测结果；未知时长不得声称已经验证。',
                    '每次编辑先读取，以该 revision 提交；不确定重试保持 request_id 和原始请求。',
                    '轨道类型须匹配片段；out-in 至少 0.1 秒；缺失媒体保持 missing。',
                    '创建时间线前确认不存在并使用 base_revision=0；写入不等于渲染或生成完成。',
                ]}}
        if action == 'assets':
            return {'canvas_id': str(canvas.id), 'assets': composition_assets(canvas)}
        if arguments.get('schema_version') != 1 or type(arguments.get('schema_version')) is not int:
            raise ValidationError('不支持的剪辑文档版本')
        if action == 'validate':
            state = read_composition(user, canvas.id)
            base = arguments.get('base_revision')
            if type(base) is not int or base != state['revision']:
                raise StateConflict({'code': 'composition_conflict', 'current_revision': state['revision']})
            document = validate_document(arguments.get('document'))
            validate_agent_assets(canvas, document)
            return {'valid': True, 'revision': state['revision']}
        payload = {key: arguments.get(key) for key in
                   ('schema_version', 'document', 'base_revision', 'request_id')}
        return save_composition(user, canvas.id, payload,
                                creating=payload['base_revision'] == 0, source='agent')
    except (APIException, DjangoValidationError, Http404, ValueError, TypeError) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '剪辑状态请求无效'))) from exc


BASE = {'state_token': {'type': 'string', 'description': '当前执行的短期授权，不展示给用户。'}}
EDIT = {**BASE, 'schema_version': {'type': 'integer', 'enum': [1]},
        'base_revision': {'type': 'integer', 'minimum': 0},
        'document': {'type': 'object', 'description': '遵守 read_composition 返回契约的完整文档。'}}
TOOL_DEFINITIONS = []
for action, name, description, properties in [
    ('read', 'read_composition', '读取当前画布时间线、独立版本及完整契约，编辑前必须读取。', BASE),
    ('assets', 'list_composition_assets', '读取当前画布可引用的素材快照，不发起生成或媒体下载。', BASE),
    ('validate', 'validate_composition', '校验候选时间线、基础版本和素材引用，不写入；提交时仍重新校验。', EDIT),
    ('commit', 'commit_composition', '原子提交完整时间线，记录历史；冲突重读，不确定重试保持原始请求。',
     {**EDIT, 'request_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}),
]:
    TOOL_DEFINITIONS.append({'name': 'workflow.' + name, 'description': description,
        'inputSchema': {'type': 'object', 'properties': properties, 'required': list(properties),
                        'additionalProperties': False},
        'handler': lambda arguments, action=action: handle(action, arguments)})
