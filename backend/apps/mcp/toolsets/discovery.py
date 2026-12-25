"""A stable small entry point for hosts without dynamic tool registration."""
from apps.mcp.errors import MCPToolError

BROKER_NAMES = {'tools.discover', 'tools.invoke'}


def discover(arguments):
    from apps.mcp.registry import list_tool_groups
    if set(arguments) - {'group', 'offset'}:
        raise MCPToolError('发现请求包含未知字段。')
    groups = [group for group in list_tool_groups() if group['key'] != 'discovery']
    if 'group' not in arguments:
        if 'offset' in arguments:
            raise MCPToolError('分页必须指定工具组。')
        return {'groups': [{key: row[key] for key in ('key', 'name', 'description', 'tool_count')}
                           for row in groups],
                'guidance': {'next_steps': ['选择相关 group 读取工具契约，再用 tools.invoke 调用；发现结果不授予访问权限。']}}
    group = next((row for row in groups if row['key'] == arguments['group']), None)
    if group is None:
        raise MCPToolError('工具组不存在或已停用。')
    offset = arguments.get('offset', 0)
    if type(offset) is not int or offset < 0 or offset > 10000:
        raise MCPToolError('工具索引偏移无效。')
    page = group['tools'][offset:offset + 10]
    return {'group': group['key'], 'tools': page,
            'next_offset': offset + 10 if offset + 10 < len(group['tools']) else None}


def invoke(arguments):
    from apps.mcp.registry import call_tool
    if set(arguments) != {'name', 'arguments'}:
        raise MCPToolError('调用必须包含 name 与 arguments。')
    name = arguments['name']
    if not isinstance(name, str) or name in BROKER_NAMES:
        raise MCPToolError('不允许递归调用工具入口。')
    from apps.mcp.response_guidance import with_guidance
    return with_guidance(call_tool(name, arguments['arguments']), name)


TOOL_DEFINITIONS = [
    {'name': 'tools.discover',
     'description': '发现 AI Story 工具。无参数返回业务组索引（画布/分镜、导演台、剪辑、历史、作品状态、文件、媒体生成与事件、执行、渲染）；指定group分页返回参数契约。发现后用tools.invoke调用。',
     'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
         'group': {'type': 'string'}, 'offset': {'type': 'integer', 'minimum': 0}}},
     'handler': discover},
    {'name': 'tools.invoke',
     'description': '按tools.discover返回的完整契约调用业务工具。保留原授权、版本检查和幂等行为，不扩大权限。',
     'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['name', 'arguments'],
                     'properties': {'name': {'type': 'string'}, 'arguments': {'type': 'object'}}},
     'handler': invoke},
]
