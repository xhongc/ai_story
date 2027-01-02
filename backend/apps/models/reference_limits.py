"""Declared executor limits; None means unknown, never an invented limit."""

def reference_image_limit(provider):
    configured = (provider.extra_config or {}).get('max_reference_images')
    if type(configured) is int and configured >= 0:
        return configured
    executor = provider.executor_class or ''
    if executor.endswith('.MetasoImageClient'):
        return 3
    if executor.endswith('.MetasoH3Client'):
        name = provider.model_name.lower()
        return 50 if name == 'happywan' else 30 if name == 'seedance-2.5' else 9
    return None
