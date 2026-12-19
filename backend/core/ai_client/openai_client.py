"""
OpenAI兼容的LLM客户端实现
支持OpenAI API和兼容接口
"""

import codecs
import requests
import json
import time
from typing import Dict, Any, Generator
from .base import LLMClient, AIResponse


class OpenAIClient(LLMClient):
    """
    OpenAI客户端实现
    兼容OpenAI API和类似接口
    支持流式和非流式生成
    """

    def _generate_text(
        self,
        prompt: str,
        max_tokens: int = None,
        temperature: float = None,
        **kwargs
    ) -> AIResponse:
        """生成文本(非流式) 废弃"""

        start_time = time.time()

        headers = {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json'
        }

        payload = {
            'model': self.model_name,
            'messages': [
                {'role': 'user', 'content': prompt}
            ],
            'max_tokens': max_tokens or self.config.get("max_tokens", 4096),
            'temperature': temperature or self.config.get("temperature", 0.7),
            **kwargs
        }

        try:
            timeout = self.config.get('timeout', 60)

            response = requests.post(
                f'{self.api_url}',
                headers=headers,
                json=payload,
                timeout=timeout
            )

            if response.status_code == 200:
                result = response.json()
                latency_ms = int((time.time() - start_time) * 1000)

                return AIResponse(
                    success=True,
                    text=result['choices'][0]['message']['content'],
                    metadata={
                        'tokens_used': result.get('usage', {}).get('total_tokens'),
                        'usage': result.get('usage', {}),
                        'latency_ms': latency_ms,
                        'model': self.model_name,
                    }
                )
            else:
                return AIResponse(
                    success=False,
                    error=f'API请求失败: {response.status_code} - {response.text}'
                )

        except requests.RequestException as e:
            return AIResponse(
                success=False,
                error=f'网络请求错误: {str(e)}'
            )
        except Exception as e:
            return AIResponse(
                success=False,
                error=f'未知错误: {str(e)}'
            )

    def generate_stream(self, prompt, system_prompt='', max_tokens=2000, temperature=0.7, **kwargs):
        messages = ([{'role': 'system', 'content': system_prompt}] if system_prompt else [])
        messages.append({'role': 'user', 'content': prompt})
        payload = {'model': self.model_name, 'messages': messages, 'max_tokens': max_tokens,
                   'temperature': temperature, 'stream': True,
                   'stream_options': {'include_usage': True}, **kwargs}
        started = time.monotonic()
        full_text, usage, finish_reason = '', {}, ''
        response = None

        def read_line(line):
            nonlocal full_text, usage, finish_reason
            if not line.startswith('data:') or line[5:].strip() == '[DONE]':
                return
            try:
                data = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                return
            if isinstance(data.get('usage'), dict):
                usage = data['usage']
            if data.get('error'):
                raise ValueError(str(data['error']))
            for choice in data.get('choices') or []:
                text = (choice.get('delta') or {}).get('content') or ''
                full_text += text
                finish_reason = choice.get('finish_reason') or finish_reason
                if text:
                    yield {'type': 'token', 'content': text, 'full_text': full_text}

        try:
            response = requests.post(self.api_url, headers={
                'Authorization': f'Bearer {self.api_key}', 'Content-Type': 'application/json',
            }, json=payload, timeout=self.config.get('timeout', 3000), stream=True)
            response.raise_for_status()
            decoder = codecs.getincrementaldecoder('utf-8')()
            buffer = ''
            for chunk in response.iter_content(chunk_size=1024):
                if not chunk:
                    continue
                buffer += decoder.decode(chunk)
                while '\n' in buffer:
                    line, buffer = buffer.split('\n', 1)
                    yield from read_line(line.strip())
            buffer += decoder.decode(b'', final=True)
            if buffer.strip():
                yield from read_line(buffer.strip())
            # Usage often arrives after finish_reason in a separate SSE frame.
            yield {'type': 'done', 'full_text': full_text, 'metadata': {
                'latency_ms': int((time.monotonic() - started) * 1000), 'model': self.model_name,
                'finish_reason': finish_reason, 'usage': usage,
            }}
        except (requests.RequestException, ValueError) as exc:
            yield {'type': 'error', 'error': str(exc), 'metadata': {'usage': usage}}
        finally:
            if response is not None:
                response.close()

    def validate_config(self) -> bool:
        """验证配置"""
        if not self.api_url or not self.api_key or not self.model_name:
            return False

        # 简单的连通性测试
        try:
            headers = {'Authorization': f'Bearer {self.api_key}'}
            response = requests.get(
                f'{self.api_url}/models',
                headers=headers,
                timeout=10
            )
            return response.status_code in [200, 401]  # 401表示认证问题,但API可达
        except Exception:
            return False
