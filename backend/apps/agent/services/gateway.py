import base64
import json
import re
from pathlib import Path
from json import JSONDecodeError

import requests
from django.conf import settings

from apps.models.models import ModelProvider
from apps.models.opencode_config import OpencodeConfigSyncService
from .builtin_models import BuiltinAgentModelRegistry
from .local_agent import LocalAgentResponder


AGENT_UI_BLOCK_RE = re.compile(r'```agent-ui\s*(\{.*?\})\s*```', re.DOTALL)
AGENT_ARTIFACTS_BLOCK_RE = re.compile(r'```agent-artifacts\s*(\{.*?\})\s*```', re.DOTALL)
RUNTIME_PROVIDER_MAP_UNSET = object()


class AgentGateway:
    def __init__(self):
        self.server_base_url = (getattr(settings, 'AGENT_SERVER_BASE_URL', '') or '').rstrip('/')
        self.server_username = (getattr(settings, 'AGENT_SERVER_USERNAME', '') or '').strip()
        self.server_password = (getattr(settings, 'AGENT_SERVER_PASSWORD', '') or '').strip()
        self.model_provider_id = (getattr(settings, 'AGENT_MODEL_PROVIDER_ID', '') or 'opencode').strip()
        self.model_id = (getattr(settings, 'AGENT_MODEL_ID', '') or 'big-pickle').strip()
        self.model_variant = (getattr(settings, 'AGENT_MODEL_VARIANT', '') or '').strip()
        self.agent_name = (getattr(settings, 'AGENT_REMOTE_AGENT_NAME', '') or '').strip()
        self.project_directory = getattr(settings, 'AGENT_SERVER_WORKSPACE_PATH')
        self.local_responder = LocalAgentResponder()
        self._v2 = None

    def bind_workspace(self, user_id, scope_key):
        from django.shortcuts import get_object_or_404
        from apps.agent.models import WorkspaceSession
        from .workspace import scope_session_id, workspace_root, runtime_directory
        session_id = scope_session_id(scope_key)
        if session_id:
            row = get_object_or_404(WorkspaceSession, pk=session_id, user_id=user_id)
            workspace_root(row)
            self.project_directory = runtime_directory(row)

    def _headers(self):
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }
        if self.server_password:
            # 要编码的字符串
            # 步骤：字符串 → bytes → base64
            pwd = f"{self.server_username or 'opencode'}:{self.server_password}"
            bytes_data = pwd.encode("utf-8")  # 转成字节
            base64_result = base64.b64encode(bytes_data).decode("utf-8")  
            headers["Authorization"] = f"Basic {base64_result}"
        return headers

    def _session(self):
        session = requests.Session()
        session.headers.update(self._headers())
        return session

    def _query_params(self):
        return {'directory': self.project_directory}

    def _build_system_prompt(self, context, ui_context):
        if context.get('state_token'):
            return (
                '你是当前画布的创作助手。画布、分镜、导演台和剪辑时间线必须使用 workflow 状态工具修改。'
                '画布用 read/validate/commit_canvas_graph；所属项目分镜用 read/validate/commit_storyboards。'
                '先读各自契约及基础版本，不混用 revision。分镜只编辑 Storyboard 领域记录，任务输出和 domain_data 不是写入目标。'
                '保留未要求修改的对象、媒体关联、系统事实；图编辑不代表工作流已执行，分镜编辑不代表媒体已生成。'
                '剪辑先调用 read_composition 和 list_composition_assets，按契约构造完整文档，'
                '再 validate_composition 和 commit_composition；使用时间线独立 revision，不使用画布版本。'
                '只能原样引用目录中的素材，保留无关字段与 ID，不能编造 URL、时长或生成成功状态。'
                '默认允许编辑当前画布的导演台和时间线，仍须通过状态工具和版本校验。'
                '先列出并读取目标场景与契约，再提交完整候选场景及基础版本。保留无关对象。'
                '提交冲突时重读核对，不得强制覆盖；成功回执才表示已保存。'
                '授权仅适用于当前画布与本轮执行，不展示 state_token。'
                '不得通过代码、文件或其他接口直接修改业务数据库。'
                '新建导演台仍可使用 create_director_scene，已有场景不要新建替代。'
                '新建时在回复末尾输出标签为 agent-ui 的 JSON 代码块，结构为 {"ui_intents": [{"intent": "create_director_scene", "params": {"name": "场景名称", "scene": {}}}]}，scene 遵守上下文契约。'
                '\n当前上下文：' + json.dumps(context, ensure_ascii=False)
            )
        if context.get('page_type') == 'comic_workspace':
            prompt_path = Path(settings.AGENT_COMIC_PROMPT_FILE)
            prompt = prompt_path.read_text(encoding='utf-8')
            skill = Path(settings.AGENT_COMIC_SKILL_FILE).read_text(encoding='utf-8')
            prompt += '\n\n' + skill
            return (
                prompt + '\n\n生成视频前必须检查 video_model_capabilities：严格使用 resolutions 中的拼写，时长遵守 duration_min、duration_max 和 duration_max_by_resolution。未指定分辨率时使用 default_resolution。不要默认所有模型都支持 720p。用户指定不支持的规格时先说明限制并确认取舍，禁止静默降级或重复提交付费任务。limits_known=false 表示未登记限制，不代表任意参数可用。\n'
                + f'\n\n## 当前会话环境\n工作目录：{self.project_directory}\n'
                + json.dumps(context, ensure_ascii=False)
            )
        director_instruction = (
            '用户要求搭建 3D 场景或导演台时，按 UI 上下文 director_scene_contract 生成 create_director_scene 动作，params 为 {name, scene}，scene 严格遵守 schema。使用目录中的 assetId，坐标单位米，旋转单位弧度。只创建新节点，不覆盖已有节点；不要用图片代替可编辑的 3D 场景。动作交由前端校验保存，返回动作不代表已完成保存。'
            if context.get('page_type') == 'linknow_agent' and context.get('scene') == 'canvas_creation' else ''
        )
        return (
            '你是 AI Story 的页面助手。'
            '你可以结合业务上下文给出简洁建议。'
            '你不能假设自己直接操作浏览器。'
            '除非用户明确要求，否则不要主动搜索代码、不要调用工具、不要进入长链路研究。'
            '优先直接根据 system prompt 中提供的业务上下文与 UI 上下文回答。'
            '如果需要前端执行动作，请在回复末尾输出 fenced code block，标签必须是 agent-ui，JSON 结构为 {"ui_intents": [...]}。'
            'intent 只能从 allowed_ui_actions 中选择。'
            f'{director_instruction}'
            '正文保持简洁，先解释，再给 0-3 个动作。'
            f'\n\n业务上下文:\n{json.dumps(context, ensure_ascii=False)}'
            f'\n\nUI 上下文:\n{json.dumps(ui_context or {}, ensure_ascii=False)}'
        )

    @staticmethod
    def _message_with_references(user_message, context):
        references = context.get('referenced_files') or []
        if not references:
            return user_message
        return user_message + '\n\n本轮用户明确引用的工作区文件：\n' + json.dumps(references, ensure_ascii=False) + (
            '\n上面是本次指令的具体对象。先读取这些文件，再根据实际内容回答。'
            '图片引用请读取 absolute_path；需要生成或修改图片、视频时，将对应 path 传入工具 reference_paths。'
            '不能仅凭文件名猜测画面，也不能把“知道路径”说成“看过图片”；若所选模型无法读图，请说明限制。'
        )

    def _build_message_parts(self, user_message):
        return [{
            'type': 'text',
            'text': user_message,
        }]

    def _fetch_runtime_provider_map(self):
        if not self.server_base_url:
            return {}

        if self._is_v2():
            models = self._v2_request('GET', '/api/model', params=self._v2_location())
            result = {}
            for model in models:
                if model.get('enabled'):
                    provider = result.setdefault(model['providerID'], {'id': model['providerID'], 'models': {}})
                    provider['models'][model['id']] = {'id': model['id'], 'name': model.get('name') or model['id']}
            return result
        client = self._session()
        response = client.get(
            f'{self.server_base_url}/config/providers',
            params=self._query_params(),
            timeout=15,
        )
        response.raise_for_status()

        payload = response.json() or {}
        providers = payload.get('providers') or []
        return {
            item.get('id'): item
            for item in providers
            if item.get('id')
        }

    def fetch_runtime_provider_map_safe(self):
        if not self.server_base_url:
            return {}
        try:
            return self._fetch_runtime_provider_map()
        except requests.RequestException:
            return None

    def _runtime_provider_has_model(self, provider_info, model_id):
        models = provider_info.get('models') or {}
        if isinstance(models, dict):
            return model_id in models
        if isinstance(models, list):
            for item in models:
                if item == model_id:
                    return True
                if isinstance(item, dict) and item.get('id') == model_id:
                    return True
        return False

    def get_runtime_model_status(self, provider_id, model_id, provider_map=RUNTIME_PROVIDER_MAP_UNSET):
        if not self.server_base_url:
            return {
                'runtime_checked': True,
                'runtime_available': True,
                'runtime_status': 'ready',
            }

        if provider_map is RUNTIME_PROVIDER_MAP_UNSET:
            provider_map = self.fetch_runtime_provider_map_safe()

        if provider_map is None:
            return {
                'runtime_checked': False,
                'runtime_available': False,
                'runtime_status': 'unknown',
            }

        provider_info = provider_map.get(provider_id) or {}
        runtime_available = self._runtime_provider_has_model(provider_info, model_id)
        return {
            'runtime_checked': True,
            'runtime_available': runtime_available,
            'runtime_status': 'ready' if runtime_available else 'restart_required',
        }

    def get_selection_runtime_status(self, selected_model_provider_id='', provider_map=RUNTIME_PROVIDER_MAP_UNSET):
        model_target = self._resolve_model_target(selected_model_provider_id)
        status = self.get_runtime_model_status(
            model_target['provider_id'],
            model_target['model_id'],
            provider_map=provider_map,
        )
        return {
            **status,
            'provider_id': model_target['provider_id'],
            'model_id': model_target['model_id'],
            'variant': model_target.get('variant') or '',
        }

    def _assert_runtime_model_available(self, provider_id, model_id, selected_model_provider_id=''):
        if not self.server_base_url or not selected_model_provider_id:
            return

        runtime_status = self.get_runtime_model_status(provider_id, model_id)
        if runtime_status['runtime_available']:
            return

        OpencodeConfigSyncService.sync()
        raise RuntimeError(
            f'所选助手模型 {provider_id}/{model_id} 已写入 opencode 配置文件，但当前 opencode serve 尚未加载它。请重启 opencode serve 后重试。'
        )

    def _resolve_model_target(self, selected_model_provider_id=''):
        if selected_model_provider_id:
            builtin_model = BuiltinAgentModelRegistry.get_model(selected_model_provider_id)
            if builtin_model:
                return {
                    'provider_id': builtin_model['provider_id'],
                    'model_id': builtin_model['model_id'],
                    'variant': builtin_model.get('variant') or '',
                }

            if selected_model_provider_id.startswith('builtin:'):
                raise ValueError('所选内置模型不可用，请检查 API 与 worker 的 AGENT_SHOW_FREE_MODELS 配置及 Agent 运行时模型列表。')

            provider = ModelProvider.objects.filter(
                id=selected_model_provider_id,
                provider_type='llm',
                is_active=True,
            ).first()
            if provider:
                runtime_target = OpencodeConfigSyncService.build_runtime_target(provider)
                return {
                    'provider_id': runtime_target['provider_id'],
                    'model_id': runtime_target['model_id'],
                    'variant': runtime_target.get('variant') or '',
                }

        return {
            'provider_id': self.model_provider_id,
            'model_id': self.model_id,
            'variant': self.model_variant,
        }

    def _build_prompt_payload(self, user_message, context, ui_context, selected_model_provider_id='', include_agent=True):
        model_target = self._resolve_model_target(selected_model_provider_id)
        self._assert_runtime_model_available(
            model_target['provider_id'],
            model_target['model_id'],
            selected_model_provider_id=selected_model_provider_id,
        )
        payload = {
            'model': {
                'providerID': model_target['provider_id'],
                'modelID': model_target['model_id'],
            },
            # 'system': self._build_system_prompt(context, ui_context),
            'parts': self._build_message_parts(self._message_with_references(user_message, context)),
            'noReply': False,
        }
        if context.get('page_type') == 'comic_workspace' or (context.get('page_type') == 'linknow_agent' and context.get('scene') == 'canvas_creation'):
            payload['system'] = self._build_system_prompt(context, ui_context)
        if model_target['variant']:
            payload['variant'] = model_target['variant']
        if include_agent and self.agent_name:
            payload['agent'] = self.agent_name
        return payload

    def _should_retry_without_agent(self, error):
        if not self.agent_name:
            return False

        response = getattr(error, 'response', None)
        if response is None:
            return False

        try:
            payload = response.json() or {}
            message = json.dumps(payload, ensure_ascii=False)
        except ValueError:
            message = response.text or ''

        normalized = message.lower()
        schema_markers = (
            'invalid json payload',
            'unknown name "ref"',
            "unknown name '$ref'",
            'function_declarations',
            'function declarations',
            'tools[',
        )
        return any(marker in normalized for marker in schema_markers)

    def _submit_prompt(self, client, remote_session_id, user_message, context, ui_context, selected_model_provider_id=''):
        try:
            response = client.post(
                f'{self.server_base_url}/session/{remote_session_id}/prompt_async',
                params=self._query_params(),
                json=self._build_prompt_payload(
                    user_message,
                    context,
                    ui_context,
                    selected_model_provider_id=selected_model_provider_id,
                    include_agent=True,
                ),
                timeout=30,
            )
            response.raise_for_status()
            return
        except requests.HTTPError as error:
            if not self._should_retry_without_agent(error):
                raise

        retry_response = client.post(
            f'{self.server_base_url}/session/{remote_session_id}/prompt_async',
            params=self._query_params(),
            json=self._build_prompt_payload(
                user_message,
                context,
                ui_context,
                selected_model_provider_id=selected_model_provider_id,
                include_agent=False,
            ),
            timeout=30,
        )
        retry_response.raise_for_status()

    def ensure_remote_session(self, *, session, manager=None, user_id=None, scope_key=None):
        remote_session_id = session.get('agent_session_id')
        if remote_session_id:
            return remote_session_id

        if self._is_v2():
            payload = {'title': session.get('scope_key') or 'AI Story', 'location': {'directory': self.project_directory}}
            if self.agent_name:
                payload['agent'] = self.agent_name
            remote = self._v2_request('POST', '/api/session', json=payload)
            remote_session_id = remote['id']
            if manager and user_id and scope_key:
                manager.update_session(user_id, scope_key, agent_session_id=remote_session_id)
            return remote_session_id
        client = self._session()
        response = client.post(
            f'{self.server_base_url}/session',
            params=self._query_params(),
            json={'title': session.get('scope_key') or session.get('route_name') or 'ai-story-agent'},
            timeout=30,
        )
        response.raise_for_status()
        remote_session = response.json()
        remote_session_id = remote_session['id']

        if manager and user_id and scope_key:
            manager.update_session(user_id, scope_key, agent_session_id=remote_session_id)

        return remote_session_id

    def abort_session(self, remote_session_id):
        if not self.server_base_url or not remote_session_id:
            return False

        if self._is_v2():
            self._v2_request('POST', f'/api/session/{remote_session_id}/interrupt')
            return True
        client = self._session()
        response = client.post(
            f'{self.server_base_url}/session/{remote_session_id}/abort',
            params=self._query_params(),
            timeout=15,
        )
        response.raise_for_status()
        return True

    def stream_response(self, *, session, user_message, context, ui_context=None, selected_model_provider_id='', manager=None, user_id=None, scope_key=None):
        if not self.server_base_url:
            if context.get('page_type') == 'comic_workspace' or context.get('state_token'):
                yield {'type': 'error', 'message': '未配置 Agent 运行服务，无法执行创作任务。'}
                return
            yield from self.local_responder.stream_events(
                user_message=user_message,
                context=context,
                ui_context=ui_context,
                history=session.get('messages') or [],
            )
            return

        if self._is_v2():
            yield from self._stream_v2(session, user_message, context, ui_context,
                                       selected_model_provider_id, manager, user_id, scope_key)
            return

        if context.get('state_token'):
            yield {'type': 'error', 'message': '导演台状态编辑需要 OpenCode v2，请升级运行服务。'}
            return

        remote_session_id = self.ensure_remote_session(
            session=session,
            manager=manager,
            user_id=user_id,
            scope_key=scope_key,
        )

        client = self._session()
        event_response = client.get(
            f'{self.server_base_url}/event',
            params=self._query_params(),
            stream=True,
            timeout=(10, 120),
        )
        event_response.raise_for_status()

        if manager and not manager.workspace_run_active(user_id, scope_key, session.get('run_id')):
            event_response.close()
            return

        self._submit_prompt(
            client,
            remote_session_id,
            user_message,
            context,
            ui_context,
            selected_model_provider_id=selected_model_provider_id,
        )

        assistant_message_id = None
        accumulated_text = ''
        reasoning_part_text_lengths = {}
        seen_connected = False

        try:
            for payload in self._iter_sse_events(event_response):
                event_type = payload.get('type')
                properties = payload.get('properties') or {}

                if not seen_connected:
                    seen_connected = True
                    yield {'type': 'connected'}

                if event_type == 'message.updated':
                    info = properties.get('info') or {}
                    if info.get('sessionID') != remote_session_id:
                        continue
                    if info.get('role') == 'assistant':
                        assistant_message_id = info.get('id') or assistant_message_id
                        if user_id is not None and (info.get('time') or {}).get('completed'):
                            from apps.models.audit import record_agent_message
                            record_agent_message(info, user_id=user_id, session_id=remote_session_id, provider_id=selected_model_provider_id)
                        error = info.get('error') or {}
                        if error:
                            error_message = self._extract_error_message(error)
                            yield {'type': 'error', 'message': error_message}
                            return

                elif event_type == 'message.part.delta':
                    if properties.get('sessionID') != remote_session_id:
                        continue
                    if assistant_message_id and properties.get('messageID') != assistant_message_id:
                        continue
                    if properties.get('field') != 'text':
                        continue
                    delta = properties.get('delta') or ''
                    accumulated_text += delta
                    if delta:
                        yield {'type': 'token', 'content': delta}

                elif event_type == 'message.part.updated':
                    part = properties.get('part') or {}
                    if part.get('sessionID') != remote_session_id:
                        continue
                    if assistant_message_id and part.get('messageID') != assistant_message_id:
                        continue
                    if part.get('type') == 'step-start':
                        yield {'type': 'status', 'status': '正在整理回答...'}
                        continue
                    if part.get('type') == 'tool':
                        tool_name = part.get('tool') or '工具'
                        yield {
                            'type': 'tool_call',
                            'tool': tool_name,
                            'status': 'running',
                            'part': self._safe_tool_part(part),
                        }
                        yield {'type': 'status', 'status': f'正在调用 {tool_name}...'}
                        continue
                    if part.get('type') == 'reasoning':
                        reasoning_text = part.get('text') or ''
                        reasoning_part_id = part.get('id') or f'reasoning-{len(reasoning_part_text_lengths) + 1}'
                        previous_length = reasoning_part_text_lengths.get(reasoning_part_id, 0)
                        reasoning_delta = reasoning_text[previous_length:]
                        reasoning_part_text_lengths[reasoning_part_id] = len(reasoning_text)
                        if reasoning_delta:
                            yield {
                                'type': 'reasoning',
                                'content': reasoning_delta,
                                'part': self._safe_reasoning_part(part),
                            }
                        yield {'type': 'status', 'status': '正在分析当前问题...'}
                        continue
                    if part.get('type') == 'text' and part.get('text') and not accumulated_text:
                        accumulated_text = part.get('text') or ''

                elif event_type == 'session.error':
                    if properties.get('sessionID') != remote_session_id:
                        continue
                    yield {'type': 'error', 'message': self._extract_error_message(properties.get('error') or {})}
                    return

                elif event_type == 'session.idle':
                    if properties.get('sessionID') != remote_session_id:
                        continue
                    break
        finally:
            event_response.close()

        full_text = self.fetch_assistant_text(client, remote_session_id, assistant_message_id) or accumulated_text
        visible_text, ui_intents = self._extract_agent_ui(full_text)
        visible_text, artifacts = self._extract_agent_artifacts(visible_text)
        yield {
            'type': 'message',
            'role': 'assistant',
            'content': visible_text,
        }
        for intent in ui_intents:
            yield {
                'type': 'ui_intent',
                **intent,
            }
        for artifact in artifacts:
            yield {
                'type': 'artifact',
                'artifact': artifact,
            }
        yield {'type': 'done'}

    def _is_v2(self):
        if self._v2 is None:
            if not self.server_base_url:
                return False
            response = self._session().get(f'{self.server_base_url}/api/info', timeout=5)
            self._v2 = response.ok and 'application/json' in response.headers.get('Content-Type', '')
        return self._v2

    def _v2_location(self):
        return {'location[directory]': self.project_directory}

    def _v2_request(self, method, path, **kwargs):
        response = self._session().request(method, self.server_base_url + path, timeout=30, **kwargs)
        response.raise_for_status()
        if response.status_code == 204:
            return None
        if 'application/json' not in response.headers.get('Content-Type', ''):
            raise RuntimeError('Agent 接口返回了网页，请检查版本和 API 路径。')
        payload = response.json()
        return payload.get('data', payload) if isinstance(payload, dict) else payload

    def _ensure_workspace_mcp(self):
        from apps.mcp.auth import get_mcp_access_token
        token = get_mcp_access_token()
        if not settings.AGENT_MCP_SERVER_URL or not token:
            raise RuntimeError('漫剧生成工具未配置 MCP 地址或授权。')
        path = '/api/experimental/mcp/ai-story-workspace'
        self._v2_request('PUT', path, params=self._v2_location(), json={'config': {
            'type': 'remote', 'url': settings.AGENT_MCP_SERVER_URL,
            'headers': {'Authorization': f'Bearer {token}'}, 'oauth': False,
        }})
        self._v2_request('POST', path + '/connect', params=self._v2_location())

    def _stream_v2(self, session, user_message, context, ui_context, selected_model_provider_id,
                   manager, user_id, scope_key):
        if context.get('page_type') == 'comic_workspace' or context.get('state_token'):
            self._ensure_workspace_mcp()
        target = self._resolve_model_target(selected_model_provider_id)
        self._assert_runtime_model_available(target['provider_id'], target['model_id'], selected_model_provider_id)
        remote_id = self.ensure_remote_session(session=session, manager=manager, user_id=user_id, scope_key=scope_key)
        active = lambda: not manager or manager.workspace_run_active(user_id, scope_key, session.get('run_id'))
        if not active():
            return
        base = f'/api/session/{remote_id}'
        self._v2_request('POST', base + '/model', json={'model': {
            'providerID': target['provider_id'], 'id': target['model_id'],
            **({'variant': target['variant']} if target.get('variant') else {}),
        }})
        if context.get('page_type') == 'comic_workspace':
            self._v2_request('PUT', f'/api/experimental/session/{remote_id}/instructions/entries/ai-story.comic',
                             json={'value': self._build_system_prompt(context, ui_context)})
        elif context.get('page_type') == 'linknow_agent' and context.get('scene') == 'canvas_creation':
            self._v2_request('PUT', f'/api/experimental/session/{remote_id}/instructions/entries/ai-story.canvas',
                             json={'value': self._build_system_prompt(context, ui_context)})
        response = self._session().get(self.server_base_url + '/api/event', stream=True,
                                       timeout=(10, None) if context.get('page_type') == 'comic_workspace' else (10, 120))
        response.raise_for_status()
        if 'text/event-stream' not in response.headers.get('Content-Type', ''):
            response.close()
            raise RuntimeError('Agent 事件接口不支持 SSE。')
        previous = self._v2_request('GET', base + '/message', params={'type': 'assistant', 'order': 'desc', 'limit': 1})
        previous_id = previous[0].get('id') if previous else None
        text = ''
        terminal = False
        tool_names = {}
        reasoning_parts = {}
        try:
            run_id = session.get('run_id')
            payload = {'text': self._message_with_references(user_message, context)}
            if run_id:
                payload['id'] = 'msg_' + run_id
            if not active():
                return
            self._v2_request('POST', base + '/prompt', json=payload)
            if not active():
                self.abort_session(remote_id)
                return
            yield {'type': 'connected'}
            for event in self._iter_sse_events(response):
                if isinstance(event, str):
                    event = json.loads(event)
                data = event.get('data') or {}
                if (data.get('sessionID') or (data.get('form') or {}).get('sessionID')) != remote_id:
                    continue
                kind = event.get('type')
                if kind == 'session.text.delta':
                    delta = data.get('delta', '')
                    text += delta
                    yield {'type': 'token', 'content': delta}
                elif kind in ('session.reasoning.delta', 'session.reasoning.ended'):
                    part_id = f"{data.get('assistantMessageID')}:{data.get('ordinal')}"
                    previous = reasoning_parts.get(part_id, '')
                    delta = data.get('delta', '') if kind.endswith('delta') else data.get('text', '')[len(previous):]
                    reasoning_parts[part_id] = previous + delta
                    if delta:
                        yield {'type': 'reasoning', 'content': delta}
                elif kind == 'session.tool.input.started':
                    tool_names[data['id']] = data.get('name', '工具')
                    yield {'type': 'tool_call', 'tool': tool_names[data['id']], 'status': 'running',
                           'part': {'id': data['id']}}
                elif kind == 'session.tool.input.ended':
                    yield {'type': 'tool_call', 'tool': tool_names.get(data['id'], '工具'), 'status': 'running',
                           'part': {'id': data['id'], 'input': data.get('text', '')}}
                elif kind in ('session.tool.success', 'session.tool.failed'):
                    yield {'type': 'tool_call', 'tool': tool_names.get(data['id'], '工具'),
                           'status': 'completed' if kind.endswith('success') else 'failed',
                           'part': {'id': data['id'], 'output': self._tool_output_for_ui(data.get('content')), 'error': data.get('error')}}
                elif kind == 'form.created':
                    yield {'type': 'form', 'form': {**data['form'], 'state': {'status': 'pending'}}}
                elif kind in ('form.replied', 'form.cancelled'):
                    yield {'type': 'form', 'form': {'id': data['id'], 'state': {
                        'status': 'answered' if kind == 'form.replied' else 'cancelled',
                        **({'answer': data['answer']} if kind == 'form.replied' else {}),
                    }}}
                elif kind == 'session.execution.failed':
                    yield {'type': 'error', 'message': 'Agent 执行失败，请检查模型连接及运行服务日志。'}
                    return
                elif kind == 'permission.asked':
                    self.abort_session(remote_id)
                    yield {'type': 'error', 'message': 'Agent 请求交互确认，已暂停本轮。请在 Agent 控制台处理后继续。'}
                    return
                elif kind in ('session.execution.succeeded', 'session.execution.interrupted'):
                    terminal = True
                    break
            # Recover a missed terminal event from the durable session snapshot, never infer success from timeout.
            info = self._v2_request('GET', base)
            timing = info.get('time') or {}
            if not terminal and (timing.get('busy') or 0) > (timing.get('idle') or 0):
                yield {'type': 'error', 'message': 'Agent 事件连接中断，任务可能仍在执行；请先停止再重试。'}
                return
            if info.get('outcome') == 'failed':
                yield {'type': 'error', 'message': 'Agent 执行失败，请检查运行服务日志。'}
                return
            messages = self._v2_request('GET', base + '/message', params={'type': 'assistant', 'order': 'desc', 'limit': 1})
            if messages and messages[0].get('id') != previous_id:
                text = ''.join(part.get('text', '') for part in messages[0].get('content', []) if part.get('type') == 'text') or text
                reasoning = ''.join(part.get('text', '') for part in messages[0].get('content', []) if part.get('type') == 'reasoning')
                if reasoning and not reasoning_parts:
                    yield {'type': 'reasoning', 'content': reasoning, 'replace': True}
            visible_text, intents = self._extract_agent_ui(text)
            yield {'type': 'message', 'role': 'assistant', 'content': visible_text}
            for intent in intents:
                yield {'type': 'ui_intent', **intent}
            yield {'type': 'done'}
        finally:
            response.close()
            self._audit_runtime_messages(remote_id, previous_id, user_id, scope_key, selected_model_provider_id, (context.get('entities') or {}).get('project_id') or None)

    def _audit_runtime_messages(self, remote_id, previous_id, user_id, scope_key, provider_id, project_id=None):
        if user_id is None:
            return
        from apps.models.audit import record_agent_message
        from apps.agent.models import WorkspaceSession
        from .workspace import scope_session_id
        session_id = scope_session_id(scope_key) if scope_key else None
        row = WorkspaceSession.objects.filter(pk=session_id, user_id=user_id).first() if session_id else None
        messages = self._v2_request('GET', f'/api/session/{remote_id}/message',
                                    params={'type': 'assistant', 'order': 'desc'})
        for message in messages:
            if message.get('id') == previous_id:
                break
            record_agent_message(message, user_id=user_id, session_id=remote_id,
                                 project_id=row.project_id if row else project_id, provider_id=provider_id)

    @staticmethod
    def _tool_output_for_ui(content):
        if isinstance(content, list):
            return [AgentGateway._tool_output_for_ui(item) for item in content]
        if isinstance(content, dict):
            return {key: AgentGateway._tool_output_for_ui(value) for key, value in content.items()}
        if isinstance(content, str) and content.startswith('data:') and ';base64,' in content[:100]:
            return '[图片或文件内容已省略，请在工件区查看]'
        return content

    def _iter_sse_events(self, response):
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

    def fetch_assistant_text(self, client, remote_session_id, assistant_message_id=None):
        response = client.get(
            f'{self.server_base_url}/session/{remote_session_id}/message',
            params={**self._query_params(), 'limit': 8},
            timeout=20,
        )
        response.raise_for_status()
        messages = response.json() or []

        target = None
        if assistant_message_id:
            for item in messages:
                info = item.get('info') or {}
                if info.get('id') == assistant_message_id:
                    target = item
                    break

        if not target:
            for item in reversed(messages):
                info = item.get('info') or {}
                if info.get('role') == 'assistant':
                    target = item
                    break

        if not target:
            return ''

        text_parts = []
        for part in target.get('parts') or []:
            if part.get('type') == 'text':
                text_parts.append(part.get('text') or '')

        return ''.join(text_parts).strip()

    def _extract_error_message(self, error):
        if not error:
            return 'Agent 服务处理失败'
        data = error.get('data') or {}
        return data.get('message') or error.get('message') or error.get('name') or 'Agent 服务处理失败'

    def _extract_agent_ui(self, text):
        content = (text or '').strip()
        ui_intents = []
        match = AGENT_UI_BLOCK_RE.search(content)
        if not match:
            return content, ui_intents

        raw_json = match.group(1)
        visible_text = AGENT_UI_BLOCK_RE.sub('', content).strip()
        try:
            payload = json.loads(raw_json)
            ui_intents = payload.get('ui_intents') or []
        except json.JSONDecodeError:
            return content, []

        normalized = []
        for index, item in enumerate(ui_intents):
            if not isinstance(item, dict):
                continue
            normalized.append({
                'action_id': item.get('action_id') or f'ui_{index + 1}',
                'intent': item.get('intent') or '',
                'label': item.get('label') or item.get('intent') or '执行动作',
                'description': item.get('description') or '',
                'params': item.get('params') or {},
                'requires_confirmation': bool(item.get('requires_confirmation', False)),
            })
        return visible_text, normalized[:3]

    def _safe_tool_part(self, part):
        safe = {}
        for key in ['id', 'tool', 'state', 'status', 'input', 'output', 'error']:
            if key in part:
                safe[key] = part.get(key)
        return safe

    def _safe_reasoning_part(self, part):
        safe = {}
        for key in ['id', 'type', 'text', 'state', 'status']:
            if key in part:
                safe[key] = part.get(key)
        return safe

    def _extract_agent_artifacts(self, text):
        content = (text or '').strip()
        artifacts = []
        match = AGENT_ARTIFACTS_BLOCK_RE.search(content)
        if not match:
            return content, artifacts

        raw_json = match.group(1)
        visible_text = AGENT_ARTIFACTS_BLOCK_RE.sub('', content).strip()
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            return content, []

        for index, item in enumerate(payload.get('artifacts') or []):
            if not isinstance(item, dict):
                continue
            artifacts.append({
                'id': item.get('id') or f'artifact_{index + 1}',
                'type': item.get('type') or 'json',
                'title': item.get('title') or 'Agent 产物',
                'url': item.get('url') or '',
                'data': item.get('data'),
                'metadata': item.get('metadata') or {},
                'artifact_url': item.get('artifact_url') or '',
            })
        return visible_text, artifacts[:12]
