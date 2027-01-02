from apps.agent.services.media_events import record_transition, update_generation
"""Creation conversations and their private on-disk files."""
import os
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import CharField, F, Func, IntegerField as ModelIntegerField, JSONField, Q, Value
from django.db.models.functions import Coalesce, Concat, Greatest, Least
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.serializers import IntegerField, UUIDField

from .models import WorkspaceFileDraft, WorkspaceFileEvent, WorkspaceGeneration, WorkspaceSession
from apps.projects.models import Project
from .services import workspace
from .views import _is_supported_assistant_model, ExpiringAgentAPIView
from apps.models.models import ModelProvider, ModelUsageLog
from apps.models.provider_tasks import can_refresh_provider_task, refresh_provider_task
from .services.model_capabilities import selected_video_capabilities
from .services.generation import (
    GENERATION_TIMEOUT, accepts_run_operations, dispatch_generation, job_result, refresh_generation,
)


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

def serialize(session, detail=False, *, payload=None, message_limit=None, before=None):
    if payload is None:
        payload = session.payload
    result = {'id': str(session.id), 'project': str(session.project_id) if session.project_id else None, 'scope_key': session.scope_key, 'title': session.title,
              'creation_settings': payload.get('creation_settings', {}), 'models': payload.get('models', {}), 'running': bool(payload.get('running')), 'updated_at': session.updated_at.isoformat()}
    if detail:
        result['video_model_capabilities'] = selected_video_capabilities(session, for_run=False)
        messages = payload.get('messages', [])
        if message_limit is None:
            result['messages'] = messages
        else:
            end = len(messages) if before is None else min(before, len(messages))
            start = max(0, end - message_limit)
            result.update(messages=messages[start:end], message_offset=start, has_older_messages=start > 0)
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
        summaries = sessions.only('id', 'project_id', 'title', 'updated_at').annotate(
            summary_settings=F('payload__creation_settings'),
            summary_models=F('payload__models'),
            summary_running=F('payload__running'),
        )
        return Response({'results': [
            serialize(session, payload={
                'creation_settings': session.summary_settings or {},
                'models': session.summary_models or {},
                'running': session.summary_running,
            })
            for session in summaries
        ]})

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

    @staticmethod
    def message_page(request):
        limit = request.query_params.get('message_limit')
        before = request.query_params.get('before_message')
        if limit is None and before is None:
            return {}
        return {
            'message_limit': IntegerField(min_value=1, max_value=100).run_validation(limit or '50'),
            'before': IntegerField(min_value=0).run_validation(before) if before is not None else None,
        }

    def get(self, request, session_id):
        page = self.message_page(request)
        sessions = WorkspaceSession.objects.filter(pk=session_id, user=request.user)
        if not page:
            return Response(serialize(get_object_or_404(sessions), True))

        with transaction.atomic():
            session, start = self.read_message_page(sessions, page)
        result = serialize(session, True)
        result.update(message_offset=start, has_older_messages=start > 0)
        return Response(result)

    @staticmethod
    def read_message_page(sessions, page):
        length_function = 'json_array_length' if connection.vendor == 'sqlite' else 'JSON_LENGTH'
        projected = sessions.defer('payload').annotate(
            page_settings=F('payload__creation_settings'),
            page_models=F('payload__models'),
            page_running=F('payload__running'),
            page_forms=F('payload__pending_forms'),
            page_run=F('payload__run'),
            message_count=Func(
                F('payload__messages'), function=length_function, output_field=ModelIntegerField(),
            ),
        )
        range_supported = connection.vendor == 'mysql' and connection.mysql_is_mariadb and connection.mysql_version >= (10, 9)
        if range_supported:
            end = Coalesce(F('message_count'), 0)
            if page['before'] is not None:
                end = Least(end, Value(page['before']))
            projected = projected.annotate(
                page_end=end,
                page_start=Greatest(Value(0), end - page['message_limit']),
            )
            path = Concat(
                Value('$.messages['), F('page_start'), Value(' to '), F('page_end') - 1, Value(']'),
                output_field=CharField(),
            )
            projected = projected.annotate(
                page_messages=Func(F('payload'), path, function='JSON_EXTRACT', output_field=JSONField()),
            )
            session = get_object_or_404(projected)
        else:
            session = get_object_or_404(projected.select_for_update())
        count = session.message_count or 0
        end = count if page['before'] is None else min(count, page['before'])
        start = max(0, end - page['message_limit'])
        messages = []
        if start < end:
            if range_supported:
                messages = session.page_messages
            else:
                fields = {f'message_{index}': F(f'payload__messages__{index}') for index in range(start, end)}
                messages = list(get_object_or_404(sessions.annotate(**fields).values_list(*fields)))
        session.payload = {
            'creation_settings': session.page_settings or {},
            'models': session.page_models or {},
            'running': session.page_running,
            'pending_forms': session.page_forms or [],
            'run': session.page_run,
            'messages': messages,
        }
        return session, start

    def patch(self, request, session_id):
        page = self.message_page(request)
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
        return Response(serialize(session, True, **page))


class WorkspaceGenerationApprovalView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id, job_id=None):
        session = get_object_or_404(WorkspaceSession, pk=session_id, user=request.user, project__user=request.user)
        run_id = session.payload.get('run_id')
        if not accepts_run_operations(session, run_id):
            return Response({'jobs': []})
        jobs = WorkspaceGeneration.objects.filter(
            session=session, status='pending_approval', run_id=run_id,
            updated_at__gte=timezone.now() - GENERATION_TIMEOUT,
        )
        if job_id is not None:
            jobs = jobs.filter(pk=job_id)
        return Response({'jobs': [
            {**job_result(job), 'prompt': job.payload['prompt']}
            for job in jobs.order_by('created_at')
        ]})

    def post(self, request, session_id, job_id=None):
        if job_id is None:
            raise ValidationError('请指定待审批任务。')
        decision = request.data.get('decision')
        if decision not in ('approve', 'reject'):
            raise ValidationError('请选择批准或拒绝。')
        with transaction.atomic():
            session = get_object_or_404(WorkspaceSession.objects.select_for_update(),
                                        pk=session_id, user=request.user, project__user=request.user)
            job = get_object_or_404(WorkspaceGeneration.objects.select_for_update(), pk=job_id, session=session)
            recorded = job.payload.get('budget_decision')
            if recorded == decision:
                return Response(job_result(job))
            refresh_generation(job)
            if job.status != 'pending_approval' or not accepts_run_operations(session, job.run_id):
                return Response({'error': '任务已处理或本轮已结束。'}, status=409)
            approved = decision == 'approve'
            previous_status = job.status
            job.status = 'queued' if approved else 'cancelled'
            job.payload = {**job.payload, 'budget_decision': decision, 'budget': {
                **job.payload['budget'], 'state': 'reserved' if approved else 'released',
            }}
            job.save(update_fields=['status', 'payload', 'updated_at'])
            record_transition(job, previous_status)
            if approved:
                transaction.on_commit(lambda: dispatch_generation(job))
        return Response(job_result(job))


class WorkspaceQueuedMediaView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id, job_id=None):
        if job_id is not None:
            return self.http_method_not_allowed(request)
        session = self.owned_session(request, session_id)
        jobs = WorkspaceGeneration.objects.filter(session=session, status='queued')
        if 'after' in request.query_params:
            cursor_id = UUIDField().run_validation(request.query_params['after'])
            anchor = get_object_or_404(
                WorkspaceGeneration.objects.only('created_at'), session=session, pk=cursor_id,
            )
            jobs = jobs.filter(Q(created_at__gt=anchor.created_at)
                               | Q(created_at=anchor.created_at, pk__gt=cursor_id))
        rows = list(jobs.order_by('created_at', 'pk').values_list('pk', 'kind', 'payload__prompt')[:51])
        return Response({'jobs': [
            {'job_id': str(job_id), 'kind': kind, 'prompt': prompt or ''}
            for job_id, kind, prompt in rows[:50]
        ], 'next_after': str(rows[49][0]) if len(rows) > 50 else None})

    def post(self, request, session_id, job_id=None):
        from .services.generation import settle_media_budget

        if job_id is None:
            return self.http_method_not_allowed(request)
        session = self.owned_session(request, session_id)
        job = get_object_or_404(WorkspaceGeneration, pk=job_id, session=session)
        result = job.result
        if 'budget' in job.payload:
            result = {**result, 'budget': settle_media_budget(job, provider_started=False)}
        update_generation(WorkspaceGeneration.objects.filter(pk=job.pk, status='queued', updated_at=job.updated_at),
            status='cancelled', result=result, error='用户取消了尚未开始的生成任务。',
            updated_at=timezone.now(),
        )
        job.refresh_from_db()
        if job.status != 'cancelled':
            return Response({'error': '任务已被领取或结束，请刷新任务状态。'}, status=409)
        return Response(job_result(job))

    @staticmethod
    def owned_session(request, session_id):
        return get_object_or_404(
            WorkspaceSession.objects.filter(Q(project__isnull=True) | Q(project__user=request.user)),
            pk=session_id, user=request.user,
        )


class WorkspaceMediaStatusView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    @staticmethod
    def provider_calls(job, user):
        return ModelUsageLog.objects.filter(
            user=user, source='mcp',
            request_data__context__session_id=str(job.session_id),
            request_data__context__job_id=str(job.pk),
            response_data__metadata__task_id__isnull=False,
        ).select_related('model_provider').order_by('-created_at', '-pk')

    def detail(self, job, user):
        refresh_generation(job)
        result = job_result(job)
        calls = [
            {
                'id': str(log.pk),
                'status': log.response_data['metadata'].get('provider_status'),
                'confirmed': log.response_data['metadata'].get('provider_status_confirmed') is True,
                'can_refresh': can_refresh_provider_task(log),
            }
            for log in self.provider_calls(job, user)[:20]
        ]
        if calls:
            result['provider_tasks'] = calls
        return Response(result)

    def get(self, request, session_id, job_id=None):
        session = WorkspaceQueuedMediaView.owned_session(request, session_id)
        jobs = WorkspaceGeneration.objects.filter(session=session)
        if job_id is None:
            if 'before' in request.query_params:
                cursor = UUIDField().run_validation(request.query_params['before'])
                anchor = get_object_or_404(jobs.only('created_at'), pk=cursor)
                jobs = jobs.filter(Q(created_at__lt=anchor.created_at)
                                   | Q(created_at=anchor.created_at, pk__lt=cursor))
            rows = list(jobs.order_by('-created_at', '-pk').values_list('pk', 'kind', 'status')[:21])
            return Response({'jobs': [
                {'job_id': str(pk), 'kind': kind, 'status': status} for pk, kind, status in rows[:20]
            ], 'next_before': str(rows[19][0]) if len(rows) > 20 else None})
        job = get_object_or_404(jobs, pk=job_id)
        return self.detail(job, request.user)

    def post(self, request, session_id, job_id=None):
        if job_id is None:
            return self.http_method_not_allowed(request)
        session = WorkspaceQueuedMediaView.owned_session(request, session_id)
        job = get_object_or_404(WorkspaceGeneration, pk=job_id, session=session)
        call_id = UUIDField().run_validation(request.data.get('call_id'))
        refresh_provider_task(get_object_or_404(self.provider_calls(job, request.user), pk=call_id))
        return self.detail(job, request.user)


def owned_file_session(request, session_id):
    from django.db.models import Q
    return get_object_or_404(
        WorkspaceSession.objects.filter(Q(project__isnull=True) | Q(project__user=request.user)),
        pk=session_id, user=request.user,
    )


class WorkspaceFilesView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        session = owned_file_session(request, session_id)
        if 'directory' in request.query_params:
            return Response(workspace.list_directory_page(
                session, request.query_params['directory'], after=request.query_params.get('after', ''),
                directory_version=request.query_params.get('directory_version'),
            ))
        try:
            return Response({'entries': workspace.list_entries(session)})
        except workspace.WorkspaceInventoryLimit as exc:
            return Response({'detail': str(exc.detail), 'code': 'workspace_inventory_limit'}, status=400)

    def post(self, request, session_id):
        session = owned_file_session(request, session_id)
        path = request.data.get('path', '')
        if request.data.get('kind') == 'directory':
            request_id = request.data['request_id'] if 'request_id' in request.data else uuid4()
            receipt = workspace.create_directory(session, path, request_id)
            return Response(receipt if 'request_id' in request.data else {'created': True}, status=201)
        upload = request.FILES.get('file')
        if not upload:
            raise ValidationError('请选择文件。')
        expected_version = request.data.get('expected_version', '')
        request_id = request.data['request_id'] if 'request_id' in request.data else uuid4()
        result = workspace.commit_upload(session, path, upload, expected_version, request_id)
        return Response(result, status=201)


class WorkspaceFileEventsView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        from apps.workflows.native_state_views import event_page

        session = owned_file_session(request, session_id)
        events = WorkspaceFileEvent.objects.select_related('commit').filter(commit__session__user=request.user)
        if session.project_id:
            events = events.filter(commit__session__project_id=session.project_id)
        else:
            events = events.filter(commit__session=session)
        if request.query_params.get('after') == 'latest':
            latest = events.order_by('-pk').values_list('pk', flat=True).first()
            response = Response({'events': [], 'next_cursor': str(latest or 0), 'has_more': False})
            response['Cache-Control'] = 'private, no-store'
            return response
        return event_page(request, events, lambda row: {
            'kind': {'rename': 'file_renamed', 'delete': 'file_deleted', 'mkdir': 'directory_created'}.get(
                row.commit.receipt.get('operation'), 'file_committed'),
            'path': row.commit.receipt['path'],
            **({'previous_path': row.commit.receipt['previous_path']} if 'previous_path' in row.commit.receipt else {}),
            'version': row.commit.receipt['version'], 'request_id': row.commit.request_id,
        })


class WorkspaceFileDraftView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    @staticmethod
    def serialize_draft(draft):
        return {'id': str(draft.pk), 'path': draft.path, 'base_version': draft.base_version,
                'content': draft.content, 'created_at': draft.created_at.isoformat()}

    def get(self, request, session_id, draft_id=None):
        session = owned_file_session(request, session_id)
        drafts = WorkspaceFileDraft.objects.filter(session=session)
        if draft_id:
            return Response(self.serialize_draft(get_object_or_404(drafts, pk=draft_id)))
        path = request.query_params.get('path', '')
        workspace.parts(path)
        drafts = drafts.filter(path=path).order_by('-created_at', '-pk').values(
            'id', 'path', 'base_version', 'created_at')[:50]
        return Response({'drafts': list(drafts)})

    def put(self, request, session_id, draft_id):
        session = owned_file_session(request, session_id)
        path = request.data.get('path')
        workspace.parts(path)
        version = request.data.get('base_version')
        content = request.data.get('content')
        if not isinstance(version, str) or not 1 <= len(version) <= 128:
            raise ValidationError('缺少有效的文件基础版本。')
        if not isinstance(content, str) or len(content.encode()) > 2 * 1024 * 1024:
            raise ValidationError('文本草稿不能超过 2 MB。')
        values = {'session_id': session.pk, 'path': path, 'base_version': version, 'content': content}
        draft, created = WorkspaceFileDraft.objects.get_or_create(pk=draft_id, defaults=values)
        if any(getattr(draft, key) != value for key, value in values.items()):
            raise workspace.WorkspaceConflict('草稿 ID 已被使用。')
        return Response(self.serialize_draft(draft), status=201 if created else 200)


class WorkspaceFileView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        session = owned_file_session(request, session_id)
        path = request.query_params.get('path', '')
        if request.query_params.get('metadata') == '1':
            entry = workspace.entry_metadata(
                session, path, include_descendants=request.query_params.get('descendants') == '1',
            )
            return Response({'entry': entry})
        handle, revision = workspace.open_file(session, path)
        if request.query_params.get('expected_version') and request.query_params['expected_version'] != revision:
            handle.close()
            raise workspace.WorkspaceConflict('素材文件已变化，请重新关联当前版本。')
        if request.query_params.get('download') == '1':
            response = FileResponse(handle, as_attachment=True, filename=path.rsplit('/', 1)[-1])
            response['X-Content-Type-Options'] = 'nosniff'
            response['Cache-Control'] = 'private, no-store'
            return response
        with handle:
            name = path.rsplit('/', 1)[-1]
            entry = workspace.file_info(None, name, path, os.fstat(handle.fileno()))
            content = handle.read(2 * 1024 * 1024 + 1)
        text = None
        if len(content) <= 2 * 1024 * 1024 and b'\x00' not in content:
            try:
                text = content.decode('utf-8')
            except UnicodeDecodeError:
                pass
        return Response({'path': path, 'version': entry['version'], 'content': text, 'entry': entry})

    def put(self, request, session_id):
        session = owned_file_session(request, session_id)
        text = request.data.get('content')
        request_id = request.data['request_id'] if 'request_id' in request.data else uuid4()
        return Response(workspace.commit_text(session, request.data.get('path', ''), text,
                                              request.data.get('expected_version', ''), request_id))

    def delete(self, request, session_id):
        session = owned_file_session(request, session_id)
        siblings = WorkspaceSession.objects.filter(project_id=session.project_id) if session.project_id else WorkspaceSession.objects.filter(pk=session.pk)
        if any(s.payload.get('running') for s in siblings):
            raise workspace.WorkspaceConflict('Agent 正在执行，请停止后再删除文件。')
        result = workspace.delete_entry(session, request.data.get('path', ''), request.data.get('expected_version', ''),
                                        request.data.get('request_id'))
        return Response(result or {'deleted': True})

    def patch(self, request, session_id):
        session = owned_file_session(request, session_id)
        siblings = WorkspaceSession.objects.filter(project_id=session.project_id) if session.project_id else WorkspaceSession.objects.filter(pk=session.pk)
        if any(s.payload.get('running') for s in siblings):
            raise workspace.WorkspaceConflict('Agent 正在执行，请停止后再重命名文件。')
        if 'destination' in request.data:
            from .services.workspace_operations import move_file
            return Response(move_file(session, request.data.get('path', ''), request.data['destination'],
                                      request.data.get('expected_version', ''), request.data.get('request_id')))
        return Response(workspace.rename_file(session, request.data.get('path', ''),
                                             request.data.get('name', ''), request.data.get('expected_version', ''),
                                             request.data.get('request_id')))


class WorkspaceFileTrashView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def owned_session(self, request, session_id):
        session = owned_file_session(request, session_id)
        if session.project_id and session.project.user_id != request.user.pk:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('当前项目不可访问。')
        return session

    def get(self, request, session_id):
        from .services.workspace_operations import list_trash, operation_receipt
        session = self.owned_session(request, session_id)
        if 'request_id' in request.query_params:
            return Response(operation_receipt(session, request.query_params['request_id']))
        return Response(list_trash(session, request.query_params.get('before')))

    def post(self, request, session_id):
        from .services.workspace_operations import restore_entry
        session = self.owned_session(request, session_id)
        siblings = WorkspaceSession.objects.filter(user=request.user, project_id=session.project_id) if session.project_id else WorkspaceSession.objects.filter(pk=session.pk)
        if any(s.payload.get('running') for s in siblings):
            raise workspace.WorkspaceConflict('Agent 正在执行，请停止后再恢复文件。')
        return Response(restore_entry(session, request.data.get('trash_id'), request.data.get('request_id'),
                                      request.data.get('destination')))
