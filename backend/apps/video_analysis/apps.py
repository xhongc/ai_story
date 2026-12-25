from django.apps import AppConfig


class VideoAnalysisConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.video_analysis'

    def ready(self):
        from . import signals  # noqa: F401
