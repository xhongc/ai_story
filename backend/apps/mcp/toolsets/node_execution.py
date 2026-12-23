"""Scoped node commands; editing grants alone never permit paid execution."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import APIException, ValidationError

from apps.mcp.errors import MCPToolError
from apps.workflows.execution_service import submit_execution, read_execution_request
from apps.workflows.models import WorkflowCanvas
from apps.workflows.serializers import WorkflowNodeRunSerializer
from apps.workflows.state_auth import authorize, execution_claims, image_batch_claims
from apps.workflows.state_observability import audit_state_tool


@audit_state_tool
def handle(action, arguments):
    try:
        allowed = {"state_token", "request_id"}
        if action == "execute":
            allowed |= {"schema_version", "base_revision", "nodes"}
        if set(arguments) - allowed:
            raise ValidationError("包含未知的执行字段")
        key = arguments.get("request_id")
        if not isinstance(key, str) or not key.strip() or len(key) > 255:
            raise ValidationError("需要 request_id，响应不确定时重试原键")
        if action == "image_batch":
            from uuid import uuid4
            from django.core.cache import cache
            from apps.workflows.image_derivation import derive_images
            user, canvas, grant = image_batch_claims(arguments["state_token"])
            payload = {
                "operation": "batch", "request_id": key, "node_id": grant["node_id"],
                "count": grant["count"], "base_revision": grant["base_revision"],
            }
            try:
                return derive_images(user, canvas.pk, payload, batch_grant=grant)
            except ValidationError as exc:
                if not isinstance(exc.detail, dict) or exc.detail.get('code') != 'image_batch_budget_exceeded':
                    raise
                approval_id = uuid4().hex
                budget = exc.detail['budget']
                cache.set(f'image-batch-approval:{user.pk}:{canvas.pk}:{approval_id}', {
                    'payload': payload, 'grant': grant,
                    'quote': {field: str(budget[field]) for field in ('unit', 'amount')},
                }, timeout=300)
                cache.set(f'image-batch-pending:{user.pk}:{canvas.pk}', {
                    'approval_id': approval_id, 'budget': {field: str(value) for field, value in budget.items()},
                    'node_id': grant['node_id'], 'count': grant['count'],
                }, timeout=300)
                return {'status': 'pending_approval', 'approval_id': approval_id, 'budget': budget}
        with transaction.atomic():
            capability = "node_execution" if action == "execute" else "graph"
            user, canvas = authorize(
                arguments.get("state_token"), capability=capability
            )
            WorkflowCanvas.objects.select_for_update().get(pk=canvas.pk)
            user, canvas = authorize(
                arguments.get("state_token"), capability=capability
            )
            if action == "execute":
                user, canvas, grant = execution_claims(arguments.get("state_token"))
                if (
                    type(arguments.get("schema_version")) is not int
                    or arguments["schema_version"] != 1
                ):
                    raise ValidationError("不支持的执行请求版本")
                nodes = arguments.get("nodes")
                if not isinstance(nodes, list):
                    raise ValidationError("nodes 必须是节点执行参数数组")
                for node in nodes:
                    if not isinstance(node, dict) or set(node) - {
                        "node_id",
                        "input_payload",
                        "expected_contract_version",
                        "expected_schema_version",
                    }:
                        raise ValidationError("节点执行字段无效；上游事实由服务端读取")
                items = [{**node, "trigger_source": "agent"} for node in nodes]
                revision = arguments.get("base_revision")
                try:
                    runs, replayed = submit_execution(
                        user, canvas.pk, items, request_id=key, kind="selection",
                        base_revision=revision, agent_grant=grant,
                    )
                except ValidationError as exc:
                    if not isinstance(exc.detail, dict) or exc.detail.get('code') != 'node_execution_budget_exceeded':
                        raise
                    from uuid import uuid4
                    from django.core.cache import cache

                    approval_id = uuid4().hex
                    prefix = f'{user.pk}:{canvas.pk}'
                    summary = {'approval_id': approval_id, 'budget': exc.detail['budget'], 'count': len(items)}
                    cache.set(f'node-execution-approval:{prefix}:{approval_id}', {
                        'items': items, 'revision': revision, 'request_id': key.strip(), 'grant': grant,
                        'quote': str(exc.detail['budget_approval']), 'summary': summary,
                    }, timeout=300)
                    cache.set(f'node-execution-pending:{prefix}', approval_id, timeout=300)
                    return {'status': 'pending_approval', **summary}
                return {
                    "request_id": key,
                    "replayed": replayed,
                    "status": "accepted",
                    "runs": WorkflowNodeRunSerializer(runs, many=True).data,
                    "detail": "已受理不代表生成完成；查询原请求确认结果。本轮结束后尚未启动的任务不再调用模型。",
                }
            command, runs = read_execution_request(user, canvas.pk, key)
            from apps.workflows.image_derivation import image_batch_settlement

            return {
                "request_id": command.request_id,
                "kind": command.kind,
                "records_complete": len(runs) == len(command.run_ids),
                **({"budget": image_batch_settlement(command, runs)}
                   if command.payload.get('image_batch_budget') or command.payload.get('node_execution_budget') else {}),
                "runs": WorkflowNodeRunSerializer(runs, many=True).data,
            }
    except (APIException, DjangoValidationError, Http404, ValueError, TypeError) as exc:
        raise MCPToolError(str(getattr(exc, "detail", "节点执行请求无效"))) from exc


TOKEN = {"type": "string", "description": "当前运行凭据，不展示给用户"}
KEY = {"type": "string", "minLength": 1, "maxLength": 255}
TOOL_DEFINITIONS = [
    {
        "name": "workflow.execute_image_batch",
        "description": "提交用户本轮授权的一批图片。源节点、张数、画布版本和模型由授权固定。返回 execution_request_id 用于查询。回执丢失时使用原 request_id。",
        "inputSchema": {
            "type": "object", "additionalProperties": False,
            "required": ["state_token", "request_id"],
            "properties": {"state_token": TOKEN, "request_id": {**KEY, "maxLength": 100}},
        },
        "handler": lambda arguments: handle("image_batch", arguments),
    },
    {
        "name": "workflow.execute_nodes",
        "description": "明确命令：执行当前画布已单独授权的节点，可能收费。先读节点契约与画布版本。每节点本轮最多一次；重复请求用原键和参数。授权不会因图编辑自动扩大。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "state_token",
                "request_id",
                "schema_version",
                "base_revision",
                "nodes",
            ],
            "properties": {
                "state_token": TOKEN,
                "request_id": KEY,
                "schema_version": {"type": "integer", "enum": [1]},
                "base_revision": {"type": "integer", "minimum": 0},
                "nodes": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 200,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["node_id"],
                        "properties": {
                            "node_id": {"type": "string"},
                            "input_payload": {"type": "object"},
                            "expected_contract_version": {"type": "string"},
                            "expected_schema_version": {"type": "string"},
                        },
                    },
                },
            },
        },
        "handler": lambda arguments: handle("execute", arguments),
    },
    {
        "name": "workflow.read_execution_request",
        "description": "只读查询当前画布原 request_id 的任务和真实结果。pending/queued 不表示生成成功；不完整记录不得自动重建任务。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["state_token", "request_id"],
            "properties": {"state_token": TOKEN, "request_id": KEY},
        },
        "handler": lambda arguments: handle("read", arguments),
    },
]
