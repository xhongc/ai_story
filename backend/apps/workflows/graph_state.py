"""Canonical graph state adapter shared by the HTTP editor and MCP."""
from django.db import transaction
from rest_framework.exceptions import ValidationError
from .models import WorkflowNodeRun, WorkflowStateChange
from .director_contract import validate_value
import json
from .state_service import owned_canvas, edit_transaction, graph_snapshot, json_snapshot, check_revision


UUID = {'type': 'string', 'pattern': '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'}
NODE_PROPERTIES = {
    'id': UUID, 'node_key': {'type': 'string', 'minLength': 1, 'maxLength': 100},
    'node_type': {'type': 'string', 'minLength': 1, 'maxLength': 50},
    'title': {'type': 'string', 'maxLength': 255},
    'position_x': {'type': 'number'}, 'position_y': {'type': 'number'},
    'width': {'type': 'integer', 'minimum': 1, 'maximum': 20000},
    'height': {'type': 'integer', 'minimum': 1, 'maximum': 20000},
    'config_data': {'type': 'object'}, 'input_mapping': {'type': 'object'},
    'output_schema': {'type': 'object'}, 'is_enabled': {'type': 'boolean'},
}
EDGE_PROPERTIES = {
    'id': UUID, 'edge_key': {'type': 'string', 'minLength': 1, 'maxLength': 100},
    'source_node': UUID, 'target_node': UUID,
    'source_handle': {'type': 'string', 'maxLength': 100},
    'target_handle': {'type': 'string', 'maxLength': 100},
    'metadata': {'type': 'object'}, 'is_enabled': {'type': 'boolean'},
}
SCHEMA = {'type': 'object', 'required': ['nodes', 'edges'], 'additionalProperties': False,
          'properties': {kind: {'type': 'array', 'maxItems': 2000, 'items': {
              'type': 'object', 'additionalProperties': False, 'required': list(fields), 'properties': fields}}
              for kind, fields in [('nodes', NODE_PROPERTIES), ('edges', EDGE_PROPERTIES)]}}
METADATA_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['name', 'description'],
    'properties': {'name': {'type': 'string', 'minLength': 1, 'maxLength': 255},
                   'description': {'type': 'string'}},
}


def document_for(canvas):
    snapshot = json_snapshot(graph_snapshot(canvas))
    return {'nodes': snapshot['nodes'], 'edges': [
        {('source_node' if k == 'source_node_id' else 'target_node' if k == 'target_node_id' else k): v
         for k, v in edge.items()} for edge in snapshot['edges']]}


def read_graph_node_index(user, canvas_id, *, offset=0, revision=None):
    if type(offset) is not int or not 0 <= offset <= 2000:
        raise ValidationError('节点列表偏移无效。')
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
        if offset or revision is not None:
            check_revision(canvas, revision)
        rows = list(canvas.nodes.order_by('pk').values(
            'id', 'node_key', 'node_type', 'title', 'is_enabled',
        )[offset:offset + 51])
        return {
            'canvas_id': str(canvas.pk), 'revision': canvas.edit_revision, 'view': 'node_index',
            'items': json_snapshot(rows[:50]),
            'next_offset': offset + 50 if len(rows) > 50 else None,
        }


def read_graph(user, canvas_id):
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
        project = canvas.project
        return {'canvas_id': str(canvas.pk), 'revision': canvas.edit_revision,
                'project': {'id': str(project.pk), 'name': project.name,
                            'description': project.description, 'status': project.status},
                'canvas': {'name': canvas.name, 'description': canvas.description,
                           'project_id': str(canvas.project_id), 'status': canvas.status},
                'schema_version': 1, 'document': document_for(canvas),
                'contract': {'document_schema': SCHEMA, 'canvas_metadata_schema': METADATA_SCHEMA, 'rules': [
                    '直接提交可选 canvas_metadata，包含完整 name 和 description；省略时保留现值。',
                    'nodes/edges 是完整候选图，遗漏已有节点或边表示删除。保留无关 ID 和字段。',
                    '只能修改读回的可编辑字段；禁止写 status/latest_output 等运行事实。',
                    '新节点和边使用新的 UUID；边引用节点 UUID，node_key/edge_key 各自唯一。',
                    '不允许环、悬空引用或删除/修改活跃执行图；编辑不会执行工作流。',
                    'directorScene 必须遵守导演台契约；不得把模型结果或媒体 URL 当生成事实。',
                ]}}


def prepare_graph(canvas, payload, *, agent=False):
    from .serializers import WorkflowCanvasGraphSerializer, WorkflowCanvasListSerializer
    from .director_contract import validate_scene
    if payload.get('schema_version') != 1 or type(payload.get('schema_version')) is not int:
        raise ValidationError('不支持的画布状态版本')
    doc = payload.get('document')
    if not isinstance(doc, dict) or set(doc) != {'nodes', 'edges'}:
        raise ValidationError('document 必须包含 nodes 和 edges')
    metadata_serializer = None
    if 'canvas_metadata' in payload:
        metadata = payload['canvas_metadata']
        validate_value(metadata, METADATA_SCHEMA, 'canvas_metadata')
        metadata_serializer = WorkflowCanvasListSerializer(canvas, data=metadata, partial=True)
        metadata_serializer.is_valid(raise_exception=True)
    if agent:
        if not canvas.state_revision_enforced:
            raise ValidationError('画布版本保护尚未准备，请重读后重试')
    if WorkflowNodeRun.objects.filter(
        canvas=canvas, status__in=['pending', 'queued', 'running', 'waiting_callback']
    ).exists():
        raise ValidationError('画布存在活动任务，请停止或完成后再编辑')
    try:
        size = len(json.dumps([doc, payload.get('canvas_metadata')], ensure_ascii=False, allow_nan=False).encode())
    except (ValueError, TypeError) as exc:
        raise ValidationError('画布必须是有效 JSON') from exc
    if size > 2 * 1024 * 1024:
        raise ValidationError('画布状态不能超过 2 MB')
    validate_value(doc, SCHEMA, 'document')
    serializer = WorkflowCanvasGraphSerializer(data=doc, context={'canvas': canvas})
    serializer.is_valid(raise_exception=True)
    for node in serializer.validated_data['nodes']:
        config = node.get('config_data') or {}
        if config.get('type', node.get('node_type')) == 'director':
            validate_scene(config.get('directorScene'))
    return serializer, metadata_serializer


def commit_graph(user, canvas_id, payload, *, source='agent'):
    owned_canvas(user, canvas_id)
    with edit_transaction(canvas_id, actor=user, base_revision=payload.get('base_revision'),
                          request_id=payload.get('request_id'), payload=payload, source=source) as (canvas, receipt):
        if not canvas.state_revision_enforced:
            raise ValidationError('请先开启画布版本保护')
        if isinstance(receipt, WorkflowStateChange):
            return receipt.result
        expansion_state = None
        if 'expansion' in payload:
            from .expansion_service import validate_expansion_commit
            expansion_state = validate_expansion_commit(user, canvas, payload)
        save_graph_document(canvas, payload, source=source)
        receipt['result'] = {'status': 'committed', 'canvas_id': str(canvas.id), 'schema_version': 1,
                             'document': document_for(canvas)}
        if 'canvas_metadata' in payload:
            receipt['result']['canvas_metadata'] = {'name': canvas.name, 'description': canvas.description}
        if expansion_state is not None:
            receipt['result']['expansion_state'] = expansion_state
    return receipt['result']


def validate_graph(user, canvas_id, payload, *, source="agent"):
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
        check_revision(canvas, payload.get('base_revision'))
        prepare_graph(canvas, payload, agent=source == "agent")
        if "expansion" in payload:
            from .expansion_service import validate_expansion_commit
            validate_expansion_commit(user, canvas, payload)
        return {'valid': True, 'revision': canvas.edit_revision}


def save_graph_document(canvas, payload, *, source='ui', legacy=False):
    """One validator/persistence path; legacy HTTP only translates its wire format."""
    if legacy:
        from .serializers import WorkflowCanvasGraphSerializer
        from uuid import uuid4
        adapter = WorkflowCanvasGraphSerializer(data=payload, context={'canvas': canvas})
        adapter.is_valid(raise_exception=True)
        document = json_snapshot({
            kind: [{key: value for key, value in row.items() if key in fields}
                   for row in adapter.validated_data[kind]]
            for kind, fields in [('nodes', NODE_PROPERTIES), ('edges', EDGE_PROPERTIES)]
        })
        for rows in document.values():
            for row in rows:
                row.setdefault('id', str(uuid4()))
        payload = {'schema_version': 1, 'document': document}
    serializer, metadata_serializer = prepare_graph(canvas, payload, agent=source == 'agent')
    before = document_for(canvas)
    serializer.save()
    if metadata_serializer is not None:
        metadata_serializer.save()
    invalidate_graph_dependents(canvas, before, document_for(canvas))
    return serializer


def invalidate_graph_dependents(canvas, before, after):
    """All human/Agent graph adapters invalidate the same real dependencies."""
    from .services import mark_downstream_nodes_stale
    old_nodes = {row['id']: row for row in before['nodes']}
    new_nodes = {row['id']: row for row in after['nodes']}
    changed = {identity for identity in old_nodes.keys() | new_nodes.keys()
               if old_nodes.get(identity) != new_nodes.get(identity)}
    if changed:
        mark_downstream_nodes_stale(canvas, changed)
    old_edges = {row['id']: row for row in before['edges']}
    new_edges = {row['id']: row for row in after['edges']}
    targets = set()
    for identity in old_edges.keys() | new_edges.keys():
        if old_edges.get(identity) != new_edges.get(identity):
            # Include the former target: after unlink/delete it cannot be found
            # by traversing only the new graph.
            for edge in (old_edges.get(identity), new_edges.get(identity)):
                if edge:
                    targets.add(edge['target_node'])
    if targets:
        mark_downstream_nodes_stale(canvas, targets, include_sources=True)
