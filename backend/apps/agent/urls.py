from django.urls import path

from .views import (
    AgentSessionInitView,
    AgentSessionMessageView,
    AgentSessionStreamView,
    AgentSessionUiResultView,
    AgentSessionAbortView,
    AgentSessionClearView,
    AgentSessionFormView,
    AgentModelListView,
)


from .workspace_views import WorkspaceSessionsView, WorkspaceSessionView, WorkspaceFilesView, WorkspaceFileView, WorkspaceFileDraftView
from .workspace_views import WorkspaceFileEventsView, WorkspaceGenerationApprovalView


urlpatterns = [
    path('workspaces/', WorkspaceSessionsView.as_view()),
    path('workspaces/<uuid:session_id>/', WorkspaceSessionView.as_view()),
    path('workspaces/<uuid:session_id>/media-approvals/', WorkspaceGenerationApprovalView.as_view()),
    path('workspaces/<uuid:session_id>/media-approvals/<uuid:job_id>/', WorkspaceGenerationApprovalView.as_view()),
    path('workspaces/<uuid:session_id>/files/', WorkspaceFilesView.as_view()),
    path('workspaces/<uuid:session_id>/file-events/', WorkspaceFileEventsView.as_view()),
    path('workspaces/<uuid:session_id>/file/', WorkspaceFileView.as_view()),
    path('workspaces/<uuid:session_id>/file-drafts/', WorkspaceFileDraftView.as_view()),
    path('workspaces/<uuid:session_id>/file-drafts/<uuid:draft_id>/', WorkspaceFileDraftView.as_view()),
    path('session/init/', AgentSessionInitView.as_view(), name='agent-session-init'),
    path('session/<str:scope_key>/message/', AgentSessionMessageView.as_view(), name='agent-session-message'),
    path('session/<str:scope_key>/stream/', AgentSessionStreamView.as_view(), name='agent-session-stream'),
    path('session/<str:scope_key>/ui-result/', AgentSessionUiResultView.as_view(), name='agent-session-ui-result'),
    path('session/<str:scope_key>/abort/', AgentSessionAbortView.as_view(), name='agent-session-abort'),
    path('session/<str:scope_key>/clear/', AgentSessionClearView.as_view(), name='agent-session-clear'),
    path('session/<str:scope_key>/form/<str:form_id>/reply/', AgentSessionFormView.as_view(), name='agent-session-form-reply'),
    path('models/', AgentModelListView.as_view(), name='agent-model-list'),
]
