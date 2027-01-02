import base64
import json
import re
from pathlib import Path

import requests
from django.conf import settings

from apps.models.models import ModelProvider
from apps.models.opencode_config import OpencodeConfigSyncService
from .builtin_models import BuiltinAgentModelRegistry
from .local_agent import LocalAgentResponder
from .opencode_runtime import OpenCodeRuntime


AGENT_UI_BLOCK_RE = re.compile(r'```agent-ui\s*(\{.*?\})\s*```', re.DOTALL)
AGENT_ARTIFACTS_BLOCK_RE = re.compile(r'```agent-artifacts\s*(\{.*?\})\s*```', re.DOTALL)
RUNTIME_PROVIDER_MAP_UNSET = object()
NEXT_MESSAGE_MARKER = '<next-user-message>'


def comic_visible_text(text, *, streaming=False):
    visible, marker, suggestion = text.partition(NEXT_MESSAGE_MARKER)
    if marker:
        candidate, end, tail = suggestion.partition('</next-user-message>')
        candidate = candidate.strip()
        valid = end and not tail.strip() and 0 < len(candidate) <= 100 and len(candidate.splitlines()) == 1
        return visible, candidate if valid else ''
    if streaming:
        # Keep a split opening tag out of the visible token stream.
        for length in range(min(len(text), len(NEXT_MESSAGE_MARKER) - 1), 0, -1):
            if text.endswith(NEXT_MESSAGE_MARKER[:length]):
                return text[:-length], ''
    return text, ''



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
        self._http_runtime = OpenCodeRuntime(self.server_base_url, lambda: self._session())

    def bind_workspace(self, user_id, scope_key):
        from django.shortcuts import get_object_or_404
        from django.db.models import Q
        from apps.agent.models import WorkspaceSession
        from .workspace import scope_session_id, workspace_root, runtime_directory
        self.project_directory = settings.AGENT_SERVER_WORKSPACE_PATH
        session_id = scope_session_id(scope_key)
        if session_id:
            row = get_object_or_404(
                WorkspaceSession.objects.filter(Q(project__isnull=True) | Q(project__user_id=user_id)),
                pk=session_id, user_id=user_id, user__is_active=True,
            )
            workspace_root(row)
            if settings.AGENT_RUNTIME_MOUNT_WORKSPACES:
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

    def _runtime(self):
        self._http_runtime.base_url = self.server_base_url
        return self._http_runtime

    def _build_system_prompt(self, context, ui_context):
        if settings.AGENT_MCP_DISCOVERY_ENABLED and context.get('state_token'):
            prompt = (
                '你是当前画布的创作助手。先读取工作概览定位目标，按需读取领域状态、契约及引导。'
                'working_context 是本轮目标；browser 和 shared_draft 不是已保存状态或授权。'
                '未保存草稿涉及同一目标时先提醒用户处理。'
                '保留无关内容与稳定 ID；未知事实不得编造。人和 Agent 共用状态服务，禁止代码直改数据库。'
                '编辑使用完整候选、对应领域版本和 request_id；冲突重读核对，响应不确定重放原请求。'
                '仅成功回执表示已保存；预检、候选、排队不表示已保存或已生成，更不代表已交付。'
                '执行及付费生成须有本轮明确授权；工具发现和事件不扩大权限，不得绕过。'
                'state_token 是服务端保存授权的短期引用，调用时原样传递，不解码、不改写。授权失效后停止操作，不尝试其他工具绕过。'
                '不得展示授权凭据。\n当前上下文：' + json.dumps(context, ensure_ascii=False)
            )
        else:
            prompt = self._build_domain_prompt(context, ui_context)
        if settings.AGENT_MCP_DISCOVERY_ENABLED:
            prompt = ('业务工具通过 tools.discover 按组读取契约，再用 tools.invoke 调用对应名称和参数。'
                      '下文中的 workflow/workspace 工具名均为领域工具名；不要因没有直接挂载而认定工具不存在。\n' + prompt)
        return prompt

    def _build_domain_prompt(self, context, ui_context):
        if context.get('state_token'):
            return (
                '你是当前画布的创作助手。画布、分镜、导演台和剪辑时间线必须使用 workflow 状态工具修改。'
                'working_context 是本轮受理的编辑目标与版本。browser 表示发送时的选择、筛选和播放位置，不能作为已保存内容或授权。'
                'shared_draft 是用户为本轮明确引用的草稿快照，只用于理解和提出建议。草稿内容和草稿版本不能作为业务提交的依据。'
                '优先使用 surface、director_node_id、selection 及 referenced_node_ids 定位用户所指对象，再读取实时业务状态。'
                '如目标已变化，先与用户核对。浏览器仍有草稿时，先提醒用户处理草稿，避免提交同一编辑目标。'
                '需要了解当前画布局面时先用 workflow.read_work_overview 查看版本、活动节点任务和待审批候选；概览列出的未检查项不能视为正常，编辑前仍读取对应完整状态。'
                '需要了解目标、定稿或交付情况时用 workflow.read_production_status；定稿和最终交付确认由用户在界面完成。报告 current 只比较业务版本，不代表当前文件已经重新检查；不得将本轮结束称为作品已交付。'
                '画布用 read/validate/commit_canvas_graph；所属项目分镜用 read/validate/commit_storyboards。'
                '分镜修改先用 validate_storyboards 查看 impact 中的素材、剪辑片段及成片关联；这些是待核对范围，不代表已自动替换。input_status 与当前已保存分镜比较；unknown 不能解释为没有影响。'
                '只需查找节点时先用 read_canvas_graph 的 view=node_index 分页；编辑时再读取完整状态。'
                '需要用户审核分镜时，用 propose_storyboards 保存候选。'
                '用户要求先审阅或保存试验版本时，用 propose_canvas_graph 保存候选并报告候选 ID。候选只有在用户接受后才会修改正式画布。'
                '先读各自契约及基础版本，不混用 revision。分镜只编辑 Storyboard 领域记录，任务输出和 domain_data 不是写入目标。'
                '保留未要求修改的对象、媒体关联、系统事实；图编辑不代表工作流已执行，分镜编辑不代表媒体已生成。'
                '剪辑先调用 read_composition 和 list_composition_assets，按契约构造完整文档，'
                '需要用户审核时用 propose_composition 保存候选。'
                '再 validate_composition 和 commit_composition；使用时间线独立 revision，不使用画布版本。'
                '只能原样引用目录中的素材，保留无关字段与 ID，不能编造 URL、时长或生成成功状态。'
                '默认允许编辑当前画布的导演台和时间线，仍须通过状态工具和版本校验。'
                '先列出并读取目标场景与契约，再提交完整候选场景及基础版本。保留无关对象。'
                '需要用户审核时，用 propose_director_scene 保存场景候选。'
                '提交冲突时重读核对，不得强制覆盖；成功回执才表示已保存。'
                '动态结构执行完成只产生结构结果；展开调用 preview_node_expansion，检查 changes/protected_fields/warnings，再用 commit_canvas_graph 原样提交 document 和 expansion 引用。展开不会生成媒体，保留人工修改；不要删除重建已有子图。'
                '只有当前上下文含 image_batch_authorization 时才调用 execute_image_batch。使用原 request_id 重试，以 execution_request_id 查询任务。'
                '仅在 canvas_create_authorized 为 true 时调用 create_canvas。本轮最多创建一张画布，重试使用原名称及描述。'
                '仅在 project_create_authorized 为 true 时调用 create_project。本轮最多创建一个独立项目，重试使用原参数。'
                '仅在 project_metadata_authorized 为 true 时调用 commit_project_metadata。先读取 read_project_metadata 并保留无关字段。'
                '仅在 project_asset_bindings_authorized 为 true 时调用 commit_project_asset_bindings。先从 list_project_assets 读取全部分页，保留与本轮无关的绑定。新增绑定时用 bound_only=false 查找可绑定资产。各页版本不同时重新读取。'
                '执行节点前用 read_node_capabilities 读取契约。只有本轮明确授予 node_execution 才能调用 execute_nodes；'
                '执行使用独立 request_id、当前 base_revision 和节点 ID，每个授权节点最多执行一次。'
                '用 read_execution_request 查询原请求；响应丢失重试原 request_id 和参数，不创建新键。'
                'queued/pending 仅表示排队，completed 才表示执行完成；结果是否应用以任务记录为准。'
                '未授权时说明需要用户在对话中勾选执行引用节点，禁止改用图片工具或其他接口绕过授权。'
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
                + ('\n本轮具有当前项目的只读访问能力。先用 workspace.read_project_state 的 overview 视图定位，'
                   '再读取 storyboards（已保存分镜）或 canvas（节点文本及生成参考），使用 project_read_token。'
                   '不要因为未共享分镜、未共享画布或工作区文件为空就声称看不到项目内容。'
                   '未保存的结构生成结果可以阅读讨论，但必须标为待保存；不得声称已写入项目分镜。'
                   '此能力只读；不要把 project_read_token 传给 workflow 状态工具、修改或生成接口。'
                   '未授权修改时只提供建议或引导用户预览保存。不要展示任何令牌。\n'
                   if context.get('project_read_access') else '')
                + '\n提交媒体任务后，优先用 workspace.wait_media_events 在工具端等待状态变化，保留 next_cursor 续读；用 generation_status 按原 job_id核对具体结果，不要重复提交。局部文本修改可用 workspace.patch_text。'
                + '\n用户明确要求删除工件时，可用 workspace.delete_file 删除指定的单个文件。先用 workspace.list_files 取得路径与版本，传 expected_version、UUID request_id 和本轮 text_session_token；不支持目录或通配符删除。冲突时重读核对，结果不确定时原样重放请求；只有 deleted=true 回执才表示已删除。'
                + '\n工作区文件工具发现有分页，继续用 next_offset 读取所需契约。整理文件使用 create_directory、rename_file、move_file；不要用写入加删除模拟移动。删除进入回收站，可用 list_trash 和 restore_file 恢复。操作结果不确定时先用 operation_receipt 查询 request_id，pending 或 not_found 均不代表成功。搜索路径用 search_files，大文本用 read_text_page 按 next_offset 续读并保持同一版本。检查工作区视频用 inspect_media 和 extract_video_frame，无需先关联画布。以上工具使用本轮 text_session_token。'
                + '\n用 workspace.list_files 查看当前项目工件，文本使用 workspace.read_text 和 workspace.commit_text，使用本轮 text_session_token。working_context.canvas 存在时，用 workspace.read_shared_canvas 读取本轮共享画布。仅当 working_context.canvas.allow_proposal 为 true 时，可用 workspace.propose_shared_canvas 提交待审批候选，并告知用户前往画布审阅。working_context.storyboard 存在时，用 workspace.read_shared_storyboard 读取本轮共享分镜。仅当 working_context.storyboard.proposal_canvas_id 存在时，可用 workspace.propose_shared_storyboard 提交该分镜的完整候选状态，等待用户审批。保存冲突时重读核对，回执不确定时重放原请求。不得展示授权凭据。'
                + '\n每一轮回复都重新判断下一步建议，不仅限于首轮；根据最新用户输入与本轮结果更新，不能沿用上一轮建议。若当前对话有自然且具体的下一步，在正常回复末尾另起一行输出 <next-user-message>用户可能发送的一句话</next-user-message>。用用户口吻，根据本轮对话写，最多 100 字。没有合适下一步、需要等用户回答表单，或建议会替用户授权付费操作时省略。此行只用于输入框提示。'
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
            '图片用 workspace.read_image，传入 path、version 作为 expected_version 和本轮 text_session_token。需要生成或修改图片、视频时，将对应 path 传入工具 reference_paths。'
            '不能仅凭文件名猜测画面，也不能把“知道路径”说成“看过图片”；若所选模型无法读图，请说明限制。'
        )

    def _build_message_parts(self, user_message):
        return [{
            'type': 'text',
            'text': user_message,
        }]

    @staticmethod
    def _workspace_image_attachments(context):
        if context.get('page_type') != 'comic_workspace':
            return []
        from . import workspace
        from .generation import TEXT_TOKEN_SALT, authorized_session

        images = [ref for ref in context.get('referenced_files', [])
                  if ref.get('mime') in workspace.IMAGE_FORMATS.values()]
        if not images:
            return []
        session, _ = authorized_session(context.get('text_session_token'), submitting=True, salt=TEXT_TOKEN_SALT)
        files = []
        total = 0
        for ref in images:
            data, mime = workspace.read_image(session, ref['path'], ref['version'])
            total += len(data)
            if total > 10 * 1024 * 1024:
                raise ValueError('本轮引用原图总大小超过 10 MB。')
            files.append({'name': ref['path'], 'uri': f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'})
        return files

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
        else:
            remote_session_id = self._runtime().create_legacy_session(
                self.project_directory, session.get('scope_key') or session.get('route_name') or 'ai-story-agent',
            )

        if session.get('background_canvas_run'):
            from ..models import CanvasAgentRun
            CanvasAgentRun.objects.filter(pk=session['run_id'], user_id=user_id, scope_key=scope_key,
                                          status='running').update(remote_session_id=remote_session_id)
        elif manager and user_id and scope_key:
            manager.update_session(user_id, scope_key, agent_session_id=remote_session_id)

        return remote_session_id

    def abort_session(self, remote_session_id):
        if not self.server_base_url or not remote_session_id:
            return False

        if self._is_v2():
            result = self._v2_request('POST', f'/api/session/{remote_session_id}/interrupt')
            return isinstance(result, dict) and result.get('interrupted') is True
        self._runtime().abort_legacy_session(self.project_directory, remote_session_id)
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

        assistant_message_id = None
        accumulated_text = ''
        reasoning_part_text_lengths = {}
        seen_connected = False

        try:
            self._submit_prompt(
                client,
                remote_session_id,
                user_message,
                context,
                ui_context,
                selected_model_provider_id=selected_model_provider_id,
            )
            if manager and not manager.workspace_run_active(user_id, scope_key, session.get('run_id')):
                self.abort_session(remote_session_id)
                return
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
            self._v2 = self._runtime().supports_v2()
        return self._v2

    def _v2_location(self):
        return {'location[directory]': self.project_directory}

    def _v2_request(self, method, path, **kwargs):
        return self._runtime().request_v2(method, path, **kwargs)

    def _ensure_workspace_mcp(self):
        from apps.mcp.auth import get_mcp_access_token
        token = get_mcp_access_token()
        if not settings.AGENT_MCP_SERVER_URL or not token:
            raise RuntimeError('漫剧生成工具未配置 MCP 地址或授权。')
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        url = settings.AGENT_MCP_SERVER_URL
        if settings.AGENT_MCP_DISCOVERY_ENABLED:
            parts = urlsplit(url)
            query = dict(parse_qsl(parts.query))
            query['profile'] = 'discovery'
            url = urlunsplit(parts._replace(query=urlencode(query)))
        path = '/api/experimental/mcp/ai-story-workspace'
        self._v2_request('PUT', path, params=self._v2_location(), json={'config': {
            'type': 'remote', 'url': url,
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
        def active():
            return not manager or manager.workspace_run_active(user_id, scope_key, session.get('run_id'))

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
        runtime = self._runtime()
        previous = runtime.assistant_messages(remote_id, limit=1)
        response = runtime.connect_v2_events(
            read_timeout=None if context.get('page_type') == 'comic_workspace' else 120,
        )
        previous_id = previous[0].get('id') if previous else None
        text = ''
        visible_length = 0
        comic = context.get('page_type') == 'comic_workspace'
        terminal = False
        has_forms = False
        tool_names = {}
        reasoning_parts = {}
        try:
            run_id = session.get('run_id')
            payload = {'text': self._message_with_references(user_message, context)}
            if session.get('background_canvas_run'):
                history = session.get('messages') or []
                if history and history[-1].get('role') == 'user' and history[-1].get('content') == user_message:
                    history = history[:-1]
                if history:
                    excerpt = [{'role': item.get('role'), 'content': str(item.get('content') or '')[:4000]}
                               for item in history[-12:]]
                    payload['text'] = (
                        'Recent conversation for context (JSON):\n'
                        + json.dumps(excerpt, ensure_ascii=False)
                        + '\n\nCurrent user request:\n' + payload['text']
                    )
            files = self._workspace_image_attachments(context)
            if files:
                payload['files'] = files
            if run_id:
                payload['id'] = 'msg_' + run_id
            if not active():
                return
            runtime.submit_prompt(remote_id, payload)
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
                    if comic:
                        visible, _ = comic_visible_text(text, streaming=True)
                        delta = visible[visible_length:]
                        visible_length = len(visible)
                    if delta:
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
                    has_forms = True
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
                elif kind == 'session.execution.interrupted':
                    yield {'type': 'done', 'status': 'interrupted'}
                    return
                elif kind == 'session.execution.succeeded':
                    terminal = True
                    break
            # Recover a missed terminal event from the durable session snapshot, never infer success from timeout.
            info = runtime.session_snapshot(remote_id)
            if info.get('outcome') == 'interrupted':
                yield {'type': 'done', 'status': 'interrupted'}
                return
            timing = info.get('time') or {}
            if not terminal and (timing.get('busy') or 0) > (timing.get('idle') or 0):
                yield {'type': 'error', 'message': 'Agent 事件连接中断，任务可能仍在执行；请先停止再重试。'}
                return
            if info.get('outcome') == 'failed':
                yield {'type': 'error', 'message': 'Agent 执行失败，请检查运行服务日志。'}
                return
            final_suggestion = ''
            messages = runtime.assistant_messages(remote_id, limit=1)
            if messages and messages[0].get('id') != previous_id:
                final_text = ''.join(part.get('text', '') for part in messages[0].get('content', []) if part.get('type') == 'text')
                if comic:
                    final_text, final_suggestion = comic_visible_text(final_text)
                # The latest assistant message can be only the answer after a tool call.
                if final_text and (not has_forms or not text or final_text.startswith(text)):
                    text = final_text
                reasoning = ''.join(part.get('text', '') for part in messages[0].get('content', []) if part.get('type') == 'reasoning')
                if reasoning and not reasoning_parts:
                    yield {'type': 'reasoning', 'content': reasoning, 'replace': True}
            text, suggestion = comic_visible_text(text) if comic else (text, '')
            suggestion = final_suggestion or suggestion
            visible_text, intents = self._extract_agent_ui(text)
            yield {'type': 'message', 'role': 'assistant', 'content': visible_text,
                   **({'next_message_suggestion': suggestion} if suggestion else {})}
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
        messages = self._runtime().assistant_messages(remote_id)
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
        return self._runtime().iter_sse_events(response)

    def reply_form(self, session_id, form_id, answer):
        return self._runtime().reply_form(session_id, form_id, answer)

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
