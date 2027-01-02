"""Resolve the exact selected provider before describing or submitting media."""
from apps.models.models import ModelProvider
from core.ai_client.video_capabilities import video_audio_default, video_capabilities


def workspace_configuration(session, key):
    run = session.payload.get('run') or {}
    if session.payload.get('running') and run.get('id') == session.payload.get('run_id'):
        request = run.get('request') or {}
        if key == 'models' and 'model_choices' in (request.get('ui_context') or {}):
            return request['ui_context']['model_choices']
        if key in request:
            return request[key]
    return session.payload.get(key, {})


def selected_media_provider(session, kind, *, for_run=True):
    choices = workspace_configuration(session, 'models') if for_run else session.payload.get('models', {})
    selected = (choices or {}).get(kind)
    providers = ModelProvider.objects.filter(provider_type=kind, is_active=True).order_by('-priority', '-created_at')
    return providers.filter(pk=selected).first() if selected else providers.first()


def selected_video_capabilities(session, *, for_run=True):
    provider = selected_media_provider(session, 'image2video', for_run=for_run)
    if not provider:
        return None
    executor = provider.executor_class or provider.get_default_executor()
    limits = video_capabilities(executor, provider.model_name)
    return {
        'provider_id': str(provider.id), 'provider_name': provider.name, 'model_name': provider.model_name,
        'limits_known': limits is not None, **(limits or {}),
        'reference_images': {'min': 1, 'max': 1},
        'generate_audio': video_audio_default(executor, provider.model_name),
    }
