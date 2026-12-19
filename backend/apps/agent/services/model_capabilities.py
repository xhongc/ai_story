"""Resolve the exact selected provider before describing or submitting media."""
from apps.models.models import ModelProvider
from core.ai_client.video_capabilities import video_capabilities


def selected_media_provider(session, kind):
    selected = (session.payload.get('models') or {}).get(kind)
    providers = ModelProvider.objects.filter(provider_type=kind, is_active=True).order_by('-priority', '-created_at')
    return providers.filter(pk=selected).first() if selected else providers.first()


def selected_video_capabilities(session):
    provider = selected_media_provider(session, 'image2video')
    if not provider:
        return None
    limits = video_capabilities(provider.executor_class or provider.get_default_executor(), provider.model_name)
    return {
        'provider_id': str(provider.id), 'provider_name': provider.name, 'model_name': provider.model_name,
        'limits_known': limits is not None, **(limits or {}),
        'reference_images': {'min': 1, 'max': 1},
        'generate_audio': False,
    }
