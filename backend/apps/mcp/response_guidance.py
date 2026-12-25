"""Presentation guidance derived from facts, never an execution authorization."""
from django.http import Http404

from apps.mcp.errors import MCPToolError


def error_result(exc):
    """Keep the legacy error string while exposing conservative recovery semantics."""
    cause = exc
    while isinstance(cause, MCPToolError) and cause.__cause__ is not None:
        cause = cause.__cause__
    status = getattr(cause, 'status_code', None)
    if status == 409:
        code = 'state_conflict'
        action = '重新读取目标状态并核对差异；不要强制覆盖，也不要自动重提修改。'
    elif status in (401, 403):
        code = 'authorization_required'
        action = '停止当前操作，获取当前工作范围的有效授权；不要尝试其他接口绕过。'
    elif status == 404 or isinstance(cause, Http404):
        code = 'resource_unavailable'
        action = '核对当前目标及访问范围；不要创建替代资源。'
    elif status == 400:
        code = 'invalid_request'
        action = '根据当前契约核对参数；修改请求参数时不要复用已提交请求的 request_id。'
    elif isinstance(exc, MCPToolError):
        code = 'tool_error'
        action = '依据错误核对原请求和当前状态；不要自动重试有副作用的操作。'
    else:
        # Unexpected failures may contain credentials or provider internals.
        return {
            'error': '工具处理异常，操作结果可能尚未确定。',
            'error_code': 'internal_error',
            'guidance': {'next_steps': ['先查询原请求回执或任务状态；不要换 request_id 重复提交。']},
        }
    message = str(exc) if isinstance(exc, MCPToolError) else str(getattr(cause, 'detail', '资源不可访问。'))
    return {'error': message, 'error_code': code, 'guidance': {'next_steps': [action]}}


def with_guidance(result, tool_name=None):
    """Add hints only for explicit top-level facts; preserve domain-provided guidance."""
    if not isinstance(result, dict) or 'guidance' in result:
        return result
    domain_steps = {
        'workflow.read_canvas_graph': [
            '完整候选遗漏已有节点或边表示删除，保留无关内容与稳定 ID；先校验再提交，需审核时保存候选。',
            '动态图展开须先 preview_node_expansion，核对 changes/protected_fields/warnings，再原样提交 document 与 expansion；展开不生成媒体。',
        ],
        'workflow.read_storyboards': [
            '先 validate_storyboards 查看 impact；素材、剪辑和成片关联是待核对范围，不代表已自动替换。unknown不能解释为没有影响。',
            '只提交分镜领域候选，保留媒体关联与系统事实；需审核时 propose_storyboards。',
        ],
        'workflow.read_composition': [
            '先 list_composition_assets，原样引用目录素材，不编造 URL 或时长；时间线使用独立 revision。',
            '构造完整候选后校验并提交；需审核时 propose_composition；写入不表示成片已渲染。',
        ],
        'workflow.read_director_scene': [
            '按当前场景契约修改完整候选，保留无关对象与资产引用；使用场景返回的 revision，需审核时保存候选。',
        ],
        'workflow.list_project_assets': [
            '需要修改绑定时先读取全部分页；分页版本不一致则重读；保留无关绑定，写入仍需本轮独立授权。',
        ],
    }
    if tool_name == 'workflow.read_canvas_graph' and result.get('view') == 'node_index':
        steps = ['索引只用于定位节点，不能提交；next_offset非空时沿用本页revision续读，编辑前读取完整画布。']
    else:
        steps = domain_steps.get(tool_name)
    if steps:
        return {**result, 'guidance': {'next_steps': steps}}
    status = result.get('status')
    steps = {
        'queued': '任务已入队，尚未完成；保留任务句柄查询，不要重复提交。',
        'pending': '请求仍在等待处理，尚未完成；核对原请求，不要重复提交。',
        'running': '任务正在执行；使用原任务句柄查询，不要重新生成。',
        'pending_approval': '当前操作需要用户审批；向用户展示待审批项，等待审批结果。',
        'unknown': '结果尚未确定；查询原任务或对账，不要重新提交付费操作。',
        'committed': '状态已保存；这不代表媒体已生成、作品已渲染或已交付。',
        'failed': '任务失败；根据错误说明处理，不要自动重试付费操作。',
        'cancelled': '任务已取消；如需重新执行，应重新核对用户意图和有效授权。',
    }
    if status in steps:
        return {**result, 'guidance': {'next_steps': [steps[status]]}}
    if result.get('valid') is True:
        return {**result, 'guidance': {'next_steps': [
            '预检通过，尚未保存；提交仍需有效授权和基础版本检查，以成功回执为准。',
        ]}}
    return result
