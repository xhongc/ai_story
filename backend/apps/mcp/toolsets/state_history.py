"""Scoped history discovery and detail reads."""
from django.http import Http404
from rest_framework.exceptions import APIException, ValidationError

from apps.mcp.errors import MCPToolError
from apps.workflows.state_auth import authorize
from apps.workflows.state_history import read_history
from apps.workflows.state_observability import audit_state_tool


@audit_state_tool
def read(arguments):
    try:
        if set(arguments) - {'state_token', 'surface', 'before', 'change_id'}:
            raise ValidationError('历史查询包含未知字段。')
        if 'before' in arguments and 'change_id' in arguments:
            raise ValidationError('详情与分页不能同时查询。')
        user, canvas = authorize(arguments.get('state_token'), capability='state_history')
        return read_history(user, canvas.pk, arguments.get('surface'),
                            **{key: arguments[key] for key in ('before', 'change_id') if key in arguments})
    except (APIException, Http404) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '历史记录不可访问。'))) from exc


TOOL_DEFINITIONS = [{
    'name': 'workflow.read_state_history',
    'description': '查询当前画布或所属项目分镜的真实提交历史。默认返回20条摘要，next_before续页；change_id读取原始详情。历史不是当前状态，禁止直接覆盖恢复。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
        'required': ['state_token', 'surface'], 'properties': {
            'state_token': {'type': 'string'},
            'surface': {'type': 'string', 'enum': ['graph', 'director', 'storyboard', 'composition']},
            'before': {'type': 'string', 'format': 'uuid'},
            'change_id': {'type': 'string', 'format': 'uuid'},
        }},
    'handler': read,
}]
