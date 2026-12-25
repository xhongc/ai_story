"""Versioned graph and domain storyboard state in the current canvas grant."""
from django.core.exceptions import ValidationError as DjangoValidationError
from uuid import UUID
from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import APIException
from apps.mcp.errors import MCPToolError
from apps.workflows.state_auth import authorize
from apps.workflows.models import WorkflowCanvas
from apps.workflows.graph_state import METADATA_SCHEMA, read_graph, read_graph_node_index, validate_graph, commit_graph
from apps.projects.storyboard_state import read_storyboards, validate_storyboards, commit_storyboards
from apps.workflows.state_observability import audit_state_tool
from apps.workflows.state_service import read_state_history


@audit_state_tool
def handle(kind, action, arguments):
    try:
        with transaction.atomic():
            if kind == 'project_assets':
                from rest_framework.exceptions import ValidationError
                from apps.projects.asset_catalog import binding_revision, read_asset_catalog, replace_bindings
                from apps.projects.serializers import ProjectAssetBindingUpdateSerializer

                if action == 'commit':
                    def check_authorization():
                        return authorize(arguments.get('state_token'), capability='project_asset_bindings')

                    user, canvas = check_authorization()
                    if not arguments.get('request_id'):
                        raise ValidationError('需要请求 ID。')
                    serializer = ProjectAssetBindingUpdateSerializer(data={'asset_ids': arguments.get('asset_ids')})
                    serializer.is_valid(raise_exception=True)
                    result = replace_bindings(
                        user, canvas.project_id, serializer.validated_data['asset_ids'],
                        base_revision=arguments.get('base_revision'), request_id=arguments['request_id'],
                        check_authorization=check_authorization,
                    )
                    return {'revision': result['revision']}
                bound_only = arguments.get('bound_only', True)
                if type(bound_only) is not bool:
                    raise ValidationError('bound_only 必须是布尔值。')
                user, canvas = authorize(arguments.get('state_token'),
                                         capability=kind if bound_only else 'project_asset_bindings')
                offset = arguments.get('offset', 0)
                if type(offset) is not int or not 0 <= offset <= 1000000:
                    raise ValidationError('资产列表偏移无效。')
                from apps.projects.storyboard_state import owned_project

                project = owned_project(user, canvas.project_id)
                return {**read_asset_catalog(user, project, bound_only=bound_only, offset=offset, limit=50),
                        'revision': binding_revision(project)}
            if kind == 'project_create':
                from rest_framework.exceptions import ValidationError
                from apps.projects.project_lifecycle import create_project

                token = arguments.get('state_token')
                if set(arguments) - {'state_token', 'name', 'original_topic', 'description'}:
                    raise ValidationError('项目创建包含未知字段')

                def check_project_creation():
                    return authorize(token, capability=kind, include_claims=True)

                user, _, claims = check_project_creation()
                return create_project(user, {
                    'name': arguments.get('name'), 'original_topic': arguments.get('original_topic'),
                    'description': arguments.get('description', ''),
                    'request_id': claims['project_create_request_id'],
                }, check_authorization=check_project_creation)
            if kind == 'project_metadata':
                from apps.projects.project_metadata import commit_metadata, read_metadata

                def check_authorization():
                    return authorize(arguments.get('state_token'),
                                     capability='graph' if action == 'read' else kind)

                user, canvas = check_authorization()
                if action == 'read':
                    return read_metadata(canvas.project)
                payload = {key: arguments.get(key) for key in ('base_revision', 'request_id', 'document')}
                return commit_metadata(user, canvas.project_id, payload, source='agent',
                                       check_authorization=check_authorization)
            if kind == 'project_delete':
                from apps.projects.project_lifecycle import propose_project_delete

                def check_authorization():
                    return authorize(arguments.get('state_token'), capability='graph')

                user, canvas = check_authorization()
                return propose_project_delete(user, canvas.project_id, UUID(str(arguments.get('proposal_id'))),
                                              arguments.get('base_revision'), check_authorization=check_authorization)
            if kind == 'canvas_create':
                from rest_framework.exceptions import ValidationError
                from apps.workflows.serializers import WorkflowCanvasCreateSerializer

                token = arguments.get('state_token')
                user, canvas, claims = authorize(token, capability=kind, include_claims=True)
                if set(arguments) - {'state_token', 'name', 'description'}:
                    raise ValidationError('画布创建包含未知字段')
                serializer = WorkflowCanvasCreateSerializer(data={
                    'name': arguments.get('name'), 'description': arguments.get('description', ''),
                    'project': str(canvas.project_id), 'request_id': claims['canvas_create_request_id'],
                }, context={'actor': user, 'check_authorization': lambda: authorize(token, capability=kind)})
                serializer.is_valid(raise_exception=True)
                serializer.save()
                return serializer.data
            capability = 'graph' if kind in ('capabilities', 'expansion') else kind
            user, canvas = authorize(arguments.get('state_token'), capability=capability)
            if action == 'propose_delete':
                from apps.workflows.canvas_lifecycle import propose_canvas_delete
                return propose_canvas_delete(user, canvas.pk, UUID(str(arguments.get('proposal_id'))),
                                             arguments.get('base_revision'))
            if action == 'history':
                return {'changes': read_state_history(user, canvas.pk, kind)}
            WorkflowCanvas.objects.select_for_update().get(pk=canvas.pk)
            user, canvas = authorize(arguments.get('state_token'), capability=capability)
            if kind == 'capabilities':
                from apps.workflows.node_capabilities import read_capabilities
                return read_capabilities(user, canvas.pk, arguments.get('node_id'))
            if kind == 'expansion':
                from rest_framework.exceptions import ValidationError
                if set(arguments) - {'state_token', 'node_id', 'schema_version', 'base_revision', 'run_id'}:
                    raise ValidationError('展开预览包含未知字段')
                from apps.workflows.expansion_service import preview_expansion
                return preview_expansion(user, canvas.pk, arguments.get('node_id'),
                    {key: arguments[key] for key in ('schema_version', 'base_revision', 'run_id') if key in arguments})
            payload = {key: arguments.get(key) for key in ('schema_version', 'base_revision', 'request_id', 'document')}
            if kind == 'graph':
                if action in ('validate', 'commit') and 'canvas_metadata' in arguments:
                    payload['canvas_metadata'] = arguments['canvas_metadata']
                if 'expansion' in arguments:
                    payload['expansion'] = arguments['expansion']
                if action == 'read':
                    if arguments.get('view') == 'node_index':
                        return read_graph_node_index(user, canvas.pk, offset=arguments.get('offset', 0),
                                                     revision=arguments.get('revision'))
                    return read_graph(user, canvas.pk)
                if action == 'validate':
                    return validate_graph(user, canvas.pk, payload)
                if action == 'propose':
                    from apps.workflows.graph_proposals import propose_graph
                    return propose_graph(user, canvas.pk, UUID(str(arguments.get('proposal_id'))), payload)
                return commit_graph(user, canvas.pk, payload)
            if action == 'read':
                return read_storyboards(user, canvas.project_id)
            if action == 'propose':
                from apps.workflows.graph_proposals import propose_graph
                return propose_graph(user, canvas.pk, UUID(str(arguments.get('proposal_id'))),
                                     payload, surface='storyboard')
            if action == 'validate':
                from apps.workflows.production_continuity import storyboard_impact
                result = validate_storyboards(user, canvas.project_id, payload)
                return {**result, 'impact': storyboard_impact(user, canvas.pk, payload)}
            return commit_storyboards(user, canvas.project_id, payload)
    except (APIException, DjangoValidationError, Http404, ValueError, TypeError) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '状态请求无效'))) from exc


TOOL_DEFINITIONS = [{
    'name': 'workflow.commit_project_asset_bindings',
    'description': '本轮授权后提交当前项目完整的可访问资产绑定列表。使用目录版本和原请求 ID。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
                    'required': ['state_token', 'base_revision', 'request_id', 'asset_ids'],
                    'properties': {'state_token': {'type': 'string'}, 'base_revision': {'type': 'string'},
                                   'request_id': {'type': 'string', 'format': 'uuid'},
                                   'asset_ids': {'type': 'array', 'items': {'type': 'string', 'format': 'uuid'}}}},
    'handler': lambda arguments: handle('project_assets', 'commit', arguments),
}, {
    'name': 'workflow.list_project_assets',
    'description': '默认读取当前项目已绑定的可访问资产。获本轮绑定写入授权后，可用 bound_only=false 查询可绑定资产，通过 is_bound 区分。每页最多 50 条。',
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['state_token'],
                    'properties': {'state_token': {'type': 'string'},
                                   'bound_only': {'type': 'boolean', 'default': True},
                                   'offset': {'type': 'integer', 'minimum': 0, 'maximum': 1000000}}},
    'handler': lambda arguments: handle('project_assets', 'read', arguments),
}, {
    'name': 'workflow.propose_project_delete',
    'description': '按 read_project_metadata 返回的版本，为当前项目创建待人工审批的删除候选。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
                    'required': ['state_token', 'proposal_id', 'base_revision'],
                    'properties': {key: {'type': 'string'}
                                   for key in ('state_token', 'proposal_id', 'base_revision')}},
    'handler': lambda arguments: handle('project_delete', 'propose', arguments),
}, {
    'name': 'workflow.create_project',
    'description': '本轮显式授权后创建一个独立项目。重试使用原名称、主题和描述。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
                    'required': ['state_token', 'name', 'original_topic'],
                    'properties': {key: {'type': 'string'}
                                   for key in ('state_token', 'name', 'original_topic', 'description')}},
    'handler': lambda arguments: handle('project_create', 'create', arguments),
}, {
    'name': 'workflow.create_canvas',
    'description': '本轮显式授权后，在当前项目创建一张画布。重试沿用原名称和描述。',
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['state_token', 'name'],
                    'properties': {'state_token': {'type': 'string'}, 'name': {'type': 'string'},
                                   'description': {'type': 'string'}}},
    'handler': lambda arguments: handle('canvas_create', 'create', arguments),
}]
for action, fields in [
    ('read', {}),
    ('commit', {'base_revision': {'type': 'string'}, 'request_id': {'type': 'string'},
                'document': {'type': 'object', 'required': ['name', 'description'],
                             'additionalProperties': False,
                             'properties': {'name': {'type': 'string'}, 'description': {'type': 'string'}}}}),
]:
    properties = {'state_token': {'type': 'string'}, **fields}
    TOOL_DEFINITIONS.append({
        'name': f'workflow.{action}_project_metadata',
        'description': ('读取当前项目的名称、描述和版本。' if action == 'read'
                        else '本轮授权后提交当前项目的完整名称和描述。重试使用原请求。'),
        'inputSchema': {'type': 'object', 'additionalProperties': False,
                        'properties': properties, 'required': list(properties)},
        'handler': lambda arguments, action=action: handle('project_metadata', action, arguments),
    })
for kind, noun in [('graph', 'canvas_graph'), ('storyboard', 'storyboards')]:
    TOOL_DEFINITIONS.append({
        'name': f'workflow.list_{noun}_history',
        'description': '读取当前授权范围内最近 50 条版本历史摘要。',
        'inputSchema': {'type': 'object', 'properties': {'state_token': {'type': 'string'}},
                        'required': ['state_token'], 'additionalProperties': False},
        'handler': lambda arguments, kind=kind: handle(kind, 'history', arguments),
    })
    for action in ('read', 'validate', 'commit', 'propose'):
        properties = {'state_token': {'type': 'string', 'description': '当前执行授权，不展示给用户'}}
        if action != 'read':
            properties.update(schema_version={'type': 'integer', 'enum': [1]},
                              base_revision={'type': 'integer', 'minimum': 0} if kind == 'graph' else {'type': 'string'},
                              document={'type': 'object', 'description': 'read 返回的完整文档，保留无关字段及 ID'})
        if action == 'commit':
            properties['request_id'] = {'type': 'string', 'minLength': 1, 'maxLength': 100}
        if action == 'propose':
            properties['proposal_id'] = {'type': 'string', 'format': 'uuid'}
        required = list(properties)
        if kind == 'graph' and action == 'read':
            properties.update(view={'type': 'string', 'enum': ['node_index']},
                              offset={'type': 'integer', 'minimum': 0, 'maximum': 2000},
                              revision={'type': 'integer', 'minimum': 0})
        if kind == 'graph' and action in ('validate', 'commit'):
            properties['canvas_metadata'] = METADATA_SCHEMA
            properties['expansion'] = {'type': 'object', 'description': '共享展开预览返回的完整引用；按原文档提交以记录托管基线。可选，不新增执行授权。'}
        TOOL_DEFINITIONS.append({'name': f'workflow.{action}_{noun}',
            'description': ('保存待用户审核的候选，不修改正式状态。' if action == 'propose' else
                            '读取完整画布；发现节点可使用 view=node_index 按 50 条分页，续页传 revision 和 next_offset。索引不用于提交。'
                            if kind == 'graph' and action == 'read' else
                            f'{action} 当前授权画布的{noun}状态。先读取契约，提交须基础版本。'),
            'inputSchema': {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False},
            'handler': lambda arguments, kind=kind, action=action: handle(kind, action, arguments)})

TOOL_DEFINITIONS.append({
    'name': 'workflow.propose_canvas_delete',
    'description': '为当前授权画布提交待人工审批的删除候选。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
                    'required': ['state_token', 'proposal_id', 'base_revision'],
                    'properties': {'state_token': {'type': 'string'}, 'proposal_id': {'type': 'string', 'format': 'uuid'},
                                   'base_revision': {'type': 'integer', 'minimum': 0}}},
    'handler': lambda arguments: handle('graph', 'propose_delete', arguments),
})

TOOL_DEFINITIONS.append({
    'name': 'workflow.read_node_capabilities',
    'description': '读取当前授权画布的节点执行契约和可用动态结构定义；可指定 node_id。只读，不执行生成，也不扩大现有授权。',
    'inputSchema': {'type': 'object', 'required': ['state_token'], 'additionalProperties': False,
                    'properties': {'state_token': {'type': 'string'}, 'node_id': {'type': 'string'}}},
    'handler': lambda arguments: handle('capabilities', 'read', arguments),
})


TOOL_DEFINITIONS.append({
    'name': 'workflow.preview_node_expansion',
    'description': '为当前画布动态结构节点构造完整展开候选，保留稳定 ID 和人工修改。只预览，不写业务图、不执行模型。用 commit_canvas_graph 原样提交 document、expansion、base_revision 和 request_id；无差异不必提交。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
                    'required': ['state_token', 'node_id', 'schema_version', 'base_revision'],
                    'properties': {'state_token': {'type': 'string'}, 'node_id': {'type': 'string'},
                                   'schema_version': {'type': 'integer', 'enum': [1]},
                                   'base_revision': {'type': 'integer', 'minimum': 0},
                                   'run_id': {'type': 'string', 'description': '可选，使用该节点已完成执行；默认最近完成记录，旧节点无记录时读取服务端结果。'}}},
    'handler': lambda arguments: handle('expansion', 'preview', arguments),
})
