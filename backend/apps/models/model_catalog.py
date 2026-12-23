"""Active model inventory for product-facing model selection."""
from .models import ModelProvider


def active_model_providers(provider_type=None):
    providers = ModelProvider.objects.filter(is_active=True)
    if provider_type is not None:
        providers = providers.filter(provider_type=provider_type)
    return providers.order_by('-priority', '-created_at', 'pk')
