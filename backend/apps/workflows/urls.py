"""工作流路由。"""
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    WorkflowBindingViewSet,
    WorkflowCallbackEventViewSet,
    WorkflowCanvasViewSet,
    WorkflowDefinitionViewSet,
    WorkflowEdgeViewSet,
    WorkflowNodeViewSet,
    WorkflowNodeSchemaViewSet,
    WorkflowNodeRunEventViewSet,
    WorkflowNodeRunViewSet,
    WorkflowRunViewSet,
)


router = DefaultRouter()
router.register(r'definitions', WorkflowDefinitionViewSet, basename='workflow-definition')
router.register(r'node-schemas', WorkflowNodeSchemaViewSet, basename='workflow-node-schema')
router.register(r'canvases', WorkflowCanvasViewSet, basename='workflow-canvas')
router.register(r'nodes', WorkflowNodeViewSet, basename='workflow-node')
router.register(r'edges', WorkflowEdgeViewSet, basename='workflow-edge')
router.register(r'runs', WorkflowRunViewSet, basename='workflow-run')
router.register(r'node-runs', WorkflowNodeRunViewSet, basename='workflow-node-run')
router.register(r'node-run-events', WorkflowNodeRunEventViewSet, basename='workflow-node-run-event')
router.register(r'bindings', WorkflowBindingViewSet, basename='workflow-binding')
router.register(r'callbacks', WorkflowCallbackEventViewSet, basename='workflow-callback')

from .state_views import DirectorStateView, DirectorValidateView, DirectorHistoryView, StateEnableView
from .state_views import DirectorCaptureSnapshotView, DirectorCaptureView, DirectorCaptureDetailView
from .draft_views import EditorDraftListView, EditorDraftView

from .composition_views import CompositionView, CompositionHistoryView, CompositionAgentView, CompositionVersionsView
from .composition_views import (CompositionRenderView, CompositionRenderDetailView,
                                CompositionRenderCheckView, ProductionCatalogView)
from .composition_views import (CompositionAssetsView, CompositionManifestView, StoryboardImpactView,
                                CompositionMediaFactsView, CompositionMediaFrameView, CompositionTranscriptView)

from .native_state_views import (NativeCapabilitiesView, GraphStateView, GraphValidateView, GraphPrepareView,
                                 NodeExpansionPreviewView, StoryboardStateView, StoryboardValidateView, NativeHistoryView,
                                 GraphProposalListView, GraphProposalView, CanvasEventsView, StoryboardEventsView)

from .native_state_views import CanvasDeleteProposalListView, CanvasDeleteProposalView

from apps.projects.production_views import (
    ProductionView, ProductionBriefView, ProductionBriefValidateView,
    ProductionReviewView, ProductionAssessmentView, ProductionAcceptanceView,
)

urlpatterns = [
    path('canvases/<uuid:canvas_id>/production/', ProductionView.as_view()),
    path('canvases/<uuid:canvas_id>/production/brief/', ProductionBriefView.as_view()),
    path('canvases/<uuid:canvas_id>/production/brief/validate/', ProductionBriefValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/production/reviews/', ProductionReviewView.as_view()),
    path('canvases/<uuid:canvas_id>/production/assessments/', ProductionAssessmentView.as_view()),
    path('canvases/<uuid:canvas_id>/production/acceptances/', ProductionAcceptanceView.as_view()),
    path('canvases/<uuid:canvas_id>/delete-proposals/', CanvasDeleteProposalListView.as_view()),
    path('canvas-delete-proposals/<uuid:proposal_id>/', CanvasDeleteProposalView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/renders/', CompositionRenderView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/renders/<uuid:render_id>/', CompositionRenderDetailView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/renders/<uuid:render_id>/check/', CompositionRenderCheckView.as_view()),
    path('canvases/<uuid:canvas_id>/state/events/', CanvasEventsView.as_view()),
    path('canvases/<uuid:canvas_id>/drafts/', EditorDraftListView.as_view()),
    path('canvases/<uuid:canvas_id>/drafts/<uuid:draft_id>/', EditorDraftView.as_view()),
    path('canvases/<uuid:canvas_id>/nodes/<uuid:node_id>/expansion/preview/', NodeExpansionPreviewView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/assets/', CompositionAssetsView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/media-facts/', CompositionMediaFactsView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/media-frame/', CompositionMediaFrameView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/transcript/', CompositionTranscriptView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/manifest/', CompositionManifestView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/impact/', StoryboardImpactView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/production/', ProductionCatalogView.as_view()),
    path('canvases/<uuid:canvas_id>/state/prepare/', GraphPrepareView.as_view()),
    path('canvases/<uuid:canvas_id>/state/capabilities/', NativeCapabilitiesView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/', GraphStateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/proposals/', GraphProposalListView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/proposals/<uuid:proposal_id>/', GraphProposalView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/validate/', GraphValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/history/', NativeHistoryView.as_view(), {'kind': 'graph'}),
    path('canvases/<uuid:canvas_id>/state/storyboards/', StoryboardStateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/events/', StoryboardEventsView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/proposals/', GraphProposalListView.as_view(), {'surface': 'storyboard'}),
    path('canvases/<uuid:canvas_id>/state/storyboards/proposals/<uuid:proposal_id>/', GraphProposalView.as_view(), {'surface': 'storyboard'}),
    path('canvases/<uuid:canvas_id>/state/storyboards/validate/', StoryboardValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/history/', NativeHistoryView.as_view(), {'kind': 'storyboard'}),
    path('canvases/<uuid:canvas_id>/composition/agent/', CompositionAgentView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/', CompositionView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/proposals/', GraphProposalListView.as_view(), {'surface': 'composition'}),
    path('canvases/<uuid:canvas_id>/composition/proposals/<uuid:proposal_id>/', GraphProposalView.as_view(), {'surface': 'composition'}),
    path('canvases/<uuid:canvas_id>/composition/history/', CompositionHistoryView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/versions/', CompositionVersionsView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/versions/<int:revision>/', CompositionVersionsView.as_view()),
    path('canvases/<uuid:canvas_id>/state/enable/', StateEnableView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/', DirectorStateView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/proposals/', GraphProposalListView.as_view(), {'surface': 'director'}),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/proposals/<uuid:proposal_id>/', GraphProposalView.as_view(), {'surface': 'director'}),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/validate/', DirectorValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/capture-snapshot/', DirectorCaptureSnapshotView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/captures/', DirectorCaptureView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/captures/<uuid:capture_id>/', DirectorCaptureDetailView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/history/', DirectorHistoryView.as_view()),
    path('', include(router.urls)),
]
