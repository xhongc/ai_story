"""Canvas-scoped PNG rendering with the shared artifact commit service."""
from django.http import Http404
from rest_framework.exceptions import APIException, ValidationError

from apps.mcp.errors import MCPToolError
from apps.workflows.layer_document import layer_asset_catalog, submit_layer_render
from apps.workflows.state_auth import authorize
from apps.workflows.state_observability import audit_state_tool


@audit_state_tool
def handle(action, arguments):
    token = arguments.get('state_token')

    def check_authorization():
        return authorize(token, capability='layer_render')

    try:
        user, canvas = check_authorization()
        payload = {key: value for key, value in arguments.items() if key != 'state_token'}
        if action == 'assets':
            if payload:
                raise ValidationError('素材查询包含未知字段。')
            return layer_asset_catalog(user, canvas)
        return submit_layer_render(user, canvas.pk, payload, check_authorization=check_authorization)
    except (APIException, Http404) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '图层渲染资源不可访问。'))) from exc


BASE = {'state_token': {'type': 'string'}}
TOOL_DEFINITIONS = []
for action, name, description, properties in [
    ('assets', 'list_layer_assets', '读取当前画布版本、图片素材和可保存产物的工作区。', BASE),
    ('render', 'render_layers', '将完整 v1 图层文档合成为工作区 PNG；重试沿用原请求 ID。',
     {**BASE, 'request_id': {'type': 'string', 'format': 'uuid'},
      'base_revision': {'type': 'integer', 'minimum': 0},
      'workspace_id': {'type': 'string', 'format': 'uuid'},
      'document': {'type': 'object', 'description': 'schema_version=1，包含 width、height 和有序 layers。'
                   '图片层使用目录返回的 asset_id，其他类型为 text、brush 和 arrow。'}}),
]:
    TOOL_DEFINITIONS.append({
        'name': f'workflow.{name}', 'description': description,
        'inputSchema': {'type': 'object', 'properties': properties,
                        'required': list(properties), 'additionalProperties': False},
        'handler': lambda arguments, action=action: handle(action, arguments),
    })
