"""Fixed capability vocabulary. Name hints are declarations, never a successful probe."""
import re

CAPABILITIES = {
    'text_generation': '文本生成',
    'image_understanding': '图片理解',
    'multi_image_understanding': '多图理解',
    'video_understanding': '视频理解',
    'image_generation': '图片生成',
    'reference_image_generation': '参考图生成',
    'image_editing': '图片编辑',
    'video_generation': '视频生成',
    'speech_recognition': '语音识别',
    'speech_generation': '语音合成',
}

NODE_CAPABILITIES = {
    'rewrite': ['text_generation'], 'storyboard': ['text_generation'],
    'camera_movement': ['text_generation'], 'asset_extraction': ['text_generation'],
    'dynamic_schema': ['text_generation'],
    'image_generation': ['image_generation'], 'multi_grid_image': ['image_generation'],
    'image_edit': ['image_editing'], 'video_generation': ['video_generation'],
    'video_analysis': ['image_understanding', 'multi_image_understanding'],
    'character_normalization': ['image_understanding', 'multi_image_understanding'],
    'remake_image': ['image_generation', 'reference_image_generation'],
}


def infer_capabilities(model_name, provider_type=''):
    name = (model_name or '').lower().strip()
    result = set()
    base = {'llm': 'text_generation', 'text2image': 'image_generation',
            'image_edit': 'image_editing', 'image2video': 'video_generation'}
    if provider_type in base:
        result.add(base[provider_type])
    # Explicit families only: opaque endpoint IDs and unknown names stay conservative.
    image = any(x in name for x in ('gpt-image', 'dall-e', 'dalle', 'seedream', 'imagen', 'flux', 'stable-diffusion', 'sdxl', 'nano-banana'))
    image = image or ('gemini-' in name and 'image' in name)
    video = any(x in name for x in ('seedance', 'kling', 'veo-', 'wan2.', 'wan-2', 'i2v', 'hailuo'))
    vision = bool(re.search(r'(^|[/_-])(qwen[\d.]*-?vl|internvl[\d.]*|llava|vision)([/_.-]|$)', name)) or any(
        x in name for x in ('gpt-4o', 'gpt-4.1', 'gpt-4-turbo', 'gpt-4-vision', 'qwen2-vl', 'qwen2.5-vl', 'qwen3-vl'))
    vision = vision or bool(re.search(r'(^|[/_-])gpt-5(?:[./_-]|$)', name))
    vision = vision or bool(re.search(r'glm-?4(?:\.\d+)?v', name)) or any(
        x in name for x in ('doubao-vision', 'doubao-seed-1-6-vision'))
    vision = vision or (('gemini-' in name or 'claude-3' in name or 'claude-sonnet-4' in name
                            or 'claude-opus-4' in name or 'claude-haiku-4' in name) and not image)
    if any(x in name for x in ('tts', 'transcribe', 'audio', 'realtime')):
        vision = False
    if vision and provider_type in ('', 'llm'):
        result.update(['text_generation', 'image_understanding', 'multi_image_understanding'])
        if any(x in name for x in ('gemini-', 'qwen2-vl', 'qwen2.5-vl', 'qwen3-vl')):
            result.add('video_understanding')
    if image and provider_type in ('', 'text2image', 'image_edit'):
        result.add('image_generation')
        if any(x in name for x in ('gpt-image', 'seedream', 'flux.1-kontext', 'flux-kontext', 'flux.2', 'nano-banana')) or ('gemini-' in name and 'image' in name):
            result.update(['reference_image_generation', 'image_editing'])
    if video and provider_type in ('', 'image2video'):
        result.add('video_generation')
    if provider_type in ('', 'llm') and any(x in name for x in ('whisper', 'sensevoice', 'paraformer', 'transcribe')):
        result.discard('text_generation')
        result.add('speech_recognition')
    if provider_type in ('', 'llm') and any(x in name for x in ('tts', 'cosyvoice')):
        result.discard('text_generation')
        result.add('speech_generation')
    return sorted(result)


def effective_capabilities(provider):
    # [] is an intentional override. null means keep following automatic hints.
    if provider.capabilities is not None:
        return list(provider.capabilities)
    result = set(infer_capabilities(provider.model_name, provider.provider_type))
    config = provider.extra_config if isinstance(provider.extra_config, dict) else {}
    # Compatibility for existing configured models. Manual tags always win.
    for flag, tags in [('supports_vision', ['image_understanding', 'multi_image_understanding']),
                       ('supports_reference_images', ['reference_image_generation'])]:
        if config.get(flag) is True:
            result.update(tags)
        elif config.get(flag) is False:
            result.difference_update(tags)
    return sorted(result)


def supports(provider, *required):
    return set(required).issubset(effective_capabilities(provider))


def filter_capabilities(queryset, params):
    from rest_framework.exceptions import ValidationError
    raw = params.get('capabilities', '')
    node = params.get('node_type', '')
    required = [s.strip() for s in raw.split(',') if s.strip()]
    if node:
        if node not in NODE_CAPABILITIES:
            raise ValidationError({'node_type': '未知的节点能力要求。'})
        required.extend(NODE_CAPABILITIES[node])
    if any(tag not in CAPABILITIES for tag in required):
        raise ValidationError({'capabilities': '包含未知能力标签。'})
    if not required:
        return queryset
    # Portable for SQLite and MySQL JSON fields; preserves queryset pagination/order.
    ids = [p.pk for p in queryset.only('id', 'model_name', 'provider_type', 'capabilities', 'extra_config')
           if supports(p, *required)]
    return queryset.filter(pk__in=ids)
