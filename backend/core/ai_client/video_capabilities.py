"""Known video limits shared by executors and the comic agent context."""


class VideoInputError(ValueError):
    """Local validation message safe to show without provider response data."""


METASO_H3 = {
    'resolutions': ['480p', '768P', '1080p', '2K'], 'default_resolution': '768P',
    'duration_min': 4, 'duration_max': 30, 'duration_max_by_resolution': {'2K': 15},
}
HAPPYWAN = {
    'resolutions': ['480p', '720p', '1080p'], 'default_resolution': '720p',
    'duration_min': 2, 'duration_max': 45, 'duration_max_by_resolution': {},
}
METASO_SEEDANCE = {
    'seedance-2.0-mini': {
        'resolutions': ['480p', '720p'], 'default_resolution': '720p',
        'duration_min': 4, 'duration_max': 15, 'duration_max_by_resolution': {},
    },
    'seedance-2.0-fast': {
        'resolutions': ['480p', '720p'], 'default_resolution': '720p',
        'duration_min': 4, 'duration_max': 15, 'duration_max_by_resolution': {},
    },
    'seedance-2.0': {
        'resolutions': ['480p', '720p', '1080p', '4k'], 'default_resolution': '720p',
        'duration_min': 4, 'duration_max': 15, 'duration_max_by_resolution': {},
    },
    'seedance-2.5': {
        'resolutions': ['480p', '720p', '1080p'], 'default_resolution': '720p',
        'duration_min': 4, 'duration_max': 30, 'duration_max_by_resolution': {},
    },
}
UCLOUD_H3 = {
    'resolutions': ['480p', '768P', '1080p', '2K', '4K'], 'default_resolution': '768P',
    'duration_min': 4, 'duration_max': 30, 'duration_max_by_resolution': {},
}


def video_capabilities(executor, model):
    if executor == 'core.ai_client.metaso_h3_client.MetasoH3Client':
        return METASO_SEEDANCE.get(model.lower()) or (HAPPYWAN if model.lower() == 'happywan' else METASO_H3)
    if executor == 'core.ai_client.ucloud_h3_client.UCloudH3Client':
        return UCLOUD_H3
    return None



def video_audio_default(executor, model):
    """Enable audio for model families with known native audio support."""
    model = model.strip().lower()
    if executor == 'core.ai_client.metaso_h3_client.MetasoH3Client':
        return model in {'minimax-h3', 'happywan'} or model in METASO_SEEDANCE
    if executor == 'core.ai_client.ucloud_h3_client.UCloudH3Client':
        return model in {'minimax-h3', 'minimax-h3-lite'}
    if executor == 'core.ai_client.volcengine_image2video_client.VolcengineImage2VideoClient':
        return model.startswith(('doubao-seedance-1-5-pro-', 'doubao-seedance-2-0-'))
    if executor == 'core.ai_client.image2video_client.VideoGeneratorClient':
        return model == 'veo-3' or model.startswith('veo-3.')
    return False


def validate_video_settings(capabilities, resolution, duration):
    canonical = next((item for item in capabilities['resolutions'] if item.lower() == str(resolution).lower()), None)
    if canonical is None:
        raise ValueError('分辨率须为 ' + '、'.join(capabilities['resolutions']))
    maximum = capabilities['duration_max_by_resolution'].get(canonical, capabilities['duration_max'])
    minimum = capabilities['duration_min']
    if type(duration) is not int or not minimum <= duration <= maximum:
        raise ValueError(f'{canonical} 视频时长须为 {minimum}–{maximum} 整数秒')
    return canonical
