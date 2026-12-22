"""Versioned graph and domain storyboard state in the current canvas grant."""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import APIException
from apps.mcp.errors import MCPToolError
from apps.workflows.state_auth import authorize
from apps.workflows.models import WorkflowCanvas
from apps.workflows.graph_state import read_graph, validate_graph, commit_graph
from apps.projects.storyboard_state import read_storyboards, validate_storyboards, commit_storyboards


def handle(kind, action, arguments):
    try:
        with transaction.atomic():
            user, canvas = authorize(arguments.get('state_token'), capability=kind)
            WorkflowCanvas.objects.select_for_update().get(pk=canvas.pk)
            user, canvas = authorize(arguments.get('state_token'), capability=kind)
            payload = {key: arguments.get(key) for key in ('schema_version', 'base_revision', 'request_id', 'document')}
            if kind == 'graph':
                if action == 'read':
                    return read_graph(user, canvas.pk)
                if action == 'validate':
                    return validate_graph(user, canvas.pk, payload)
                return commit_graph(user, canvas.pk, payload)
            if action == 'read':
                return read_storyboards(user, canvas.project_id)
            if action == 'validate':
                return validate_storyboards(user, canvas.project_id, payload)
            return commit_storyboards(user, canvas.project_id, payload)
    except (APIException, DjangoValidationError, Http404, ValueError, TypeError) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '状态请求无效'))) from exc


TOOL_DEFINITIONS = []
for kind, noun in [('graph', 'canvas_graph'), ('storyboard', 'storyboards')]:
    for action in ('read', 'validate', 'commit'):
        properties = {'state_token': {'type': 'string', 'description': '当前执行授权，不展示给用户'}}
        if action != 'read':
            properties.update(schema_version={'type': 'integer', 'enum': [1]},
                              base_revision={'type': 'integer', 'minimum': 0} if kind == 'graph' else {'type': 'string'},
                              document={'type': 'object', 'description': 'read 返回的完整文档，保留无关字段及 ID'})
        if action == 'commit':
            properties['request_id'] = {'type': 'string', 'minLength': 1, 'maxLength': 100}
        TOOL_DEFINITIONS.append({'name': f'workflow.{action}_{noun}',
            'description': f'{action} 当前授权画布的{noun}状态。先读取契约；预检不写入；提交须基础版本，冲突重读，不触发生成或执行。',
            'inputSchema': {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False},
            'handler': lambda arguments, kind=kind, action=action: handle(kind, action, arguments)})
