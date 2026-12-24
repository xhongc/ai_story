"""Canvas-scoped transactions shared by UI and Agent adapters."""
import hashlib
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import APIException, ValidationError

from .director_contract import validate_scene
from .models import WorkflowCanvas, WorkflowStateChange

_active = ContextVar('workflow_state_transaction', default=None)


class StateConflict(APIException):
    status_code = 409
    default_detail = '状态已更新，请保留本地草稿并重新读取。'
    default_code = 'revision_conflict'


def read_state_history(user, canvas_id, kind):
    canvas = owned_canvas(user, canvas_id)
    rows = (canvas.state_changes.exclude(kind='director') if kind == 'graph'
            else canvas.project.storyboard_changes.all())
    return [{'id': str(row.id), 'revision': row.revision, 'base_revision': row.base_revision,
             'source': row.source, 'created_at': row.created_at.isoformat().replace('+00:00', 'Z')}
            for row in rows[:50]]


def owned_canvas(user, canvas_id):
    return get_object_or_404(WorkflowCanvas, pk=canvas_id, project__user=user, created_by=user)


def fingerprint(payload):
    try:
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    except (ValueError, TypeError) as exc:
        raise ValidationError('请求必须是有效 JSON') from exc


def check_revision(canvas, revision):
    if type(revision) is not int or revision != canvas.edit_revision:
        raise StateConflict({'code': 'revision_conflict', 'current_revision': canvas.edit_revision,
                             'detail': '请保留本地草稿，重新读取后提交。'})


def graph_snapshot(canvas):
    return {'name': canvas.name, 'description': canvas.description,
            'viewport': canvas.viewport, 'graph_metadata': canvas.graph_metadata,
            'nodes': list(canvas.nodes.select_for_update().values('id', 'node_key', 'node_type', 'title', 'position_x',
                'position_y', 'width', 'height', 'config_data', 'input_mapping', 'output_schema', 'is_enabled')),
            'edges': list(canvas.edges.select_for_update().values('id', 'edge_key', 'source_node_id', 'target_node_id',
                'source_handle', 'target_handle', 'metadata', 'is_enabled'))}


def json_snapshot(value):
    from django.core.serializers.json import DjangoJSONEncoder
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


@contextmanager
def edit_transaction(canvas_id, *, actor=None, base_revision=None, request_id=None,
                     payload=None, kind='graph', source='ui', target_id=''):
    """Every editor and system structure writer takes the same parent row lock."""
    if _active.get() == str(canvas_id):
        raise RuntimeError('Nested state commits are not supported')
    with transaction.atomic():
        queryset = WorkflowCanvas.objects.select_for_update()
        if actor is not None:
            queryset = queryset.filter(project__user=actor, created_by=actor)
        canvas = get_object_or_404(queryset, pk=canvas_id)
        strict = canvas.state_revision_enforced
        digest = fingerprint(payload or {})
        previous = None
        if request_id:
            if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100:
                raise ValidationError('request_id 长度必须为 1 到 100')
            previous = WorkflowStateChange.objects.filter(canvas=canvas, actor=actor, request_id=request_id).first()
            if previous and previous.fingerprint != digest:
                raise StateConflict('request_id 已用于不同的请求')
        if previous:
            yield canvas, previous
            return
        if strict and source != 'system':
            if not request_id:
                raise ValidationError('需要 request_id')
            check_revision(canvas, base_revision)
        original = canvas.edit_revision
        token = _active.set(str(canvas_id))
        receipt = {'before': json_snapshot(graph_snapshot(canvas)) if kind != 'director' else {},
                   'after': {}, 'result': {}}
        try:
            yield canvas, receipt
            if source != 'system' and kind in ('graph', 'structure', 'metadata', 'director'):
                from .graph_state import document_for, prepare_graph, invalidate_graph_dependents
                document = document_for(canvas)
                before = receipt['before']
                old_document = {'nodes': before.get('nodes', []), 'edges': [
                    {('source_node' if k == 'source_node_id' else 'target_node' if k == 'target_node_id' else k): v
                     for k, v in edge.items()} for edge in before.get('edges', [])]}
                if document != old_document:
                    prepare_graph(canvas, {'schema_version': 1, 'document': document})
                    if kind != 'director':
                        invalidate_graph_dependents(canvas, old_document, document)
            if strict:
                if kind != 'director':
                    canvas.refresh_from_db()
                    receipt['after'] = json_snapshot(graph_snapshot(canvas))
                canvas.edit_revision = original + 1
                canvas.save(update_fields=['edit_revision', 'updated_at'])
                result = json_snapshot({**receipt['result'], 'revision': canvas.edit_revision})
                if 'edit_revision' in result:
                    result['edit_revision'] = canvas.edit_revision
                change = WorkflowStateChange.objects.create(canvas=canvas, actor=actor, source=source,
                    request_id=request_id or uuid.uuid4().hex, fingerprint=digest, base_revision=original,
                    revision=canvas.edit_revision, kind=kind, target_id=target_id,
                    before=receipt['before'], after=receipt['after'], result=result)
                receipt.update(result={**result, 'change_id': str(change.id)})
                change.result = receipt['result']
                change.save(update_fields=['result'])
                from .models import WorkflowCanvasEvent
                WorkflowCanvasEvent.objects.create(
                    canvas=canvas, kind=kind, revision=canvas.edit_revision, change_id=change.id,
                )
        finally:
            _active.reset(token)


def director_node(canvas, node_id):
    node = get_object_or_404(canvas.nodes.select_for_update(), pk=node_id)
    if (node.config_data or {}).get('type', node.node_type) != 'director':
        raise ValidationError('目标不是导演台节点')
    return node


def read_scene(canvas, node_id):
    # Lock also makes the scene and revision a consistent snapshot.
    with transaction.atomic():
        canvas = WorkflowCanvas.objects.select_for_update().get(pk=canvas.pk)
        node = director_node(canvas, node_id)
        return {'canvas_id': str(canvas.id), 'node_id': str(node.id), 'revision': canvas.edit_revision,
                'scene': (node.config_data or {}).get('directorScene'),
                'enabled': canvas.state_revision_enforced}


def read_capture_snapshot(user, canvas_id, node_id, payload):
    if set(payload) != {'base_revision', 'camera_id'}:
        raise ValidationError('拍摄需要画布版本和机位 ID。')
    with transaction.atomic():
        canvas = get_object_or_404(
            WorkflowCanvas.objects.select_for_update(), pk=canvas_id, project__user=user, created_by=user,
        )
        check_revision(canvas, payload['base_revision'])
        node = director_node(canvas, node_id)
        scene = validate_scene(node.config_data.get('directorScene'))
        camera = next((item for item in scene['cameras'] if item['id'] == payload['camera_id']), None)
        if camera is None:
            raise ValidationError('机位不在当前场景中。')
        return {'canvas_id': str(canvas.pk), 'node_id': str(node.pk), 'revision': canvas.edit_revision,
                'scene': scene, 'scene_fingerprint': fingerprint(scene), 'camera': camera}


def commit_scene(user, canvas_id, node_id, payload, *, source='ui'):
    owned_canvas(user, canvas_id)
    with edit_transaction(canvas_id, actor=user, base_revision=payload.get('base_revision'),
            request_id=payload.get('request_id'), payload={'node_id': str(node_id), **payload},
            kind='director', source=source, target_id=str(node_id)) as (canvas, receipt):
        if not canvas.state_revision_enforced:
            raise ValidationError('请先启用画布版本保护')
        if isinstance(receipt, WorkflowStateChange):
            return receipt.result
        node = director_node(canvas, node_id)
        scene = validate_scene(payload.get('scene'))
        receipt['before'] = {'scene': (node.config_data or {}).get('directorScene')}
        receipt['after'] = {'scene': scene}
        node.config_data = {**(node.config_data or {}), 'directorScene': scene}
        node.save(update_fields=['config_data', 'updated_at'])
        from .services import mark_downstream_nodes_stale
        mark_downstream_nodes_stale(canvas, [str(node.id)], include_sources=False)
        receipt['result'] = {'node_id': str(node.id), 'status': 'committed'}
    return receipt['result']


def system_graph_edit(function):
    @wraps(function)
    def wrapped(node_run, *args, **kwargs):
        from .node_schema_runtime import resolve_node_schema
        schema = resolve_node_schema(node_run)
        materialization = (schema.schema_config or {}).get('materialization', {}) if schema else {}
        if not node_run.canvas_id or materialization.get('mode') != 'per_item_subgraph' or not materialization.get('graph', {}).get('nodes'):
            return function(node_run, *args, **kwargs)
        with edit_transaction(node_run.canvas_id, source='system', kind='materialization') as (canvas, _):
            node_run.canvas = canvas
            if node_run.node_id:
                node_run.node.refresh_from_db()
                node_run.node.canvas = canvas
            return function(node_run, *args, **kwargs)
    return wrapped
