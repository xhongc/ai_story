"""秘塔 H3 异步文生图接口。"""

import re
import time
import uuid

import requests

from core.ai_client.base import AIResponse
from core.ai_client.executors.openai_images_generation_executor import OpenAIImagesGenerationExecutor
from core.ai_client.image_result_utils import localize_image_item


class MetasoImageClient(OpenAIImagesGenerationExecutor):
    def get_image_task(self, task_id, *, timeout, api_url=None, api_key=None):
        request_url = (api_url or self.api_url).rstrip('/')
        query_url = f'{request_url.rsplit("/", 1)[0]}/query/image_generation/{task_id}'
        response = requests.get(query_url, headers={
            'Authorization': f'Bearer {api_key or self.api_key}',
        }, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        task = data.get('task') if isinstance(data, dict) else None
        if not isinstance(task, dict) or any(
            record.get('task_id', task_id) != task_id for record in (data, task)
        ):
            raise ValueError('秘塔生图响应缺少匹配的任务')
        return task

    def _run_request(self, request, api_url=None, api_key=None, model_name=None):
        started = time.monotonic()
        timeout = self.config.get('timeout', 180)
        request_url = (api_url or self.api_url).rstrip('/')
        headers = {'Authorization': f'Bearer {api_key or self.api_key}'}
        submitted = False
        task_id = None
        try:
            prompt = request.prompt.strip()
            if not 1 <= len(prompt) <= 2000:
                raise ValueError('秘塔图片提示词须为 1–2000 字符')
            if request.sample_count != 1:
                raise ValueError('秘塔每个任务仅支持生成一张图片')
            if len(request.reference_images) > 3:
                raise ValueError('秘塔图片最多支持三张参考图')
            size = request.size or '2560x1440'
            width, height = map(int, size.split('x'))
            if min(width, height) <= 0 or not 655360 <= width * height <= 20000000 or not 1 / 3 <= width / height <= 3:
                raise ValueError('秘塔图片尺寸须为 655360–20000000 像素，宽高比 1:3–3:1')
            payload = {'model': model_name or self.model_name, 'prompt': prompt, 'size': size}
            if request.reference_images:
                from core.ai_client.metaso_h3_client import MetasoH3Client
                client = MetasoH3Client(api_url=request_url)
                images = client._build_image_inputs_for_openai_videos(request.reference_images, [], 'image/jpeg')
                payload['images'] = [{'image_url': url} for url in images]
            for key in ('output_format', 'output_compression', 'enhance_prompt'):
                if key in request.extra or key in self.config:
                    payload[key] = request.extra.get(key, self.config.get(key))
            submitted = True
            response = requests.post(request_url, json=payload,
                                     headers={**headers, 'Idempotency-Key': str(uuid.uuid4())}, timeout=timeout)
            response.raise_for_status()
            task_id = response.json().get('task_id')
            if not task_id:
                raise ValueError('秘塔生图响应缺少 task_id')
            from apps.models.audit import record_provider_task

            record_provider_task(self, task_id, request_url, schedule_asset_preview=True)
            max_wait = self.config.get('max_wait_time', timeout)
            while time.monotonic() - started < max_wait:
                task = self.get_image_task(task_id, timeout=timeout, api_url=request_url, api_key=api_key)
                status = task.get('status')
                if status == 'succeeded':
                    content = task.get('content') or {}
                    if not content.get('url'):
                        raise ValueError('秘塔生图结果缺少 content.url')
                    item = localize_image_item({'url': content['url']}, width, height, timeout)
                    return AIResponse(success=True, text=item['url'], data=[item],
                                      metadata={'task_id': task_id, 'file_id': content.get('file_id'),
                                                'seed': task.get('seed'), 'usage': task.get('usage', {})})
                if status in {'failed', 'cancelled'}:
                    return AIResponse(success=False, error=task.get('error_message') or f'秘塔生图任务 {status}',
                                      metadata={'task_id': task_id})
                if status not in {'queued', 'running'}:
                    raise ValueError('秘塔生图响应缺少有效 task.status')
                time.sleep(self.config.get('poll_interval', 3))
            raise TimeoutError('等待秘塔生图任务超时')
        except requests.HTTPError as exc:
            response = exc.response
            status = response.status_code if response is not None else '未知'
            try:
                body = response.json() if response is not None else {}
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            error = body.get('error') or {}
            error = error if isinstance(error, dict) else {}

            def safe(value):
                text = value if isinstance(value, str) else ''
                key = api_key or self.api_key
                if key:
                    text = text.replace(key, '[凭据已省略]')
                text = re.sub(r'data:[^,\s]+;base64,[A-Za-z0-9+/=]+', '[图片已省略]', text)
                return re.sub(r'https?://[^\s<>]+', '[地址已省略]', text)[:500]

            detail = '；'.join(filter(None, [safe(error.get('code') or error.get('type')), safe(error.get('message'))]))
            metadata = {'http_status': status, 'request_id': safe(body.get('request_id'))}
            if task_id:
                metadata.update(task_id=task_id, outcome_unknown=True)
            elif isinstance(status, int) and status >= 500:
                metadata['outcome_unknown'] = True
            return AIResponse(success=False, error=f'秘塔图片接口 HTTP {status}：{detail or "接口未返回错误详情"}',
                              metadata=metadata)
        except (requests.RequestException, ValueError, TimeoutError) as exc:
            metadata = {'outcome_unknown': True} if submitted else {}
            if task_id:
                metadata['task_id'] = task_id
            return AIResponse(success=False, error=str(exc), metadata=metadata)
