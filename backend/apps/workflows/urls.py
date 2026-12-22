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

from .composition_views import CompositionView, CompositionHistoryView, CompositionAgentView

from .native_state_views import (NativeCapabilitiesView, GraphStateView, GraphValidateView, GraphPrepareView,
                                 StoryboardStateView, StoryboardValidateView, NativeHistoryView)

urlpatterns = [
    path('canvases/<uuid:canvas_id>/state/prepare/', GraphPrepareView.as_view()),
    path('canvases/<uuid:canvas_id>/state/capabilities/', NativeCapabilitiesView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/', GraphStateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/validate/', GraphValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/graph/history/', NativeHistoryView.as_view(), {'kind': 'graph'}),
    path('canvases/<uuid:canvas_id>/state/storyboards/', StoryboardStateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/validate/', StoryboardValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/state/storyboards/history/', NativeHistoryView.as_view(), {'kind': 'storyboard'}),
    path('canvases/<uuid:canvas_id>/composition/agent/', CompositionAgentView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/', CompositionView.as_view()),
    path('canvases/<uuid:canvas_id>/composition/history/', CompositionHistoryView.as_view()),
    path('canvases/<uuid:canvas_id>/state/enable/', StateEnableView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/', DirectorStateView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/validate/', DirectorValidateView.as_view()),
    path('canvases/<uuid:canvas_id>/directors/<uuid:node_id>/history/', DirectorHistoryView.as_view()),
    path('', include(router.urls)),
]
