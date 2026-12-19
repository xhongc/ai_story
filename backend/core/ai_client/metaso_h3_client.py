"""秘塔 MiniMax H3 直连视频接口。"""

import requests

from core.ai_client.image2video_client import VideoGeneratorClient


class MetasoH3Client(VideoGeneratorClient):
    def create_video_task(self, prompt, model=None, duration_seconds=5,
                          aspect_ratio='16:9', resolution=None, image_uri=None,
                          image_uris=None, image_base64=None, image_base64s=None,
                          image_mime_type='image/jpeg', negative_prompt=None, generate_audio=True,
                          camera_movement_description=None, **kwargs):
        model = model or self.model or 'MiniMax-H3'
        happywan = model.lower() == 'happywan'
        quality = (resolution or ('720p' if happywan else '768P')).upper()
        if quality not in ({'480P', '720P', '1080P'} if happywan else {'480P', '768P', '1080P', '2K'}):
            raise ValueError('HappyWan 分辨率须为 480p、720p 或 1080p' if happywan else '秘塔 H3 分辨率须为 480p、768P、1080p 或 2K')
        min_duration = 2 if happywan else 4
        max_duration = 45 if happywan else (15 if quality == '2K' else 30)
        if type(duration_seconds) is not int or not min_duration <= duration_seconds <= max_duration:
            raise ValueError(f'{model} 视频时长须为 {min_duration}–{max_duration} 整数秒')

        images = list(image_uris or [])
        if image_uri:
            images.insert(0, image_uri)
        encoded_images = list(image_base64s or [])
        if image_base64:
            encoded_images.insert(0, image_base64)
        image_inputs = self._build_image_inputs_for_openai_videos(images, encoded_images, image_mime_type)
        if not 1 <= len(image_inputs) <= (50 if happywan else 1):
            raise ValueError('HappyWan 需要 1–50 张图片' if happywan else '秘塔 H3 图生视频需要一张参考图片')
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
            'resolution': quality if quality in {'768P', '2K'} else quality.lower(),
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
                raise ValueError('不支持的秘塔图片地址')
        images.extend(super()._build_image_inputs_for_openai_videos([], resolved_image_base64s, image_mime_type))
        return images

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
