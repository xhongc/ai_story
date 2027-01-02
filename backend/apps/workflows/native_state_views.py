from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework.serializers import IntegerField
from .state_views import StateAPIView
from .state_service import owned_canvas, read_state_history
from .graph_state import read_graph, read_graph_node_index, commit_graph, validate_graph
from .graph_proposals import decide_graph, present, propose_graph
from .models import WorkflowCanvasEvent
from django.shortcuts import get_object_or_404
from apps.projects.models import StoryboardEvent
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
        if request.query_params.get('view') == 'node_index':
            offset = IntegerField(min_value=0, max_value=2000).run_validation(request.query_params.get('offset', '0'))
            revision = request.query_params.get('revision')
            if revision is not None:
                revision = IntegerField(min_value=0).run_validation(revision)
            return Response(read_graph_node_index(request.user, canvas_id, offset=offset, revision=revision))
        return Response(read_graph(request.user, canvas_id))

    def put(self, request, canvas_id):
        return Response(commit_graph(request.user, canvas_id, request.data, source='ui'))


class GraphValidateView(StateAPIView):
    def post(self, request, canvas_id):
        return Response(validate_graph(request.user, canvas_id, request.data, source="ui"))


def event_page(request, queryset, serialize):
    cursor = request.query_params.get('after', '0')
    if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19 or int(cursor) >= 2**63:
        raise ValidationError('事件游标无效。')
    rows = list(queryset.filter(pk__gt=int(cursor)).order_by('pk')[:101])
    events = [{'id': str(row.pk), **serialize(row)} for row in rows[:100]]
    response = Response({'events': events, 'next_cursor': events[-1]['id'] if events else cursor,
                         'has_more': len(rows) > 100})
    response['Cache-Control'] = 'private, no-store'
    return response


class CanvasEventsView(StateAPIView):
    def get(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return event_page(request, WorkflowCanvasEvent.objects.filter(canvas=canvas), lambda row: {
            'kind': row.kind, 'revision': row.revision, 'change_id': row.change_id, 'created_at': row.created_at,
        })


class StoryboardEventsView(StateAPIView):
    def get(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        events = StoryboardEvent.objects.filter(project_id=canvas.project_id).select_related('change')
        return event_page(request, events, lambda row: {
            'kind': 'storyboard', 'revision': row.change.revision,
            'change_id': row.change_id, 'created_at': row.change.created_at,
        })


class GraphProposalListView(StateAPIView):
    def get(self, request, canvas_id, surface='graph', node_id=None):
        canvas = owned_canvas(request.user, canvas_id)
        rows = canvas.workflowgraphproposal_set.filter(surface=surface, target_id=node_id).order_by('-created_at', '-pk')[:50]
        return Response({'proposals': [
            {'id': str(row.pk), 'base_revision': row.base_revision,
             'status': row.status, 'created_at': row.created_at}
            for row in rows
        ]})


class GraphProposalView(StateAPIView):
    def get(self, request, canvas_id, proposal_id, surface='graph', node_id=None):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(present(get_object_or_404(canvas.workflowgraphproposal_set, pk=proposal_id,
                                                 surface=surface, target_id=node_id)))

    def put(self, request, canvas_id, proposal_id, surface='graph', node_id=None):
        return Response(propose_graph(request.user, canvas_id, proposal_id, request.data,
                                      surface=surface, node_id=node_id))

    def post(self, request, canvas_id, proposal_id, surface='graph', node_id=None):
        return Response(decide_graph(request.user, canvas_id, proposal_id, request.data,
                                     surface=surface, node_id=node_id))


class StoryboardStateView(StateAPIView):
    def get(self, request, canvas_id):
        if request.query_params.get('source_node_id'):
            from .storyboard_sources import preview_storyboard_source
            return Response(preview_storyboard_source(
                request.user, canvas_id, request.query_params['source_node_id'],
                request.query_params.get('source_run_id'),
            ))
        canvas = owned_canvas(request.user, canvas_id)
        return Response(read_storyboards(request.user, canvas.project_id))

    def put(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(commit_storyboards(request.user, canvas.project_id, request.data, source='ui'))


class StoryboardValidateView(StateAPIView):
    def post(self, request, canvas_id):
        canvas = owned_canvas(request.user, canvas_id)
        return Response(validate_storyboards(request.user, canvas.project_id, request.data))


class CanvasDeleteProposalListView(StateAPIView):
    def get(self, request, canvas_id):
        from .canvas_lifecycle import present_delete_proposal
        from .models import CanvasDeleteProposal

        proposals = CanvasDeleteProposal.objects.filter(actor=request.user, canvas_id=canvas_id)
        return Response({'proposals': [present_delete_proposal(row)
                                       for row in proposals.order_by('-created_at')[:50]]})


class CanvasDeleteProposalView(StateAPIView):
    def post(self, request, proposal_id):
        from .canvas_lifecycle import decide_canvas_delete

        return Response(decide_canvas_delete(request.user, proposal_id, request.data.get('action')))


class NativeHistoryView(StateAPIView):
    def get(self, request, canvas_id, kind):
        return Response(read_state_history(request.user, canvas_id, kind))


class GraphPrepareView(StateAPIView):
    def post(self, request, canvas_id):
        from .state_auth import prepare_graph_access
        owned_canvas(request.user, canvas_id)
        canvas = prepare_graph_access(request.user, canvas_id, request.data.get('base_revision'))
        return Response({'revision': canvas.edit_revision, 'state_revision_enforced': True})


class NodeExpansionPreviewView(StateAPIView):
    def post(self, request, canvas_id, node_id):
        from .expansion_service import preview_expansion
        return Response(preview_expansion(request.user, canvas_id, node_id, request.data))
