"""Canvas-scoped timeline state tools, sharing the UI persistence service."""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import Http404
from uuid import UUID
from rest_framework.exceptions import APIException, ValidationError

from apps.mcp.errors import MCPToolError
from apps.workflows.state_auth import authorize
from apps.workflows.state_service import StateConflict
from apps.workflows.state_observability import audit_state_tool
from apps.workflows.composition_service import (
    SCHEMA, composition_assets, read_composition, read_composition_history, save_composition,
    validate_agent_assets, validate_document,
)


@audit_state_tool
def handle(action, arguments):
    try:
        if action in ('inspect_media', 'extract_frame', 'transcribe_media'):
            from apps.mcp.utils.presenters import ToolImage
            from apps.workflows.media_facts import extract_workspace_frame, inspect_workspace_media

            user, canvas = authorize(arguments.get('state_token'), capability='media_sources')
            asset_id = arguments.get('asset_id')
            required = {'state_token', 'asset_id'}
            if action == 'extract_frame':
                required.add('seconds')
            if set(arguments) != required or not isinstance(asset_id, str) or not 1 <= len(asset_id) <= 200:
                raise ValidationError('请提供素材目录中的 asset_id 和该操作所需的参数。')
            if action == 'inspect_media':
                return inspect_workspace_media(user, canvas.pk, asset_id)
            if action == 'transcribe_media':
                from apps.workflows.media_facts import transcribe_workspace_media
                return transcribe_workspace_media(user, canvas.pk, asset_id)
            png, version = extract_workspace_frame(user, canvas.pk, asset_id, arguments['seconds'])
            return ToolImage(png, 'image/png', {'asset_id': asset_id, 'source_version': version,
                                               'requested_seconds': arguments['seconds']})
        if action in ('render', 'render_status'):
            from apps.workflows.composition_render import read_render, submit_render

            def check_authorization():
                return authorize(arguments.get('state_token'), capability='composition_render')

            user, canvas = check_authorization()
            payload = {key: value for key, value in arguments.items() if key != 'state_token'}
            if action == 'render_status':
                if set(payload) != {'render_id'}:
                    raise ValidationError('成片查询字段无效。')
                return read_render(user, canvas.pk, UUID(str(payload['render_id'])))
            return submit_render(user, canvas.pk, payload, check_authorization=check_authorization)
        user, canvas = authorize(arguments.get('state_token'), capability='composition')
        if action == 'history':
            return {'canvas_id': str(canvas.pk), 'changes': read_composition_history(user, canvas.pk)}
        include_project_sources = False
        try:
            authorize(arguments.get('state_token'), capability='media_sources')
            include_project_sources = True
        except ValidationError:
            # Grants issued before source adapters shipped retain their original
            # catalog scope. A fresh execution receives the additional capability.
            pass
        if action == 'read':
            return {**read_composition(user, canvas.id), 'contract': {
                'schema_version': 1, 'document_schema': SCHEMA, 'time_unit': 'seconds',
                'rules': [
                    '提交完整文档，保留未要求修改的字段、ID和素材记录。',
                    '素材必须原样引用 list_composition_assets 的记录。不得编造媒体地址或时长。',
                    'duration 是记录元数据，不是服务端探测结果；未知时长不得声称已经验证。',
                    '每次编辑先读取，以该 revision 提交；不确定重试保持 request_id 和原始请求。',
                    '轨道类型须匹配片段；out-in 至少 0.1 秒；缺失媒体保持 missing。',
                    '创建时间线前确认不存在并使用 base_revision=0；写入不等于渲染或生成完成。',
                ]}}
        if action == 'assets':
            from apps.workflows.media_facts import verified_asset_facts
            assets = composition_assets(canvas, include_project_sources=include_project_sources)
            return {'canvas_id': str(canvas.id), 'assets': assets,
                    'project_sources_enabled': include_project_sources,
                    'verified_metadata': verified_asset_facts(canvas, assets)}
        if arguments.get('schema_version') != 1 or type(arguments.get('schema_version')) is not int:
            raise ValidationError('不支持的剪辑文档版本')
        if action == 'validate':
            state = read_composition(user, canvas.id)
            base = arguments.get('base_revision')
            if type(base) is not int or base != state['revision']:
                raise StateConflict({'code': 'composition_conflict', 'current_revision': state['revision']})
            document = validate_document(arguments.get('document'))
            validate_agent_assets(canvas, document, include_project_sources=include_project_sources)
            return {'valid': True, 'revision': state['revision']}
        payload = {key: arguments.get(key) for key in
                   ('schema_version', 'document', 'base_revision', 'request_id')}
        if action == 'propose':
            from apps.workflows.graph_proposals import propose_graph
            return propose_graph(user, canvas.id, UUID(str(arguments.get('proposal_id'))), payload,
                                 surface='composition', agent=True, include_project_sources=include_project_sources)
        return save_composition(user, canvas.id, payload,
                                creating=payload['base_revision'] == 0, source='agent',
                                include_project_sources=include_project_sources)
    except (APIException, DjangoValidationError, Http404, ValueError, TypeError) as exc:
        raise MCPToolError(str(getattr(exc, 'detail', '剪辑状态请求无效'))) from exc


BASE = {'state_token': {'type': 'string', 'description': '当前执行的短期授权，不展示给用户。'}}
EDIT = {**BASE, 'schema_version': {'type': 'integer', 'enum': [1]},
        'base_revision': {'type': 'integer', 'minimum': 0},
        'document': {'type': 'object', 'description': '遵守 read_composition 返回契约的完整文档。'}}
TOOL_DEFINITIONS = []
for action, name, description, properties in [
    ('read', 'read_composition', '读取当前画布时间线、独立版本及完整契约，编辑前必须读取。', BASE),
    ('history', 'list_composition_history', '读取当前授权画布最近 50 个剪辑版本的摘要。', BASE),
    ('render', 'render_composition', '按已保存的剪辑版本提交后台成片。用 list_layer_assets 获取工作区 ID，重试沿用 request_id。', {
        **BASE, 'request_id': {'type': 'string', 'format': 'uuid'},
        'workspace_id': {'type': 'string', 'format': 'uuid'},
        'base_revision': {'type': 'integer', 'minimum': 0},
        'format': {'type': 'string', 'enum': ['mp4', 'webm']},
        'requirements': {'type': 'object', 'additionalProperties': False, 'properties': {
            'duration_seconds': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 600},
            'width': {'type': 'integer', 'minimum': 1, 'maximum': 8192},
            'height': {'type': 'integer', 'minimum': 1, 'maximum': 8192},
            'require_audio': {'type': 'boolean'},
        }},
    }),
    ('render_status', 'read_composition_render', '查询原成片任务和工作区产物版本。', {
        **BASE, 'render_id': {'type': 'string', 'format': 'uuid'},
    }),
    ('assets', 'list_composition_assets', '读取当前画布可引用的素材快照，不发起生成或媒体下载。', BASE),
    ('inspect_media', 'inspect_composition_media', '核验当前项目工作区素材的格式和时长。', {
        **BASE, 'asset_id': {'type': 'string', 'maxLength': 200},
    }),
    ('transcribe_media', 'transcribe_composition_media', '用本地语音识别转录授权素材的前 60 秒，返回文本和源版本。', {
        **BASE, 'asset_id': {'type': 'string', 'maxLength': 200},
    }),
    ('extract_frame', 'extract_composition_frame', '从授权的工作区视频抽取 PNG 画面，结果包含源素材版本。', {
        **BASE, 'asset_id': {'type': 'string', 'maxLength': 200},
        'seconds': {'type': 'number', 'minimum': 0, 'maximum': 600},
    }),
    ('validate', 'validate_composition', '校验候选时间线、基础版本和素材引用，不写入；提交时仍重新校验。', EDIT),
    ('propose', 'propose_composition', '保存待用户审核的时间线候选。', {**EDIT, 'proposal_id': {'type': 'string', 'format': 'uuid'}}),
    ('commit', 'commit_composition', '原子提交完整时间线，记录历史；冲突重读，不确定重试保持原始请求。',
     {**EDIT, 'request_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}),
]:
    TOOL_DEFINITIONS.append({'name': 'workflow.' + name, 'description': description,
        'inputSchema': {'type': 'object', 'properties': properties,
                        'required': [key for key in properties if key != 'requirements'],
                        'additionalProperties': False},
        'handler': lambda arguments, action=action: handle(action, arguments)})
