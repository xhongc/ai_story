"""OpenCode HTTP protocol operations."""

import json
from json import JSONDecodeError
from urllib.parse import quote

import requests


class AgentRuntimeError(RuntimeError):
    """A runtime failure whose message is safe to show to the user."""


class OpenCodeRuntime:
    def __init__(self, base_url, session_factory):
        self.base_url = base_url
        self.session_factory = session_factory

    def supports_v2(self):
        if not self.base_url:
            return False
        with self.session_factory() as client:
            response = client.get(f'{self.base_url}/api/info', timeout=5)
            if response.status_code in (401, 403):
                raise AgentRuntimeError(
                    'Agent 运行服务认证失败，请检查 AGENT_SERVER_USERNAME 和 '
                    'AGENT_SERVER_PASSWORD 是否与运行服务一致。'
                )
            # Only a missing endpoint indicates the legacy protocol. An unhealthy
            # or inaccessible v2 server must not trigger legacy writes.
            if response.status_code in (404, 405):
                return False
            response.raise_for_status()
            return response.ok and 'application/json' in response.headers.get('Content-Type', '')

    def request_v2(self, method, path, **kwargs):
        with self.session_factory() as client:
            response = client.request(method, self.base_url + path, timeout=30, **kwargs)
            response.raise_for_status()
            if response.status_code == 204:
                return None
            if 'application/json' not in response.headers.get('Content-Type', ''):
                raise RuntimeError('Agent 接口返回了网页，请检查版本和 API 路径。')
            payload = response.json()
            return payload.get('data', payload) if isinstance(payload, dict) else payload

    def create_legacy_session(self, directory, title):
        with self.session_factory() as client:
            response = client.post(f'{self.base_url}/session', params={'directory': directory},
                                   json={'title': title}, timeout=30)
            response.raise_for_status()
            return response.json()['id']

    def submit_prompt(self, session_id, payload):
        return self.request_v2('POST', f'/api/session/{session_id}/prompt', json=payload)

    def session_snapshot(self, session_id):
        return self.request_v2('GET', f'/api/session/{session_id}')

    def assistant_messages(self, session_id, *, limit=None):
        params = {'type': 'assistant', 'order': 'desc'}
        if limit is not None:
            params['limit'] = limit
        return self.request_v2('GET', f'/api/session/{session_id}/message', params=params)

    def reply_form(self, session_id, form_id, answer):
        path = f"/api/session/{quote(session_id, safe='')}/form/{quote(form_id, safe='')}/reply"
        return self.request_v2('POST', path, json={'answer': answer})

    def abort_legacy_session(self, directory, session_id):
        with self.session_factory() as client:
            response = client.post(f'{self.base_url}/session/{session_id}/abort',
                                   params={'directory': directory}, timeout=15)
            response.raise_for_status()

    def connect_v2_events(self, *, read_timeout=120):
        response = self.session_factory().get(
            self.base_url + '/api/event', stream=True, timeout=(10, read_timeout),
        )
        try:
            response.raise_for_status()
            if 'text/event-stream' not in response.headers.get('Content-Type', ''):
                raise RuntimeError('Agent 事件接口不支持 SSE。')
        except Exception:
            response.close()
            raise
        return response

    def iter_sse_events(self, response):
        event_lines = []
        pending = bytearray()
        try:
            # Preserve HTTP chunk boundaries; byte-at-a-time iter_lines repeatedly copies large image payloads.
            for chunk in response.iter_content(chunk_size=None, decode_unicode=False):
                if not chunk:
                    continue
                pending.extend(chunk)
                lines = pending.split(b'\n')
                pending = bytearray(lines.pop())
                for raw_line in lines:
                    line = raw_line.rstrip(b'\r').decode('utf-8', errors='replace')
                    if not line:
                        payload = self._parse_sse_event_lines(event_lines)
                        event_lines = []
                        if payload is not None:
                            yield payload
                    else:
                        event_lines.append(line)
        except requests.exceptions.ReadTimeout:
            return
        except requests.exceptions.ConnectionError as exc:
            if 'Read timed out' not in str(exc):
                raise
            return
        if pending:
            event_lines.append(pending.decode('utf-8', errors='replace').rstrip('\r'))
        payload = self._parse_sse_event_lines(event_lines)
        if payload is not None:
            yield payload

    def _parse_sse_event_lines(self, lines):
        if not lines:
            return None

        data_lines = []
        for line in lines:
            if line.startswith('data: '):
                data_lines.append(line[6:])
            elif line.startswith('data:'):
                data_lines.append(line[5:])

        if not data_lines:
            return None

        payload_text = '\n'.join(data_lines)
        try:
            return json.loads(payload_text)
        except JSONDecodeError:
            return None
