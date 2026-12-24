"""Director state tools. The signed scope, never model-supplied IDs, selects the canvas."""
from django.http import Http404
from uuid import UUID
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import APIException

from apps.mcp.errors import MCPToolError
from apps.workflows.director_contract import CONTRACT, validate_scene
from apps.workflows.state_auth import authorize
from apps.workflows.state_service import read_scene, commit_scene
from apps.workflows.state_observability import audit_state_tool


@audit_state_tool
def handle(action, arguments):
    try:
        token = arguments.get('state_token')
        if action in ('capture', 'capture_status'):
            from rest_framework.exceptions import ValidationError
            from apps.workflows.director_capture import read_capture, submit_capture

            def check_authorization():
                return authorize(token, capability='director_capture')

            user, canvas = check_authorization()
            node_id = UUID(str(arguments.get('node_id')))
            fields = set(arguments) - {'state_token', 'node_id'}
            if action == 'capture_status':
                if fields != {'capture_id'}:
                    raise ValidationError('拍摄查询字段无效。')
                return read_capture(user, canvas, node_id, UUID(str(arguments['capture_id'])))
            return submit_capture(user, canvas.pk, node_id, {key: arguments[key] for key in fields},
                                  check_authorization=check_authorization)
        user, canvas = authorize(token)
        if action == 'list':
            return {'canvas_id': str(canvas.id), 'revision': canvas.edit_revision, 'scenes': [
                {'node_id': str(node.id), 'title': node.title}
                for node in canvas.nodes.all()
                if (node.config_data or {}).get('type', node.node_type) == 'director']}
        node_id = arguments.get('node_id')
        if action == 'read':
            return {**read_scene(canvas, node_id), 'contract': CONTRACT}
        if action == 'validate':
            read_scene(canvas, node_id)
            validate_scene(arguments.get('scene'))
            return {'valid': True}
        if action == 'propose':
            from apps.workflows.graph_proposals import propose_graph
            return propose_graph(user, canvas.id, UUID(str(arguments.get('proposal_id'))), {
                'schema_version': arguments.get('schema_version'), 'base_revision': arguments.get('base_revision'),
                'document': arguments.get('scene'),
            }, surface='director', node_id=UUID(str(node_id)))
        return commit_scene(user, canvas.id, node_id,
            {key: arguments.get(key) for key in ('scene', 'base_revision', 'request_id')}, source='agent')
    except (APIException, DjangoValidationError, Http404, ValueError, TypeError) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '状态请求无效'))) from exc


BASE = {'state_token': {'type': 'string', 'description': '当前系统上下文提供的短期授权，不向用户展示。'}}
NODE = {**BASE, 'node_id': {'type': 'string'}}
EDIT = {**NODE, 'scene': {'type': 'object', 'description': '完整场景，遵守 read 工具返回的契约。'}}
TOOL_DEFINITIONS = []
for action, name, description, properties in [
    ('list', 'list_director_scenes', '列出当前授权画布中的已有导演台。', BASE),
    ('read', 'read_director_scene', '读取真实场景、revision、schema 和资产目录，编辑前必须读取。', NODE),
    ('capture', 'capture_director_scene', '按已保存场景版本和机位提交后台拍摄。使用 list_layer_assets 获取工作区 ID，重试沿用 request_id。', {
        **NODE, 'request_id': {'type': 'string', 'format': 'uuid'},
        'workspace_id': {'type': 'string', 'format': 'uuid'},
        'base_revision': {'type': 'integer', 'minimum': 0}, 'camera_id': {'type': 'string'},
    }),
    ('capture_status', 'read_director_capture', '查询原拍摄任务。完成回执包含工作区文件版本和拍摄来源。', {
        **NODE, 'capture_id': {'type': 'string', 'format': 'uuid'},
    }),
    ('validate', 'validate_director_scene', '预检候选场景，不写入。', EDIT),
    ('propose', 'propose_director_scene', '保存待用户审核的场景候选。', {
        **EDIT, 'proposal_id': {'type': 'string', 'format': 'uuid'},
        'schema_version': {'type': 'integer', 'enum': [1]},
        'base_revision': {'type': 'integer', 'minimum': 0},
    }),
    ('commit', 'commit_director_scene', '按基础版本原子提交已有场景。冲突后重读，不覆盖无关编辑；同一请求重试保持 request_id。',
     {**EDIT, 'base_revision': {'type': 'integer', 'minimum': 0}, 'request_id': {'type': 'string', 'maxLength': 100}}),
]:
    TOOL_DEFINITIONS.append({'name': 'workflow.' + name, 'description': description,
        'inputSchema': {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False},
        'handler': lambda arguments, action=action: handle(action, arguments)})
