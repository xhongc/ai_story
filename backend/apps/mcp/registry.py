from django.conf import settings
from apps.mcp.toolsets.discovery import TOOL_DEFINITIONS as DISCOVERY_TOOLS
from apps.mcp.toolsets.workspace_events import TOOL_DEFINITIONS as WORKSPACE_EVENT_TOOLS
from apps.mcp.toolsets.state_history import TOOL_DEFINITIONS as HISTORY_TOOLS
from apps.mcp.toolsets.production import TOOL_DEFINITIONS as PRODUCTION_TOOLS
from apps.mcp.toolsets.layer_render import TOOL_DEFINITIONS as LAYER_RENDER_TOOLS

from apps.mcp.toolsets.node_execution import TOOL_DEFINITIONS as NODE_EXECUTION_TOOLS
from apps.mcp.toolsets.native_state import TOOL_DEFINITIONS as NATIVE_STATE_TOOLS
from apps.mcp.toolsets.composition_state import TOOL_DEFINITIONS as COMPOSITION_STATE_TOOLS
from apps.mcp.toolsets.workflow_state import TOOL_DEFINITIONS as WORKFLOW_STATE_TOOLS
from apps.mcp.toolsets.artifacts import TOOL_DEFINITIONS as ARTIFACT_TOOL_DEFINITIONS
from apps.mcp.toolsets.image import TOOL_DEFINITIONS as IMAGE_TOOL_DEFINITIONS
from apps.mcp.toolsets.workspace_media import TOOL_DEFINITIONS as WORKSPACE_MEDIA_TOOL_DEFINITIONS
from apps.mcp.toolsets.workspace_text import TOOL_DEFINITIONS as WORKSPACE_TEXT_TOOLS


TOOLSET_GROUPS = [
    {'key': 'discovery', 'name': '工具发现', 'description': '按组读取契约并调用业务工具。', 'tools': DISCOVERY_TOOLS},
    {'key': 'state_history', 'name': '状态历史', 'description': '真实提交摘要与详情。', 'tools': HISTORY_TOOLS},
    {'key': 'production', 'name': '创作与交付状态', 'description': '版本化目标、定稿及验收只读状态。', 'tools': PRODUCTION_TOOLS},
    {'key': 'layer_render', 'name': '图层渲染', 'description': '授权图片素材和 PNG 渲染。', 'tools': LAYER_RENDER_TOOLS},
    {'key': 'workspace_text', 'name': '工作区文件', 'description': '工作区文件检索、分段读取、整理、回收恢复、操作回执及本地媒体检查。', 'tools': WORKSPACE_TEXT_TOOLS},
    {'key': 'node_execution', 'name': '受控节点执行', 'description': '独立授权的节点执行与请求核对。', 'tools': NODE_EXECUTION_TOOLS},
    {'key': 'native_state', 'name': '画布与分镜状态', 'description': '当前画布及所属项目分镜的版本化编辑。', 'tools': NATIVE_STATE_TOOLS},
    {'key': 'composition_state', 'name': '剪辑时间线状态', 'description': '当前画布独立授权的时间线读写与素材目录。', 'tools': COMPOSITION_STATE_TOOLS},
    {'key': 'workflow_state', 'name': '导演台状态', 'description': '当前画布授权范围内的版本化读写。', 'tools': WORKFLOW_STATE_TOOLS},
    {
        'key': 'workspace_media',
        'name': '漫剧媒体生成',
        'description': '会话授权、异步生成与私有工件保存。',
        'tools': WORKSPACE_MEDIA_TOOL_DEFINITIONS + WORKSPACE_EVENT_TOOLS,
    },
    {
        'key': 'image',
        'name': '图片生成',
        'description': '面向 agent 的文生图与图片产物生成工具。',
        'tools': IMAGE_TOOL_DEFINITIONS,
    },
    {
        'key': 'artifacts',
        'name': '产物保存',
        'description': '保存并返回前端可渲染的 agent 产物。',
        'tools': ARTIFACT_TOOL_DEFINITIONS,
    }
]

TOOL_DEFINITIONS = (
    DISCOVERY_TOOLS
    + HISTORY_TOOLS
    + PRODUCTION_TOOLS
    + NODE_EXECUTION_TOOLS
    + LAYER_RENDER_TOOLS
    + NATIVE_STATE_TOOLS
    + WORKFLOW_STATE_TOOLS
    + COMPOSITION_STATE_TOOLS
    + IMAGE_TOOL_DEFINITIONS
    + ARTIFACT_TOOL_DEFINITIONS
    + WORKSPACE_MEDIA_TOOL_DEFINITIONS
    + WORKSPACE_EVENT_TOOLS
    + WORKSPACE_TEXT_TOOLS
)
TOOLS_BY_NAME = {item['name']: item for item in TOOL_DEFINITIONS}
LEGACY_UNSCOPED_TOOLS = {item['name'] for item in IMAGE_TOOL_DEFINITIONS + ARTIFACT_TOOL_DEFINITIONS}


def tool_enabled(name):
    return name not in LEGACY_UNSCOPED_TOOLS or settings.MCP_ENABLE_LEGACY_UNSCOPED_TOOLS


def list_tools(profile=None):
    return [
        {
            'name': item['name'],
            'description': item['description'],
            'inputSchema': item['inputSchema'],
        }
        for item in TOOL_DEFINITIONS
        if tool_enabled(item['name']) and (profile != 'discovery' or item in DISCOVERY_TOOLS)
    ]


def list_tool_groups():
    enabled_tools = {item['name']: item for item in list_tools()}
    groups = []
    for group in TOOLSET_GROUPS:
        tools = [enabled_tools[item['name']] for item in group['tools'] if item['name'] in enabled_tools]
        if tools:
            groups.append({
                'key': group['key'],
                'name': group['name'],
                'description': group['description'],
                'tool_count': len(tools),
                'tools': tools,
            })
    return groups


def call_tool(name, arguments=None):
    from apps.mcp.errors import MCPToolError

    tool = TOOLS_BY_NAME.get(name)
    if not tool:
        raise MCPToolError(f'未找到工具: {name}')
    if not tool_enabled(name):
        raise MCPToolError('此旧工具已停用，请使用带会话或运行授权的工具。')
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise MCPToolError('arguments 必须是对象')
    from apps.models.audit import audit_context
    with audit_context(source='mcp'):
        return tool['handler'](arguments)
