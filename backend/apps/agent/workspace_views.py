"""Creation conversations and their private on-disk files."""
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.serializers import UUIDField

from .models import WorkspaceSession
from apps.projects.models import Project
from .services import workspace
from .views import _is_supported_assistant_model, ExpiringAgentAPIView
from apps.models.models import ModelProvider
from .services.model_capabilities import selected_video_capabilities


def choices(value):
    if not isinstance(value, dict):
        raise ValidationError('模型选择格式无效。')
    result = {kind: str(value.get(kind) or '') for kind in ('llm', 'text2image', 'image2video')}
    if not _is_supported_assistant_model(result['llm']):
        raise ValidationError('所选大语言模型不可用。')
    for kind in ('text2image', 'image2video'):
        if result[kind]:
            import uuid
            try:
                uuid.UUID(result[kind])
            except (ValueError, TypeError) as exc:
                raise ValidationError('无效的模型标识。') from exc
        if result[kind] and not ModelProvider.objects.filter(pk=result[kind], provider_type=kind, is_active=True).exists():
            raise ValidationError('所选生成模型不可用。')
    return result



def creation_settings(value):
    allowed = {
        'aspect_ratio': ('', '1:1', '3:4', '4:3', '9:16', '16:9'),
        'image_resolution': ('', '1k', '2k', '4k'),
        'video_resolution': ('', '480p', '720p', '768P', '1080p', '2K', '4K'),
        'duration_seconds': ('', 5, 10, 15),
    }
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValidationError('创作设置格式无效。')
    result = {}
    for key, options in allowed.items():
        selected = value.get(key, '')
        if isinstance(selected, bool) or selected not in options:
            raise ValidationError('创作参数不受支持。')
        result[key] = selected
    return result

def serialize(session, detail=False):
    payload = session.payload
    result = {'id': str(session.id), 'project': str(session.project_id) if session.project_id else None, 'scope_key': session.scope_key, 'title': session.title,
              'creation_settings': payload.get('creation_settings', {}), 'models': payload.get('models', {}), 'running': bool(payload.get('running')), 'updated_at': session.updated_at.isoformat()}
    if detail:
        result['video_model_capabilities'] = selected_video_capabilities(session)
        result['messages'] = payload.get('messages', [])
        result['pending_forms'] = payload.get('pending_forms', [])
        if payload.get('run'):
            result['run'] = {key: value for key, value in payload['run'].items() if key != 'request'}
    return result


class WorkspaceSessionsView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        sessions = WorkspaceSession.objects.filter(user=request.user)
        if request.query_params.get('project'):
            project = get_object_or_404(Project, pk=UUIDField().run_validation(request.query_params['project']), user=request.user)
            sessions = sessions.filter(project=project)
        return Response({'results': [serialize(s) for s in sessions]})

    def post(self, request):
        selected = choices(request.data.get('models', {}))
        from django.db import transaction
        with transaction.atomic():
            if request.data.get('project'):
                project = get_object_or_404(Project, pk=UUIDField().run_validation(request.data['project']), user=request.user)
            else:
                project = Project.objects.create(user=request.user, name='未命名项目', original_topic='')
            session = WorkspaceSession.objects.create(user=request.user, project=project, payload={'models': selected, 'messages': []})
        workspace.workspace_root(session)
        return Response(serialize(session, True), status=201)


class WorkspaceSessionView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        return Response(serialize(get_object_or_404(WorkspaceSession, pk=session_id, user=request.user), True))

    def patch(self, request, session_id):
        from django.db import transaction
        with transaction.atomic():
            session = get_object_or_404(WorkspaceSession.objects.select_for_update(), pk=session_id, user=request.user)
            if 'models' in request.data:
                incoming = request.data['models']
                if not isinstance(incoming, dict):
                    raise ValidationError('模型选择格式无效。')
                selected = choices({**session.payload.get('models', {}), **incoming})
                session.payload = {**session.payload, 'models': selected}
            if 'creation_settings' in request.data:
                session.payload = {**session.payload, 'creation_settings': creation_settings(request.data['creation_settings'])}
            if 'title' in request.data:
                title = str(request.data['title']).strip()
                if not title or len(title) > 120:
                    raise ValidationError('会话名称应为 1 到 120 个字符。')
                session.title = title
            session.save()
        return Response(serialize(session, True))


class WorkspaceFilesView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user)
        return Response({'entries': workspace.list_entries(session)})

    def post(self, request, session_id):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user)
        path = request.data.get('path', '')
        if request.data.get('kind') == 'directory':
            workspace.create_directory(session, path)
            return Response({'created': True}, status=201)
        upload = request.FILES.get('file')
        if not upload:
            raise ValidationError('请选择文件。')
        result = workspace.write_file(session, path, upload.chunks(), request.data.get('expected_version', ''))
        return Response(result, status=201)


class WorkspaceFileView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user)
        path = request.query_params.get('path', '')
        handle, revision = workspace.open_file(session, path)
        if request.query_params.get('download') == '1':
            response = FileResponse(handle, as_attachment=True, filename=path.rsplit('/', 1)[-1])
            response['X-Content-Type-Options'] = 'nosniff'
            response['Cache-Control'] = 'private, no-store'
            return response
        with handle:
            content = handle.read(2 * 1024 * 1024 + 1)
        text = None
        if len(content) <= 2 * 1024 * 1024 and b'\x00' not in content:
            try:
                text = content.decode('utf-8')
            except UnicodeDecodeError:
                pass
        return Response({'path': path, 'version': revision, 'content': text})

    def put(self, request, session_id):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user)
        text = request.data.get('content')
        if not isinstance(text, str) or len(text.encode()) > 2 * 1024 * 1024:
            raise ValidationError('文本不能超过 2 MB。')
        return Response(workspace.write_file(session, request.data.get('path', ''), [text.encode()], request.data.get('expected_version', '')))

    def delete(self, request, session_id):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user)
        siblings = WorkspaceSession.objects.filter(project_id=session.project_id) if session.project_id else WorkspaceSession.objects.filter(pk=session.pk)
        if any(s.payload.get('running') for s in siblings):
            raise workspace.WorkspaceConflict('Agent 正在执行，请停止后再删除文件。')
        workspace.delete_entry(session, request.data.get('path', ''), request.data.get('expected_version', ''))
        return Response({'deleted': True})

    def patch(self, request, session_id):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user)
        siblings = WorkspaceSession.objects.filter(project_id=session.project_id) if session.project_id else WorkspaceSession.objects.filter(pk=session.pk)
        if any(s.payload.get('running') for s in siblings):
            raise workspace.WorkspaceConflict('Agent 正在执行，请停止后再重命名文件。')
        return Response(workspace.rename_file(session, request.data.get('path', ''),
                                             request.data.get('name', ''), request.data.get('expected_version', '')))
