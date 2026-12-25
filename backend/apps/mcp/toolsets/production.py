"""Read production facts; final approvals remain authenticated user decisions."""

from django.http import Http404
from rest_framework.exceptions import APIException, ValidationError

from apps.mcp.errors import MCPToolError
from apps.projects.production_service import read_production
from apps.workflows.state_auth import authorize
from apps.workflows.state_observability import audit_state_tool


@audit_state_tool
def read(arguments):
    try:
        if set(arguments) != {"state_token"}:
            raise ValidationError("只接受当前执行的 state_token。")
        user, canvas = authorize(
            arguments.get("state_token"), capability="production_read"
        )
        return read_production(user, canvas.pk)
    except (APIException, Http404) as exc:
        raise MCPToolError(str(getattr(exc, "detail", "无法读取当前作品状态"))) from exc


TOOL_DEFINITIONS = [
    {
        "name": "workflow.read_production_status",
        "description": "读取当前项目目标、当前画布成果定稿和版本绑定验收报告。定稿和交付确认由用户完成；历史报告不证明当前文件仍有效。",
        "inputSchema": {
            "type": "object",
            "properties": {"state_token": {"type": "string"}},
            "required": ["state_token"],
            "additionalProperties": False,
        },
        "handler": read,
    }
]


@audit_state_tool
def read_overview(arguments):
    from apps.workflows.work_overview import read_work_overview

    try:
        if set(arguments) != {"state_token"}:
            raise ValidationError("只接受当前执行的 state_token。")
        user, canvas = authorize(arguments.get("state_token"), capability="work_overview")
        return read_work_overview(user, canvas.pk)
    except (APIException, Http404) as exc:
        raise MCPToolError(str(getattr(exc, "detail", "无法读取当前工作概览"))) from exc


TOOL_DEFINITIONS.append({
    "name": "workflow.read_work_overview",
    "description": "读取当前画布的紧凑工作概览：版本、节点任务、待审批候选。各列表最多20项，明确未检查范围；不读取草稿，不作为提交基础。",
    "inputSchema": {
        "type": "object", "properties": {"state_token": {"type": "string"}},
        "required": ["state_token"], "additionalProperties": False,
    },
    "handler": read_overview,
})
