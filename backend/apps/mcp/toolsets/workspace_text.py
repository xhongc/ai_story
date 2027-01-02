from contextlib import contextmanager
from uuid import UUID

from django.db import transaction
from rest_framework.exceptions import APIException

from apps.agent.models import WorkspaceSession
from apps.agent.services import workspace
from apps.agent.services.generation import TEXT_TOKEN_SALT, authorized_session
from apps.agent.services.project_context import read_project_state
from apps.mcp.errors import MCPToolError
from apps.mcp.utils.presenters import ToolImage


def handle(arguments, *, write=False, patch=False):
    def check_authorization():
        return authorized_session(arguments.get('session_token'), submitting=True, salt=TEXT_TOKEN_SALT)

    session, _ = check_authorization()

    @contextmanager
    def guard_replacement():
        with transaction.atomic():
            locked = WorkspaceSession.objects.select_for_update().filter(pk=session.pk).first()
            if locked is None:
                raise MCPToolError('会话已删除，不能继续提交。')
            check_authorization()
            yield

    path = arguments.get('path')
    try:
        if patch:
            if set(arguments) != {'session_token', 'path', 'edits', 'expected_version', 'request_id'}:
                from rest_framework.exceptions import ValidationError
                raise ValidationError('局部编辑字段无效。')
            return workspace.patch_text(
                session, path, arguments.get('edits'), arguments.get('expected_version'), arguments.get('request_id'),
                check_authorization=check_authorization, replacement_guard=guard_replacement,
            )
        if write:
            content = arguments.get('content')
            version = arguments.get('expected_version')
            return workspace.commit_text(
                session, path, content, version, arguments.get('request_id'),
                check_authorization=check_authorization,
                replacement_guard=guard_replacement,
            )
        handle, version = workspace.open_file(session, path)
        with handle:
            data = handle.read(workspace.TEXT_LIMIT + 1)
        if len(data) > workspace.TEXT_LIMIT or b'\x00' in data:
            raise MCPToolError('文件超出文本读取范围。')
        return {'path': path, 'version': version, 'content': data.decode('utf-8')}
    except APIException as exc:
        raise MCPToolError(str(exc.detail)) from exc
    except (OSError, UnicodeError) as exc:
        raise MCPToolError('工作区文本无法读取或提交。') from exc


BASE = {'session_token': {'type': 'string', 'description': '当前轮的 text_session_token。'},
        'path': {'type': 'string'}}


def list_files(arguments):
    session, _ = authorized_session(arguments.get('session_token'), submitting=True, salt=TEXT_TOKEN_SALT)
    try:
        if 'directory' in arguments:
            return workspace.list_directory_page(
                session, arguments['directory'], after=arguments.get('after', ''),
                directory_version=arguments.get('directory_version'),
            )
        return {'entries': workspace.list_entries(session)}
    except APIException as exc:
        raise MCPToolError(str(exc.detail)) from exc


def read_image(arguments):
    session, _ = authorized_session(arguments.get('session_token'), submitting=True, salt=TEXT_TOKEN_SALT)
    path = arguments.get('path')
    expected = arguments.get('expected_version')
    try:
        data, mime = workspace.read_image(session, path, expected)
        return ToolImage(data, mime, {'path': path, 'version': expected})
    except APIException as exc:
        raise MCPToolError(str(exc.detail)) from exc
    except OSError as exc:
        raise MCPToolError('无法读取有效的工作区图片。') from exc


def delete_file(arguments):
    """Delete one explicitly selected file through the shared journaled service."""
    def authorize():
        session, claims = authorized_session(arguments.get('session_token'), submitting=True, salt=TEXT_TOKEN_SALT)
        if claims.get('file_delete_allowed') is not True:
            raise MCPToolError('本轮授权不包含删除文件，请从新的创作请求取得文件授权。')
        return session

    session = authorize()

    @contextmanager
    def deletion_guard():
        with transaction.atomic():
            if not WorkspaceSession.objects.select_for_update().filter(pk=session.pk).first():
                raise MCPToolError('会话已删除，不能继续删除文件。')
            authorize()
            yield

    try:
        from rest_framework.exceptions import ValidationError
        if set(arguments) != {'session_token', 'path', 'expected_version', 'request_id'}:
            raise ValidationError('删除文件必须提供路径、版本和请求 ID，不能传入其他字段。')
        if not isinstance(arguments['expected_version'], str) or not arguments['expected_version']:
            raise ValidationError('删除前请先读取文件清单，提供当前文件版本。')
        if not isinstance(arguments['request_id'], str):
            raise ValidationError('request_id 必须是 UUID。')
        try:
            UUID(arguments['request_id'])
        except ValueError as exc:
            raise ValidationError('request_id 必须是 UUID。') from exc
        return workspace.delete_entry(session, arguments['path'], arguments['expected_version'],
            arguments['request_id'], files_only=True,
            check_authorization=authorize, replacement_guard=deletion_guard)
    except APIException as exc:
        raise MCPToolError(str(exc.detail)) from exc
    except OSError as exc:
        raise MCPToolError('工作区文件无法删除，请核对原请求和文件状态。') from exc


EDIT = {**BASE, 'content': {'type': 'string'}, 'expected_version': {'type': 'string'},
        'request_id': {'type': 'string', 'format': 'uuid'}}


def shared_target(arguments, key, missing_message):
    session, claims = authorized_session(arguments.get('session_token'), submitting=True, salt=TEXT_TOKEN_SALT)
    run = session.payload.get('run') or {}
    target = ((run.get('request') or {}).get('working_context') or {}).get(key)
    if run.get('id') != claims['run_id'] or not target:
        raise MCPToolError(missing_message)
    return session, target


def read_shared_canvas(arguments):
    from apps.workflows.graph_state import read_graph
    from apps.workflows.state_service import owned_canvas

    session, target = shared_target(arguments, 'canvas', '本轮未共享画布。')
    try:
        canvas = owned_canvas(session.user, target['id'])
        if canvas.project_id != session.project_id:
            raise MCPToolError('当前项目中未找到该画布。')
        state = read_graph(session.user, canvas.pk)
    except APIException as exc:
        raise MCPToolError('共享画布不可访问。') from exc
    if state['revision'] != target['base_revision']:
        raise MCPToolError('画布版本已变化，请重新选择并发送。')
    return {key: state[key] for key in ('canvas_id', 'revision', 'schema_version', 'document')}


def read_shared_storyboard(arguments):
    from apps.projects.storyboard_state import read_storyboards

    session, target = shared_target(arguments, 'storyboard', '本轮未共享分镜。')
    try:
        current = read_storyboards(session.user, session.project_id)
    except APIException as exc:
        raise MCPToolError('当前项目不可访问。') from exc
    if current['revision'] != target['base_revision']:
        raise MCPToolError('分镜版本已变化，请重新选择并发送。')
    for item in current['document']['storyboards']:
        if item['id'] == target['id']:
            return {'revision': current['revision'], 'storyboard': item}
    raise MCPToolError('共享的分镜已不存在。')


def locked_shared_target(arguments, key, missing_message):
    session, _ = shared_target(arguments, key, missing_message)
    if not WorkspaceSession.objects.select_for_update().filter(pk=session.pk).first():
        raise MCPToolError('当前会话不可访问。')
    return shared_target(arguments, key, missing_message)


@transaction.atomic
def propose_shared_storyboard(arguments):
    from apps.projects.storyboard_state import read_storyboards
    from apps.workflows.graph_proposals import propose_graph
    from apps.workflows.models import WorkflowGraphProposal
    from apps.workflows.state_auth import prepare_graph_access
    from apps.workflows.state_service import owned_canvas

    session, target = locked_shared_target(arguments, 'storyboard', '本轮未共享分镜。')
    if not target.get('proposal_canvas_id'):
        raise MCPToolError('本轮未授权提交分镜候选。')
    candidate = arguments.get('storyboard')
    if not isinstance(candidate, dict) or candidate.get('id') != target['id']:
        raise MCPToolError('候选只能修改本轮共享的分镜。')
    try:
        proposal_id = UUID(str(arguments.get('proposal_id')))
        canvas = owned_canvas(session.user, target['proposal_canvas_id'])
        if canvas.project_id != session.project_id:
            raise MCPToolError('当前项目中未找到审批画布。')
        prepare_graph_access(session.user, canvas.pk)
        existing = WorkflowGraphProposal.objects.filter(pk=proposal_id, canvas=canvas, surface='storyboard').first()
        if existing:
            document = existing.document
        else:
            current = read_storyboards(session.user, session.project_id)
            if current['revision'] != target['base_revision']:
                raise MCPToolError('分镜版本已变化，请重新选择并发送。')
            document = current['document']
        rows = document['storyboards']
        if not any(row['id'] == target['id'] for row in rows):
            raise MCPToolError('共享的分镜已不存在。')
        if existing and set(existing.changes.get('storyboards', {})) != {target['id']}:
            raise MCPToolError('候选 ID 已被使用。')
        return propose_graph(session.user, canvas.pk, proposal_id, {
            'schema_version': 1, 'base_revision': target['base_revision'],
            'document': {'storyboards': [candidate if row['id'] == target['id'] else row for row in rows]},
        }, surface='storyboard', agent=True)
    except (APIException, ValueError) as exc:
        raise MCPToolError(str(exc)) from exc


@transaction.atomic
def propose_shared_canvas(arguments):
    from apps.workflows.graph_proposals import propose_graph
    from apps.workflows.state_auth import prepare_graph_access
    from apps.workflows.state_service import owned_canvas

    session, target = locked_shared_target(arguments, 'canvas', '本轮未共享画布。')
    if target.get('allow_proposal') is not True:
        raise MCPToolError('本轮未授权提交画布候选。')
    try:
        canvas = owned_canvas(session.user, target['id'])
        if canvas.project_id != session.project_id:
            raise MCPToolError('当前项目中未找到该画布。')
        prepare_graph_access(session.user, canvas.pk)
        return propose_graph(session.user, canvas.pk, UUID(str(arguments.get('proposal_id'))), {
            'schema_version': 1, 'base_revision': target['base_revision'],
            'document': arguments.get('document'),
        }, agent=True)
    except (APIException, ValueError) as exc:
        raise MCPToolError(str(exc)) from exc


TOOL_DEFINITIONS = [
    {'name': name, 'description': description,
     'inputSchema': {'type': 'object', 'properties': properties,
                     'required': list(properties), 'additionalProperties': False},
     'handler': lambda arguments, write=write: handle(arguments, write=write)}
    for name, description, properties, write in [
        ('workspace.read_text', '读取工作区文本与版本。', BASE, False),
        ('workspace.commit_text', '按版本提交工作区文本。创建文件时版本为空，重试使用同一请求 ID。', EDIT, True),
    ]
]
TOOL_DEFINITIONS.append({
    'name': 'workspace.delete_file',
    'description': '仅在用户明确要求时将当前授权工作区的单个文件移入回收站，可用 restore_file 恢复。先用 list_files 读取路径和版本；不支持目录或批量删除。冲突先重读核对，响应丢失时原样重试同一 request_id，以 deleted=true 回执为准。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
        'required': ['session_token', 'path', 'expected_version', 'request_id'],
        'properties': {**BASE, 'path': {'type': 'string', 'minLength': 1},
            'expected_version': {'type': 'string', 'minLength': 1},
            'request_id': {'type': 'string', 'format': 'uuid'}}},
    'handler': delete_file,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.propose_shared_storyboard',
    'description': '提交本轮授权分镜的完整候选状态，等待用户审批。',
    'inputSchema': {'type': 'object', 'properties': {
        'session_token': BASE['session_token'], 'proposal_id': {'type': 'string', 'format': 'uuid'},
        'storyboard': {'type': 'object'},
    }, 'required': ['session_token', 'proposal_id', 'storyboard'], 'additionalProperties': False},
    'handler': propose_shared_storyboard,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.propose_shared_canvas',
    'description': '为本轮授权的共享画布提交完整候选图，等待画布用户审批。',
    'inputSchema': {'type': 'object', 'properties': {
        'session_token': BASE['session_token'], 'proposal_id': {'type': 'string', 'format': 'uuid'},
        'document': {'type': 'object'},
    }, 'required': ['session_token', 'proposal_id', 'document'], 'additionalProperties': False},
    'handler': propose_shared_canvas,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.read_shared_canvas',
    'description': '读取用户在本轮漫剧会话明确共享的画布。',
    'inputSchema': {'type': 'object', 'properties': {'session_token': BASE['session_token']},
                    'required': ['session_token'], 'additionalProperties': False},
    'handler': read_shared_canvas,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.read_project_state',
    'description': '只读访问本轮漫剧会话的当前项目。先 overview，再按需读取 storyboards 或 canvas；无需逐轮共享。生成参考与已保存分镜分别返回，不授予修改或生成权限。',
    'inputSchema': {'type': 'object', 'properties': {
        'session_token': {'type': 'string', 'description': '使用本轮 project_read_token，不能使用其他令牌。'},
        'view': {'type': 'string', 'enum': ['overview', 'storyboards', 'canvas']},
        'canvas_id': {'type': 'string', 'format': 'uuid', 'description': 'canvas 视图必填，须为当前项目画布。'},
    }, 'required': ['session_token'], 'additionalProperties': False},
    'handler': read_project_state,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.read_shared_storyboard',
    'description': '读取用户在本轮漫剧会话明确共享的分镜。',
    'inputSchema': {'type': 'object', 'properties': {'session_token': BASE['session_token']},
                    'required': ['session_token'], 'additionalProperties': False},
    'handler': read_shared_storyboard,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.list_files',
    'description': '浏览文件时指定 directory（空字符串为根目录），每页最多 50 项。续页传 next_after 和 directory_version。省略 directory 可读取递归清单。',
    'inputSchema': {'type': 'object', 'properties': {
                        'session_token': BASE['session_token'], 'directory': {'type': 'string'},
                        'after': {'type': 'string'}, 'directory_version': {'type': 'string'},
                    },
                    'required': ['session_token'], 'additionalProperties': False},
    'handler': list_files,
})
TOOL_DEFINITIONS.append({
    'name': 'workspace.read_image',
    'description': '读取授权工作区中指定版本的 PNG、JPEG、GIF 或 WebP 原图。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
                    'properties': {**BASE, 'expected_version': {'type': 'string'}},
                    'required': [*BASE, 'expected_version']},
    'handler': read_image,
})

TOOL_DEFINITIONS.append({
    'name': 'workspace.patch_text',
    'description': '按唯一文字锚点局部修改现有文本；所有old均匹配读取版本原文，不能重叠。复用版本保护、幂等回执和文件提交服务；冲突重读，响应丢失重放原请求。',
    'inputSchema': {'type': 'object', 'additionalProperties': False,
        'required': ['session_token', 'path', 'expected_version', 'request_id', 'edits'],
        'properties': {**BASE, 'expected_version': {'type': 'string', 'minLength': 1},
            'request_id': {'type': 'string', 'format': 'uuid'},
            'edits': {'type': 'array', 'minItems': 1, 'maxItems': 50, 'items': {
                'type': 'object', 'additionalProperties': False, 'required': ['old', 'new'],
                'properties': {'old': {'type': 'string', 'minLength': 1}, 'new': {'type': 'string'}},
            }}}},
    'handler': lambda arguments: handle(arguments, patch=True),
})


# File tools share the same scoped session and versioned business services as the UI.
def file_operation(arguments, operation):
    import os
    from rest_framework.exceptions import ValidationError
    from apps.agent.services import workspace_operations as operations

    definition = next(tool for tool in TOOL_DEFINITIONS if tool['name'] == 'workspace.' + operation)
    import math
    import re
    schema = definition['inputSchema']
    if (not isinstance(arguments, dict) or set(arguments) - set(schema['properties'])
            or set(schema['required']) - set(arguments)):
        raise MCPToolError('文件工具参数不符合契约。')
    for key, value in arguments.items():
        rule = schema['properties'][key]
        kind = rule['type']
        valid = ((kind == 'string' and isinstance(value, str))
                 or (kind == 'integer' and type(value) is int)
                 or (kind == 'number' and type(value) in (int, float) and math.isfinite(value)))
        if not valid:
            raise MCPToolError('文件工具参数类型无效。')
        if ((isinstance(value, str) and len(value) < rule.get('minLength', 0))
                or ('minimum' in rule and value < rule['minimum'])
                or ('maximum' in rule and value > rule['maximum'])
                or ('enum' in rule and value not in rule['enum'])
                or ('pattern' in rule and re.fullmatch(rule['pattern'], value) is None)):
            raise MCPToolError('文件工具参数超出允许范围。')

    mutating = operation in {'move_file', 'rename_file', 'create_directory', 'restore_file'}

    def authorize():
        session, claims = authorized_session(arguments.get('session_token'), submitting=True, salt=TEXT_TOKEN_SALT)
        if mutating and claims.get('file_organization_allowed') is not True:
            raise MCPToolError('本轮授权不包含文件整理，请从新的创作请求获取授权。')
        return session

    session = authorize()

    @contextmanager
    def guard():
        with transaction.atomic():
            if not WorkspaceSession.objects.select_for_update().filter(pk=session.pk).exists():
                raise MCPToolError('会话已删除。')
            authorize()
            yield

    args = {key: value for key, value in arguments.items() if key != 'session_token'}
    try:
        if operation == 'operation_receipt':
            return operations.operation_receipt(session, **args)
        if operation == 'search_files':
            return operations.search_files(session, **args)
        if operation == 'read_text_page':
            return operations.read_text_page(session, **args)
        if operation == 'list_trash':
            return operations.list_trash(session, **args)
        if operation == 'restore_file':
            return operations.restore_entry(session, **args, check_authorization=authorize, replacement_guard=guard)
        if operation == 'rename_file':
            return workspace.rename_file(session, **args, check_authorization=authorize, replacement_guard=guard)
        if operation == 'move_file':
            return operations.move_file(session, **args, check_authorization=authorize, replacement_guard=guard)
        if operation == 'create_directory':
            return workspace.create_directory(session, **args, check_authorization=authorize, replacement_guard=guard)
        from apps.workflows.media_facts import inspect_media_handle, extract_frame_handle
        handle, revision = workspace.open_file(session, args['path'])
        with handle:
            if revision != args['expected_version']:
                raise workspace.WorkspaceConflict()
            if os.fstat(handle.fileno()).st_size > 500 * 1024 * 1024:
                raise ValidationError('媒体检查仅支持不超过 500 MB 的文件。')
            if operation == 'extract_video_frame':
                data, _ = extract_frame_handle(handle, revision, args['seconds'])
                authorize()
                return ToolImage(data, 'image/png', {'path': args['path'], 'version': revision,
                                                    'seconds': args['seconds']})
            result = inspect_media_handle(handle, revision, args['path'], args['kind'])
            authorize()
            return {'path': args['path'], **result}
    except APIException as exc:
        raise MCPToolError(str(exc.detail)) from exc
    except (OSError, UnicodeError) as exc:
        raise MCPToolError('工作区文件操作失败，请核对文件状态和原请求回执。') from exc


_STRING = {'type': 'string', 'minLength': 1}
_VERSIONED = {**BASE, 'expected_version': _STRING}
_REQUEST = {'type': 'string', 'format': 'uuid', 'pattern': '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'}
for _name, _description, _properties, _required in [
    ('rename_file', '按版本重命名单个文件；响应丢失先查询回执。',
     {**_VERSIONED, 'name': _STRING, 'request_id': _REQUEST}, None),
    ('move_file', '按版本移动单个文件到已有目录，不覆盖目标；先创建需要的目录。',
     {**_VERSIONED, 'destination': _STRING, 'request_id': _REQUEST}, None),
    ('create_directory', '创建一个工作区目录；父目录必须存在。',
     {**BASE, 'request_id': _REQUEST}, None),
    ('operation_receipt', '只读查询当前项目的文件操作回执；pending 不代表已成功，重试须原样使用同一 request_id。',
     {'session_token': BASE['session_token'], 'request_id': _REQUEST}, None),
    ('search_files', '在指定目录递归按路径文字搜索文件，每页 50 项；续页传 next_after。',
     {'session_token': BASE['session_token'], 'query': _STRING, 'directory': {'type': 'string'},
      'after': {'type': 'string'}}, ['session_token', 'query']),
    ('read_text_page', '按字节分段读取指定版本 UTF-8 文本。续读使用返回的 next_offset，版本变化须重读。',
     {**_VERSIONED, 'offset': {'type': 'integer', 'minimum': 0},
      'limit': {'type': 'integer', 'minimum': 4, 'maximum': 65536}}, list(_VERSIONED)),
    ('list_trash', '列出当前工作区可恢复的删除文件，分页使用 next_before。',
     {'session_token': BASE['session_token'], 'before': {'type': 'string', 'pattern': '^[0-9]+$'}}, ['session_token']),
    ('restore_file', '恢复回收站文件或目录；默认原路径，冲突时可指定其他 destination，不覆盖已有文件。',
     {'session_token': BASE['session_token'], 'trash_id': _STRING, 'request_id': _REQUEST,
      'destination': _STRING}, ['session_token', 'trash_id', 'request_id']),
    ('inspect_media', '直接核验工作区本地视频或音频的时长和尺寸，无需关联画布；未知事实明确返回未核验。',
     {**_VERSIONED, 'kind': {'type': 'string', 'enum': ['video', 'audio']}}, None),
    ('extract_video_frame', '直接读取工作区视频指定秒数的画面，返回 PNG；不会生成新媒体或保存文件。',
     {**_VERSIONED, 'seconds': {'type': 'number', 'minimum': 0, 'maximum': 600}}, None),
]:
    TOOL_DEFINITIONS.append({'name': 'workspace.' + _name, 'description': _description,
        'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': _properties,
                        'required': list(_properties) if _required is None else _required},
        'handler': lambda arguments, operation=_name: file_operation(arguments, operation)})
