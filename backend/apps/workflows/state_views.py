"""Authenticated director state endpoints."""
from django.db import transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError

from .views import ExpiringWorkflowMixin
from .director_contract import CONTRACT, validate_scene
from .state_service import owned_canvas, read_scene, commit_scene, check_revision, read_capture_snapshot


class StateAPIView(ExpiringWorkflowMixin, APIView):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in ('POST', 'PUT', 'PATCH') and not isinstance(request.data, dict):
            raise ValidationError('请求内容必须是 JSON 对象')


class DirectorStateView(StateAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, canvas_id, node_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response({**read_scene(canvas, node_id), 'contract': CONTRACT})

    def put(self, request, canvas_id, node_id):
        return Response(commit_scene(request.user, canvas_id, node_id, request.data))


class DirectorCaptureSnapshotView(StateAPIView):
    def post(self, request, canvas_id, node_id):
        return Response(read_capture_snapshot(request.user, canvas_id, node_id, request.data))


class DirectorCaptureView(StateAPIView):
    def get(self, request, canvas_id, node_id):
        from .director_capture import capture_receipt
        from .models import DirectorCapture

        canvas = owned_canvas(request.user, canvas_id)
        capture = DirectorCapture.objects.filter(canvas=canvas, intent__node_id=str(node_id),
                                                  workspace__user=request.user).order_by('-updated_at').first()
        return Response({'capture': capture_receipt(capture) if capture else None})

    def post(self, request, canvas_id, node_id):
        from .director_capture import submit_capture

        return Response(submit_capture(request.user, canvas_id, node_id, request.data), status=202)


class DirectorCaptureDetailView(StateAPIView):
    def get(self, request, canvas_id, node_id, capture_id):
        from .director_capture import read_capture

        canvas = owned_canvas(request.user, canvas_id)
        return Response(read_capture(request.user, canvas, node_id, capture_id))


class DirectorValidateView(StateAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, canvas_id, node_id):
        canvas = owned_canvas(request.user, canvas_id)
        read_scene(canvas, node_id)
        validate_scene(request.data.get('scene'))
        return Response({'valid': True})


def scene_history(change, node_id):
    if change.kind == 'director' and change.target_id == str(node_id):
        return change.before.get('scene'), change.after.get('scene')
    if change.kind == 'director':
        return None
    def scene(snapshot):
        node = next((n for n in snapshot.get('nodes', []) if str(n['id']) == str(node_id)), {})
        return (node.get('config_data') or {}).get('directorScene')
    before, after = scene(change.before), scene(change.after)
    return (before, after) if before != after else None


class DirectorHistoryView(StateAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, canvas_id, node_id):
        canvas = owned_canvas(request.user, canvas_id)
        read_scene(canvas, node_id)
        items = []
        for change in canvas.state_changes.all()[:100]:
            scenes = scene_history(change, node_id)
            if scenes is not None:
                before, after = scenes
                items.append({'id': str(change.id), 'revision': change.revision, 'source': change.source,
                              'created_at': change.created_at, 'before': {'scene': before}, 'after': {'scene': after},
                              'can_undo': change.revision == canvas.edit_revision and before is not None})
        return Response(items[:50])

    def post(self, request, canvas_id, node_id):
        canvas = owned_canvas(request.user, canvas_id)
        from django.shortcuts import get_object_or_404
        from uuid import UUID
        try:
            change_id = UUID(str(request.data.get('change_id')))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError('需要有效的 change_id') from exc
        change = get_object_or_404(canvas.state_changes, pk=change_id)
        scenes = scene_history(change, node_id)
        if scenes is None or scenes[0] is None:
            raise ValidationError('该历史变更无法恢复为已有场景')
        if request.data.get('base_revision') != change.revision:
            raise ValidationError('撤销需要以该变更版本为基础；后续编辑需先核对')
        return Response(commit_scene(request.user, canvas_id, node_id, {
            'base_revision': request.data.get('base_revision'), 'request_id': request.data.get('request_id'),
            'scene': scenes[0],
        }))


class StateEnableView(StateAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, canvas_id):
        # Explicit, authenticated opt-in. An existing stale client cannot silently enable this.
        with transaction.atomic():
            canvas = owned_canvas(request.user, canvas_id)
            canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
            check_revision(canvas, request.data.get('base_revision'))
            if canvas.state_revision_enforced:
                return Response({'revision': canvas.edit_revision, 'enabled': True})
            for node in canvas.nodes.all():
                if (node.config_data or {}).get('type', node.node_type) == 'director':
                    validate_scene((node.config_data or {}).get('directorScene'))
            canvas.state_revision_enforced = True
            canvas.edit_revision += 1
            canvas.save(update_fields=['state_revision_enforced', 'edit_revision', 'updated_at'])
        return Response({'revision': canvas.edit_revision, 'enabled': True})
