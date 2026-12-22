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


def document_for(canvas):
    snapshot = json_snapshot(graph_snapshot(canvas))
    return {'nodes': snapshot['nodes'], 'edges': [
        {('source_node' if k == 'source_node_id' else 'target_node' if k == 'target_node_id' else k): v
         for k, v in edge.items()} for edge in snapshot['edges']]}


def read_graph(user, canvas_id):
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
        return {'canvas_id': str(canvas.pk), 'revision': canvas.edit_revision,
                'schema_version': 1, 'document': document_for(canvas),
                'contract': {'document_schema': SCHEMA, 'rules': [
                    'nodes/edges 是完整候选图，遗漏已有节点或边表示删除。保留无关 ID 和字段。',
                    '只能修改读回的可编辑字段；禁止写 status/latest_output 等运行事实。',
                    '新节点和边使用新的 UUID；边引用节点 UUID，node_key/edge_key 各自唯一。',
                    '不允许环、悬空引用或删除/修改活跃执行图；编辑不会执行工作流。',
                    'directorScene 必须遵守导演台契约；不得把模型结果或媒体 URL 当生成事实。',
                ]}}


def prepare_graph(canvas, payload, *, agent=False):
    from .serializers import WorkflowCanvasGraphSerializer
    from .director_contract import validate_scene
    if payload.get('schema_version') != 1 or type(payload.get('schema_version')) is not int:
        raise ValidationError('不支持的画布状态版本')
    doc = payload.get('document')
    if not isinstance(doc, dict) or set(doc) != {'nodes', 'edges'}:
        raise ValidationError('document 必须包含 nodes 和 edges')
    if agent:
        if not canvas.state_revision_enforced:
            raise ValidationError('画布版本保护尚未准备，请重读后重试')
        if WorkflowNodeRun.objects.filter(canvas=canvas, status__in=['pending', 'queued', 'running', 'waiting_callback']).exists():
            raise ValidationError('画布存在活动任务，请停止或完成后再编辑')
        if len(json.dumps(doc, ensure_ascii=False, allow_nan=False).encode()) > 2 * 1024 * 1024:
            raise ValidationError('画布状态不能超过 2 MB')
        validate_value(doc, SCHEMA, 'document')
    serializer = WorkflowCanvasGraphSerializer(data=doc, context={'canvas': canvas})
    serializer.is_valid(raise_exception=True)
    for node in serializer.validated_data['nodes']:
        config = node.get('config_data') or {}
        if config.get('type', node.get('node_type')) == 'director':
            validate_scene(config.get('directorScene'))
    return serializer


def commit_graph(user, canvas_id, payload, *, source='agent'):
    owned_canvas(user, canvas_id)
    with edit_transaction(canvas_id, actor=user, base_revision=payload.get('base_revision'),
                          request_id=payload.get('request_id'), payload=payload, source=source) as (canvas, receipt):
        if not canvas.state_revision_enforced:
            raise ValidationError('请先开启画布版本保护')
        if isinstance(receipt, WorkflowStateChange):
            return receipt.result
        serializer = prepare_graph(canvas, payload, agent=source == 'agent')
        serializer.save()
        receipt['result'] = {'status': 'committed', 'canvas_id': str(canvas.id), 'schema_version': 1,
                             'document': document_for(canvas)}
    return receipt['result']


def validate_graph(user, canvas_id, payload, *, source="agent"):
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
        check_revision(canvas, payload.get('base_revision'))
        prepare_graph(canvas, payload, agent=source == "agent")
        return {'valid': True, 'revision': canvas.edit_revision}
