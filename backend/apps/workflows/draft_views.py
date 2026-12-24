import json

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .composition_service import validate_document
from .director_contract import validate_scene, validate_value
from .graph_state import SCHEMA
from .models import WorkflowEditorDraft
from .state_service import StateConflict, owned_canvas
from .state_views import StateAPIView


def draft_snapshot(draft, include_document=True):
    data = {'schema_version': 1, 'id': str(draft.pk), 'surface': draft.surface,
            'target_id': str(draft.target_id) if draft.target_id else None,
            'base_revision': draft.base_revision, 'created_at': draft.created_at.isoformat()}
    if include_document:
        data['document'] = draft.document
    return data


class EditorDraftListView(StateAPIView):
    def get(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        drafts = WorkflowEditorDraft.objects.filter(canvas=canvas).order_by('-created_at', '-pk')[:100]
        return Response({'drafts': [draft_snapshot(draft, False) for draft in drafts]})


class EditorDraftView(StateAPIView):
    def get(self, request, canvas_id, draft_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(draft_snapshot(get_object_or_404(WorkflowEditorDraft, canvas=canvas, pk=draft_id)))

    @transaction.atomic
    def put(self, request, canvas_id, draft_id):
        canvas = owned_canvas(request.user, canvas_id)
        canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
        data = request.data
        revision = data.get('base_revision')
        if (type(data.get('schema_version')) is not int or data['schema_version'] != 1
                or type(revision) is not int or not 0 <= revision < 2**63):
            raise ValidationError('草稿版本无效。')
        document = data.get('document')
        try:
            size = len(json.dumps(document, ensure_ascii=False, allow_nan=False).encode())
        except (ValueError, TypeError) as exc:
            raise ValidationError('草稿必须是有效 JSON。') from exc
        if size > 2 * 1024 * 1024:
            raise ValidationError('草稿不能超过 2 MB。')
        surface = data.get('surface')
        target_id = data.get('target_id')
        if surface == 'director':
            from uuid import UUID
            try:
                target_id = UUID(str(target_id))
            except ValueError as exc:
                raise ValidationError('导演台目标无效。') from exc
            get_object_or_404(canvas.nodes, pk=target_id, node_type='director')
            validate_scene(document)
        elif target_id is not None:
            raise ValidationError('当前草稿类型不接受目标 ID。')
        elif surface == 'canvas':
            if isinstance(document, dict) and isinstance(document.get('nodes'), list):
                from uuid import UUID

                previous = WorkflowEditorDraft.objects.filter(
                    pk=draft_id, canvas=canvas, surface='canvas',
                ).first()
                ids = []
                for node in document['nodes']:
                    if isinstance(node, dict):
                        try:
                            ids.append(UUID(str(node.get('id'))))
                        except ValueError:
                            pass  # The schema reports invalid IDs below.
                stored = (
                    {node['id'].lower(): node for node in previous.document['nodes']} if previous else
                    {str(node.pk): {'input_mapping': node.input_mapping, 'output_schema': node.output_schema}
                     for node in canvas.nodes.filter(pk__in=ids)}
                )
                for node in document['nodes']:
                    if isinstance(node, dict):
                        original = stored.get(str(node.get('id')).lower(), {})
                        for field in ('input_mapping', 'output_schema'):
                            node.setdefault(field, original.get(field, {}))
            validate_value(document, SCHEMA, 'document')
        elif surface == 'composition':
            validate_document(document)
        else:
            raise ValidationError('草稿类型无效。')
        values = {'canvas': canvas, 'surface': surface, 'target_id': target_id,
                  'base_revision': revision, 'document': document}
        draft, created = WorkflowEditorDraft.objects.get_or_create(pk=draft_id, defaults=values)
        if draft.canvas_id != canvas.pk:
            raise StateConflict('草稿 ID 不可用，请使用新的 ID。')
        if any(getattr(draft, key) != value for key, value in values.items()):
            raise StateConflict('草稿 ID 已用于另一份快照。')
        return Response(draft_snapshot(draft), status=201 if created else 200)
