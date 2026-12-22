"""HTTP adapters for server-backed editing documents."""
from rest_framework.response import Response

from .state_views import StateAPIView
from .state_service import owned_canvas
from .models import WorkflowComposition
from .composition_service import read_composition, save_composition


class CompositionView(StateAPIView):
    def get(self, request, canvas_id):
        return Response(read_composition(request.user, canvas_id))

    def post(self, request, canvas_id):
        return Response(save_composition(request.user, canvas_id, request.data, creating=True), status=201)

    def put(self, request, canvas_id):
        return Response(save_composition(request.user, canvas_id, request.data))


class CompositionHistoryView(StateAPIView):
    def get(self, request, canvas_id):
        owned_canvas(request.user, canvas_id)
        composition = WorkflowComposition.objects.filter(canvas_id=canvas_id).first()
        if not composition:
            return Response([])
        return Response([{'revision': change.revision, 'base_revision': change.base_revision,
                          'origin': change.origin, 'created_at': change.created_at,
                          'clip_count': len(change.document.get('clips', []))}
                         for change in composition.changes.all()[:50]])


class CompositionAgentView(StateAPIView):
    """Compatibility endpoint: editing is always available to the owner."""
    def get(self, request, canvas_id):
        owned_canvas(request.user, canvas_id)
        return Response({'enabled': True})

    def post(self, request, canvas_id):
        from rest_framework.exceptions import ValidationError
        owned_canvas(request.user, canvas_id)
        if request.data.get('enabled') is not True:
            raise ValidationError('AI 默认可编辑当前剪辑，无需设置授权开关')
        return Response({'enabled': True})
