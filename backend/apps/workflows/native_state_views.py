from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from .state_views import StateAPIView
from .state_service import owned_canvas
from .graph_state import read_graph, commit_graph, validate_graph
from apps.projects.storyboard_state import read_storyboards, commit_storyboards, validate_storyboards


class NativeCapabilitiesView(StateAPIView):
    """Compatibility endpoint; current-canvas editing no longer has switches."""
    def get(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response({'graph': True, 'storyboard': True, 'revision': canvas.edit_revision})

    def post(self, request, canvas_id):
        owned_canvas(request.user, canvas_id)
        if request.data.get('capability') not in ('graph', 'storyboard') or request.data.get('enabled') is not True:
            raise ValidationError('AI 默认可编辑当前画布及所属项目分镜，无需设置授权开关')
        return self.get(request, canvas_id)


class GraphStateView(StateAPIView):
    def get(self, request, canvas_id):
        return Response(read_graph(request.user, canvas_id))

    def put(self, request, canvas_id):
        return Response(commit_graph(request.user, canvas_id, request.data, source='ui'))


class GraphValidateView(StateAPIView):
    def post(self, request, canvas_id):
        return Response(validate_graph(request.user, canvas_id, request.data, source="ui"))


class StoryboardStateView(StateAPIView):
    def get(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(read_storyboards(request.user, canvas.project_id))

    def put(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(commit_storyboards(request.user, canvas.project_id, request.data, source='ui'))


class StoryboardValidateView(StateAPIView):
    def post(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(validate_storyboards(request.user, canvas.project_id, request.data))


class NativeHistoryView(StateAPIView):
    def get(self, request, canvas_id, kind):
        canvas = owned_canvas(request.user, canvas_id)
        rows = (canvas.state_changes.exclude(kind='director') if kind == 'graph'
                else canvas.project.storyboard_changes.all())
        return Response([{'id': str(row.id), 'revision': row.revision, 'base_revision': row.base_revision,
                          'source': row.source, 'created_at': row.created_at} for row in rows[:50]])


class GraphPrepareView(StateAPIView):
    def post(self, request, canvas_id):
        from .state_auth import prepare_graph_access
        owned_canvas(request.user, canvas_id)
        canvas = prepare_graph_access(request.user, canvas_id, request.data.get('base_revision'))
        return Response({'revision': canvas.edit_revision, 'state_revision_enforced': True})
