"""Read-only project state for an explicitly scoped comic workspace run."""
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import APIException

from apps.mcp.errors import MCPToolError
from apps.projects.storyboard_state import read_storyboards
from apps.workflows.graph_state import read_graph
from apps.workflows.models import WorkflowCanvas
from apps.workflows.state_service import json_snapshot, owned_canvas
from .generation import authorized_session

PROJECT_READ_SALT = 'comic-project-read-v1'


def project_read_token(session, run_id):
    return signing.dumps({'session_id': str(session.pk), 'user_id': session.user_id,
                          'project_id': str(session.project_id), 'run_id': run_id}, salt=PROJECT_READ_SALT)


def read_project_state(arguments):
    session, claims = authorized_session(arguments.get('session_token'), submitting=True, salt=PROJECT_READ_SALT)
    context = (((session.payload.get('run') or {}).get('request') or {}).get('working_context') or {})
    if (context.get('project_read') is not True or str(session.project_id) != claims.get('project_id')
            or context.get('project_id') != claims.get('project_id')):
        raise MCPToolError('本轮未授权读取当前项目，请从漫剧工作室重新发送。')
    view = arguments.get('view', 'overview')
    try:
        if view == 'storyboards':
            return read_storyboards(session.user, session.project_id)
        if view == 'canvas':
            with transaction.atomic():
                canvas = owned_canvas(session.user, arguments.get('canvas_id'))
                if canvas.project_id != session.project_id:
                    raise MCPToolError('画布不属于当前漫剧项目。')
                state = read_graph(session.user, canvas.pk)
                # Read editable state and generation facts separately. The latter
                # are useful references, never another editable storyboard copy.
                results = json_snapshot(list(canvas.nodes.exclude(latest_output={}).values(
                    'id', 'node_type', 'title', 'status', 'latest_output',
                )))
                return {**state, 'generation_results': results,
                        'rules': ['generation_results 是生成参考，未确认保存的分镜不是项目分镜。',
                                  '本接口只读，不授予编辑、执行节点或生成媒体的权限。']}
        if view != 'overview':
            raise MCPToolError('读取视图必须是 overview、storyboards 或 canvas。')
        state = read_storyboards(session.user, session.project_id)
        canvases = WorkflowCanvas.objects.filter(project=session.project, project__user=session.user,
                                                 created_by=session.user).order_by('id')
        return {'schema_version': 1, 'project': {'id': str(session.project_id), 'name': session.project.name},
                'storyboards': {'count': len(state['document']['storyboards']), 'revision': state['revision']},
                'canvases': json_snapshot(list(canvases.values('id', 'name', 'edit_revision'))),
                'rules': ['用 storyboards 视图读取已保存分镜；用 canvas 视图读取节点文本和生成参考。',
                          '不需要用户每轮手动共享当前项目的已保存内容；无分镜时先检查画布生成结果。',
                          '读取权限不包含修改、执行、付费生成或访问其他项目。']}
    except (APIException, Http404, DjangoValidationError, ValueError, TypeError) as exc:
        raise MCPToolError('当前项目内容不可访问，请确认项目仍属于当前用户并重新发送。') from exc
