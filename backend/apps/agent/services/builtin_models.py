from django.conf import settings


RUNTIME_MODELS_UNSET = object()

class BuiltinAgentModelRegistry:
    @classmethod
    def _get_bool_setting(cls, key, default=False):
        value = getattr(settings, key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {'1', 'true', 'yes', 'on'}
        if isinstance(value, (int, float)):
            return bool(value)
        return default

    @classmethod
    def show_free_models(cls):
        return cls._get_bool_setting('AGENT_SHOW_FREE_MODELS', False)

    @classmethod
    def list_models(cls, provider_map=RUNTIME_MODELS_UNSET):
        if not cls.show_free_models():
            return []
        if provider_map is RUNTIME_MODELS_UNSET:
            from .gateway import AgentGateway
            provider_map = AgentGateway().fetch_runtime_provider_map_safe()
        models = ((provider_map or {}).get('opencode') or {}).get('models') or {}
        if isinstance(models, list):
            models = {item['id']: item for item in models if isinstance(item, dict) and item.get('id')}
        return [
            {
                'id': f'builtin:opencode/{model_id}',
                'provider_id': 'opencode',
                'model_id': model_id,
                'name': 'OpenCode Free',
                'model_name': model.get('name') or model_id,
                'variant': '',
            }
            for model_id, model in models.items()
            if model_id == 'big-pickle' or model_id.endswith('-free')
        ]

    @classmethod
    def get_model(cls, provider_id):
        normalized = str(provider_id or '').strip()
        if not normalized.startswith('builtin:opencode/'):
            return None
        for item in cls.list_models():
            if item['id'] == normalized:
                return item
        return None

    @classmethod
    def is_valid_selection(cls, provider_id):
        return cls.get_model(provider_id) is not None
