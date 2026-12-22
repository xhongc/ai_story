"""Director state tools. The signed scope, never model-supplied IDs, selects the canvas."""
from django.http import Http404
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import APIException

from apps.mcp.errors import MCPToolError
from apps.workflows.director_contract import CONTRACT, validate_scene
from apps.workflows.state_auth import authorize
from apps.workflows.state_service import read_scene, commit_scene


def handle(action, arguments):
    try:
        user, canvas = authorize(arguments.get('state_token'))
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
    ('validate', 'validate_director_scene', '预检候选场景，不写入。', EDIT),
    ('commit', 'commit_director_scene', '按基础版本原子提交已有场景。冲突后重读，不覆盖无关编辑；同一请求重试保持 request_id。',
     {**EDIT, 'base_revision': {'type': 'integer', 'minimum': 0}, 'request_id': {'type': 'string', 'maxLength': 100}}),
]:
    TOOL_DEFINITIONS.append({'name': 'workflow.' + name, 'description': description,
        'inputSchema': {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False},
        'handler': lambda arguments, action=action: handle(action, arguments)})
