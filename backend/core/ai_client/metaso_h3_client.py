"""秘塔 H3、HappyWan 与 Seedance 直连图生视频接口。"""

import requests

from core.ai_client.image2video_client import VideoGeneratorClient
from core.ai_client.video_capabilities import (
    METASO_SEEDANCE, VideoInputError, validate_video_settings, video_capabilities,
)


class MetasoH3Client(VideoGeneratorClient):
    def create_video_task(self, prompt, model=None, duration_seconds=5,
                          aspect_ratio='16:9', resolution=None, image_uri=None,
                          image_uris=None, image_base64=None, image_base64s=None,
                          image_mime_type='image/jpeg', negative_prompt=None, generate_audio=True,
                          camera_movement_description=None, **kwargs):
        model = model or self.model or 'MiniMax-H3'
        happywan = model.lower() == 'happywan'
        seedance = model.lower() in METASO_SEEDANCE
        if seedance:
            model = model.lower()
        capabilities = video_capabilities('core.ai_client.metaso_h3_client.MetasoH3Client', model)
        quality = validate_video_settings(capabilities, resolution or capabilities['default_resolution'], duration_seconds)

        images = list(image_uris or [])
        if image_uri:
            images.insert(0, image_uri)
        encoded_images = list(image_base64s or [])
        if image_base64:
            encoded_images.insert(0, image_base64)
        image_inputs = self._build_image_inputs_for_openai_videos(images, encoded_images, image_mime_type)
        max_images = 50 if happywan else 30 if model == 'seedance-2.5' else 9
        if not 1 <= len(image_inputs) <= max_images:
            raise VideoInputError(f'{model} 图生视频需要 1–{max_images} 张参考图片')
        if not prompt.strip():
            raise ValueError('视频提示词不能为空')
        if aspect_ratio not in {'adaptive', '21:9', '16:9', '4:3', '1:1', '3:4', '9:16'}:
            raise ValueError('不支持的视频宽高比')

        payload = {
            'model': model,
            'content': [
                {'type': 'text', 'text': self._build_prompt_text(prompt, negative_prompt, camera_movement_description)},
                *[{'type': 'image_url', 'image_url': {'url': url},
                   'role': 'reference_image' if len(image_inputs) > 1 else 'first_frame'}
                  for url in image_inputs],
            ],
            'resolution': quality,
            'duration': duration_seconds,
            'ratio': 'adaptive',
            'fast_mode': False,
        }
        if happywan:
            payload.pop('fast_mode')
            payload['ratio'] = aspect_ratio or 'adaptive'
            payload['model_parameters'] = {'generate_audio': generate_audio}
            if kwargs.get('seed') is not None:
                seed = kwargs['seed']
                if type(seed) is not int or not 0 <= seed <= 2147483647:
                    raise ValueError('HappyWan seed 须为 0–2147483647 的整数')
                payload['model_parameters']['seed'] = seed
        elif seedance:
            # Seedance 文档未提供 generate_audio 开关，沿用供应商默认音轨行为。
            payload.pop('fast_mode')
            payload['ratio'] = aspect_ratio
        elif not generate_audio:
            payload['generate_audio'] = False
        response = requests.post(self.base_url, json=payload, headers=self.headers, timeout=kwargs.get('timeout', self.timeout))
        response.raise_for_status()
        return response.json()

    def _build_image_inputs_for_openai_videos(self, image_uris, resolved_image_base64s, image_mime_type):
        images = []
        for item in image_uris or []:
            url = item.get('url') if isinstance(item, dict) else item
            if not url:
                continue
            if url.startswith('/api/v1/content/storage/image/'):
                encoded = self._read_storage_image_as_base64(url)
                images.append(f'data:{image_mime_type};base64,{encoded}')
            elif url.startswith(('http://', 'https://', 'data:', 'mm_file://')):
                images.append(url)
            else:
                raise VideoInputError('不支持的秘塔图片地址')
        images.extend(super()._build_image_inputs_for_openai_videos([], resolved_image_base64s, image_mime_type))
        return list(dict.fromkeys(images))

    def _build_task_status_url(self, task_id):
        return f'{self.base_url.rsplit("/", 1)[0]}/query/video_generation/{task_id}'

    def get_task_status(self, task_id):
        response = requests.get(self._build_task_status_url(task_id), headers=self.headers, timeout=self.timeout)
        response.raise_for_status()
        task = response.json().get('task')
        if not isinstance(task, dict) or not task.get('status'):
            raise ValueError('秘塔 H3 查询响应缺少 task.status')
        if task['status'] == 'cancelled':
            task['status'] = 'failed'
        return task

    def _extract_video_data_from_task_result(self, task_result, task_id):
        url = (task_result.get('content') or {}).get('url')
        if not url:
            raise ValueError('秘塔 H3 任务已完成，但响应中缺少 content.url')
        try:
            response = requests.get(self._build_task_status_url(task_id) + '/usage',
                                    headers=self.headers, timeout=self.timeout)
            response.raise_for_status()
            usage = response.json()
            if isinstance(usage, dict) and 'total_credits' in usage:
                task_result['usage'] = usage
        except (requests.RequestException, ValueError):
            pass  # Billing lookup failure must not discard an already generated video.
        return [{'url': url}]
