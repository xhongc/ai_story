from django.urls import path
from . import views

urlpatterns = [
    path('', views.collection, name='video-analysis-list'),
    path('providers/', views.providers, name='video-analysis-providers'),
    path('remake-providers/', views.remake_providers, name='video-analysis-remake-providers'),
    path('editors/', views.editor_targets, name='video-analysis-editors'),
    path('character-assets/', views.character_assets, name='video-analysis-character-assets'),
    path('<uuid:job_id>/', views.detail, name='video-analysis-detail'),
    path('<uuid:job_id>/candidate/', views.candidate, name='video-analysis-candidate'),
    path('<uuid:job_id>/segmentation/', views.segmentation, name='video-analysis-segmentation'),
    path('<uuid:job_id>/characters/', views.character_state, name='video-analysis-characters'),
    path('<uuid:job_id>/runs/', views.creative_runs, name='video-analysis-runs'),
    path('<uuid:job_id>/runs/<uuid:run_id>/control/', views.creative_control, name='video-analysis-control'),
    path('<uuid:job_id>/runs/<uuid:run_id>/timeline/', views.timeline, name='video-analysis-timeline'),
    path('<uuid:job_id>/runs/<uuid:run_id>/media/<str:filename>/', views.creative_media, name='video-analysis-creative-media'),
    path('<uuid:job_id>/retry/', views.retry, name='video-analysis-retry'),
    path('<uuid:job_id>/import/', views.import_shots, name='video-analysis-import'),
    path('<uuid:job_id>/frames/<uuid:shot_id>/<int:index>/', views.frame, name='video-analysis-frame'),
    path('<uuid:job_id>/preview/<uuid:shot_id>/', views.preview, name='video-analysis-preview'),
]
