"""工作流视图。"""

import json
import logging
import time
from datetime import date

from celery.result import AsyncResult
from django.conf import settings
from django.db.models import Case, Count, OuterRef, Prefetch, Q, Subquery, When
from django.db.models.functions import Coalesce
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import exceptions, renderers, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import (
    WorkflowBinding,
    WorkflowCallbackEvent,
    WorkflowCanvas,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
    WorkflowNodeSchema,
    WorkflowNodeRun,
    WorkflowNodeRunEvent,
    WorkflowRun,
)
from .serializers import (
    WorkflowBindingSerializer,
    WorkflowCallbackEventSerializer,
    WorkflowCanvasCreateSerializer,
    WorkflowCanvasDetailSerializer,
    WorkflowCanvasGraphSerializer,
    WorkflowCanvasListSerializer,
    WorkflowDefinitionSerializer,
    WorkflowEdgeSerializer,
    WorkflowNodeApplyResultSerializer,
    WorkflowNodeSchemaSerializer,
    WorkflowNodeRunCreateSerializer,
    WorkflowNodeRunEventSerializer,
    WorkflowNodeRunSerializer,
    WorkflowNodeRunUpdateSerializer,
    WorkflowNodeSerializer,
    WorkflowRunCreateSerializer,
    WorkflowRunDetailSerializer,
    WorkflowRunListSerializer,
)
from .services import TERMINAL_NODE_RUN_STATUSES, apply_workflow_node_result


SERVICE_CUTOFF_DATE = date(2027, 12, 30)


def _service_expired():
    cutoff = getattr(settings, 'SERVICE_CUTOFF_DATE', SERVICE_CUTOFF_DATE)
    return timezone.localdate() > cutoff


def _service_expired_response():
    return JsonResponse(
        {
            'error': '服务已到期，暂不可用',
            'code': 'service_expired',
        },
        status=503,
        json_dumps_params={'ensure_ascii': False},
    )


class ExpiringWorkflowMixin:
    def dispatch(self, request, *args, **kwargs):
        if _service_expired():
            return _service_expired_response()
        return super().dispatch(request, *args, **kwargs)


class ServerSentEventRenderer(renderers.BaseRenderer):
    media_type = 'text/event-stream'
    format = 'event-stream'
    charset = 'utf-8'
    render_style = 'binary'

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


def build_sse_response(event_iterable):
    response = StreamingHttpResponse(event_iterable, content_type='text/event-stream; charset=utf-8')
    response['Cache-Control'] = 'no-cache, no-transform'
    response['X-Accel-Buffering'] = 'no'
    return response


def iter_workflow_event_stream(queryset, *, connected_payload, terminal_checker):
    yield f"data: {json.dumps(connected_payload, ensure_ascii=False)}\n\n"
    seen_event_ids = set()
    idle_count = 0

    for _ in range(600):
        latest_events = list(queryset.order_by('created_at', 'id'))
        new_events = [event for event in latest_events if str(event.id) not in seen_event_ids]

        changed = bool(new_events)
        for event in new_events:
            payload = {
                'type': event.event_type,
                'event_id': str(event.id),
                'workflow_run_id': str(event.workflow_run_id) if event.workflow_run_id else '',
                'canvas_id': str(event.canvas_id) if event.canvas_id else '',
                'node_id': str(event.node_id) if event.node_id else '',
                'node_run_id': str(event.node_run_id) if event.node_run_id else '',
                'payload': event.payload or {},
                'created_at': event.created_at.isoformat() if event.created_at else None,
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            seen_event_ids.add(str(event.id))

        terminal_payload = terminal_checker()
        if terminal_payload is not None:
            yield f"data: {json.dumps(terminal_payload, ensure_ascii=False)}\n\n"
            break

        idle_count = 0 if changed else idle_count + 1
        time.sleep(3 if idle_count >= 3 else 1)

    yield f"data: {json.dumps({**connected_payload, 'type': 'stream_end'}, ensure_ascii=False)}\n\n"


class WorkflowDefinitionViewSet(ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowDefinitionSerializer
    queryset = WorkflowDefinition.objects.all().select_related('created_by')
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['source_system', 'is_active', 'key']
    search_fields = ['key', 'name']
    ordering_fields = ['created_at', 'updated_at', 'version']
    ordering = ['key', '-version']

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class WorkflowNodeSchemaViewSet(ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowNodeSchemaSerializer
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['is_active']
    search_fields = ['key', 'name', 'description', 'system_prompt']
    ordering_fields = ['created_at', 'updated_at', 'key', 'name']
    ordering = ['key']

    def get_queryset(self):
        queryset = WorkflowNodeSchema.objects.all()
        user = self.request.user

        if not user.is_staff:
            queryset = queryset.filter(created_by=user)

        return queryset.select_related('created_by')

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class ProtectedStateWritesMixin:
    """All UI writers lock the same canvas, including legacy requests during opt-in."""
    def _state_write(self, request, operation, canvas, kind, *args, **kwargs):
        from .state_service import edit_transaction
        from .models import WorkflowStateChange
        with edit_transaction(canvas.pk, actor=request.user, base_revision=request.data.get('base_revision'),
                              request_id=request.data.get('request_id'), payload={'path': request.path, 'method': request.method, 'body': request.data}, kind=kind) as (locked, receipt):
            if isinstance(receipt, WorkflowStateChange):
                return Response(receipt.result)
            result = operation(request, *args, **kwargs)
            receipt['result'] = dict(result.data) if isinstance(result.data, dict) else {}
            if isinstance(result.data, dict):
                receipt['result']['edit_revision'] = locked.edit_revision
        if isinstance(result.data, dict):
            result.data = {**receipt['result'], 'edit_revision': locked.edit_revision}
        return result

    def update(self, request, *args, **kwargs):
        obj = self.get_object()
        canvas = obj if isinstance(obj, WorkflowCanvas) else obj.canvas
        # Moving existing objects across ownership boundaries is not an edit operation.
        from rest_framework.exceptions import ValidationError
        for field in ('canvas', 'project', 'created_by', 'series'):
            if field in request.data and str(request.data[field]) != str(getattr(obj, field + '_id', '')):
                raise ValidationError('不能通过编辑接口更改对象归属')
        return self._state_write(request, super().update, canvas, 'metadata', *args, **kwargs)

    def create(self, request, *args, **kwargs):
        if isinstance(self, WorkflowCanvasViewSet):
            return super().create(request, *args, **kwargs)
        from .state_service import owned_canvas
        canvas = owned_canvas(request.user, request.data.get('canvas'))
        return self._state_write(request, super().create, canvas, 'structure', *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        # The object may already be deleted when its successful response was lost.
        from .models import WorkflowStateChange
        from .state_service import fingerprint
        key = request.data.get('request_id')
        if isinstance(key, str) and key:
            digest = fingerprint({'path': request.path, 'method': request.method, 'body': request.data})
            if WorkflowStateChange.objects.filter(
                actor=request.user, canvas__created_by=request.user, canvas__project__user=request.user,
                request_id=key, fingerprint=digest, kind='structure',
            ).exists():
                return Response(status=status.HTTP_204_NO_CONTENT)
        obj = self.get_object()
        return self._state_write(request, super().destroy, obj.canvas, 'structure', *args, **kwargs)


class WorkflowCanvasViewSet(ProtectedStateWritesMixin, ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['status', 'project', 'series', 'definition']
    search_fields = ['name', 'description', 'external_canvas_id']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-updated_at']

    def get_queryset(self):
        canvases = (
            WorkflowCanvas.objects.filter(project__user=self.request.user, created_by=self.request.user)
            .select_related('definition', 'project', 'series', 'created_by')
        )
        if self.action == 'list':
            counts = WorkflowNode.objects.filter(canvas_id=OuterRef('pk')).order_by().values('canvas_id')
            return canvases.annotate(nodes_count=Coalesce(
                Subquery(counts.annotate(total=Count('pk')).values('total')), 0,
            ))
        if self.action != 'retrieve':
            return canvases
        latest_run = WorkflowNodeRun.objects.filter(
            canvas_id=OuterRef('canvas_id'), node_id=OuterRef('pk'),
        ).order_by('-sequence', '-created_at')
        nodes = WorkflowNode.objects.annotate(
            latest_run_error=Case(
                When(status='failed', then=Subquery(latest_run.values('error_message')[:1])),
            ),
        )
        return canvases.prefetch_related(Prefetch('nodes', queryset=nodes), 'edges')

    def destroy(self, request, *args, **kwargs):
        from uuid import UUID
        from django.http import Http404
        from .canvas_lifecycle import delete_canvas

        try:
            canvas_id = UUID(kwargs['pk'])
        except ValueError as exc:
            raise Http404 from exc
        delete_canvas(request.user, canvas_id, request.data)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_serializer_class(self):
        if self.action == 'create':
            return WorkflowCanvasCreateSerializer
        if self.action == 'retrieve':
            return WorkflowCanvasDetailSerializer
        if self.action == 'graph':
            return WorkflowCanvasGraphSerializer
        return WorkflowCanvasListSerializer

    @action(detail=True, methods=['patch'])
    def graph(self, request, pk=None):
        canvas = self.get_object()
        if 'expansion' in request.data:
            from .graph_state import commit_graph
            return Response(commit_graph(request.user, canvas.pk, {
                'schema_version': request.data.get('schema_version'),
                'base_revision': request.data.get('base_revision'), 'request_id': request.data.get('request_id'),
                'document': {key: request.data.get(key) for key in ('nodes', 'edges')},
                'expansion': request.data['expansion'],
            }, source='ui'))
        from .state_service import edit_transaction
        from .models import WorkflowStateChange
        with edit_transaction(canvas.id, actor=request.user, base_revision=request.data.get('base_revision'),
                              request_id=request.data.get('request_id'), payload={'path': request.path, 'method': request.method, 'body': request.data}) as (canvas, receipt):
            if isinstance(receipt, WorkflowStateChange):
                return Response(receipt.result)
            from .graph_state import save_graph_document
            serializer = save_graph_document(canvas, request.data, source='ui', legacy=True)
            detail = WorkflowCanvasDetailSerializer(canvas.refresh_from_db() or canvas, context=self.get_serializer_context())
            response_data = dict(detail.data)
            graph_validation = getattr(serializer, 'validation_result', {'validation_errors': [], 'blocked_nodes': []})
            response_data['validation_errors'] = graph_validation.get('validation_errors', [])
            response_data['blocked_nodes'] = graph_validation.get('blocked_nodes', [])
            receipt['result'] = response_data
        return Response(receipt['result'], status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='node-capabilities')
    def node_capabilities(self, request, pk=None):
        from .node_capabilities import read_capabilities
        canvas = self.get_object()
        return Response(read_capabilities(request.user, canvas.pk))

    @action(detail=True, methods=['post'], url_path='derive-images')
    def derive_images(self, request, pk=None):
        from django.core import signing
        from rest_framework.exceptions import ValidationError
        from .image_derivation import IMAGE_BATCH_APPROVAL_SALT, derive_images
        from .state_service import fingerprint

        canvas = self.get_object()
        payload = request.data
        binding = {'user': str(request.user.pk), 'canvas': str(canvas.pk)}
        quote = None
        approval_expired = False
        if isinstance(payload, dict) and 'budget_approval' in payload:
            payload = dict(payload)
            token = payload.pop('budget_approval')
            try:
                if not isinstance(token, str):
                    raise signing.BadSignature
                try:
                    approval = signing.loads(token, salt=IMAGE_BATCH_APPROVAL_SALT, max_age=300)
                except signing.SignatureExpired:
                    approval = signing.loads(token, salt=IMAGE_BATCH_APPROVAL_SALT)
                    approval_expired = True
                if approval['binding'] != binding or approval['request'] != fingerprint(payload):
                    raise signing.BadSignature
                quote = approval['quote']
            except signing.BadSignature as exc:
                raise ValidationError('预算确认已失效或请求已变化，请重新提交。') from exc

        try:
            return Response(derive_images(request.user, canvas.pk, payload, approval_quote=quote,
                                          approval_expired=approval_expired))
        except ValidationError as exc:
            if not isinstance(exc.detail, dict) or exc.detail.get('code') != 'image_batch_budget_exceeded':
                raise
            budget = exc.detail['budget']
            approval = signing.dumps({
                'binding': binding, 'request': fingerprint(payload),
                'quote': {key: str(budget[key]) for key in ('unit', 'amount')},
            }, salt=IMAGE_BATCH_APPROVAL_SALT)
            return Response({**exc.detail, 'budget_approval': approval}, status=400)

    @action(detail=True, methods=['get', 'post'], url_path='approve-agent-image-batch')
    def approve_agent_image_batch(self, request, pk=None):
        from uuid import UUID
        from django.core.cache import cache
        from rest_framework.exceptions import NotFound, ValidationError
        from .image_derivation import agent_batch_approval_available, derive_images
        from .state_service import fingerprint

        canvas = self.get_object()
        prefix = f'{request.user.pk}:{canvas.pk}'
        if request.method == 'GET':
            summary = cache.get(f'image-batch-pending:{prefix}')
            pending = cache.get(f"image-batch-approval:{prefix}:{summary['approval_id']}") if summary else None
            if (pending and agent_batch_approval_available(request.user.pk, pending['grant'])
                    and pending['grant']['base_revision'] == canvas.edit_revision
                    and not canvas.state_changes.filter(
                        actor=request.user, request_id='agent-batch:' + fingerprint(pending['grant']['run_id']),
                    ).exists()):
                return Response({'pending': summary})
            return Response({'pending': None})
        try:
            approval_id = UUID(str(request.data.get('approval_id'))).hex
        except (ValueError, TypeError) as exc:
            raise ValidationError('审批 ID 无效。') from exc
        pending = cache.get(f'image-batch-approval:{prefix}:{approval_id}')
        if not pending:
            raise NotFound('找不到待审批批次，或审批已过期。')
        return Response(derive_images(request.user, canvas.pk, pending['payload'],
                                      batch_grant=pending['grant'], approval_quote=pending['quote']))

    @action(detail=True, methods=['get'], url_path='layer-assets')
    def layer_assets(self, request, pk=None):
        from .layer_document import layer_asset_catalog

        return Response(layer_asset_catalog(request.user, self.get_object()))

    @action(detail=True, methods=['post'], url_path='render-layers')
    def render_layers(self, request, pk=None):
        from .layer_document import submit_layer_render

        return Response(submit_layer_render(request.user, self.get_object().pk, request.data))

    @action(detail=True, methods=['get', 'post'], url_path='approve-agent-node-execution')
    def approve_agent_node_execution(self, request, pk=None):
        from uuid import UUID
        from django.core.cache import cache
        from rest_framework.exceptions import NotFound, ValidationError
        from .execution_service import submit_execution
        from .image_derivation import agent_batch_approval_available

        canvas = self.get_object()
        prefix = f'{request.user.pk}:{canvas.pk}'
        if request.method == 'GET':
            approval_id = cache.get(f'node-execution-pending:{prefix}')
        else:
            try:
                approval_id = UUID(str(request.data.get('approval_id'))).hex
            except (ValueError, TypeError) as exc:
                raise ValidationError('审批 ID 无效。') from exc
        pending = cache.get(f'node-execution-approval:{prefix}:{approval_id}') if approval_id else None
        if request.method == 'GET':
            if (pending and pending['revision'] == canvas.edit_revision
                    and agent_batch_approval_available(request.user.pk, pending['grant'])
                    and not canvas.execution_requests.filter(
                        actor=request.user, request_id=pending['request_id'],
                    ).exists()):
                return Response({'pending': pending['summary']})
            return Response({'pending': None})
        if not pending:
            raise NotFound('找不到待审批执行请求，或审批已过期。')
        runs, _ = submit_execution(
            request.user, canvas.pk, pending['items'], request_id=pending['request_id'],
            kind='selection', base_revision=pending['revision'], agent_grant=pending['grant'],
            budget_approval=pending['quote'],
        )
        return Response({'request_id': pending['request_id'],
                         'runs': WorkflowNodeRunSerializer(runs, many=True).data})

    @action(detail=True, methods=['get'], url_path='execution-request')
    def execution_request(self, request, pk=None):
        from .execution_service import read_execution_request
        from .image_derivation import image_batch_settlement
        canvas = self.get_object()
        command, runs = read_execution_request(request.user, canvas.pk, request.query_params.get('request_id'))
        return Response({'request_id': command.request_id, 'kind': command.kind,
                         'accepted_at': command.created_at,
                         'records_complete': len(runs) == len(command.run_ids),
                         **({'budget': image_batch_settlement(command, runs)}
                            if command.payload.get('image_batch_budget') or command.payload.get('node_execution_budget') else {}),
                         'runs': WorkflowNodeRunSerializer(runs, many=True, context=self.get_serializer_context()).data})

    @action(detail=True, methods=['post'])
    def execute_selection(self, request, pk=None):
        canvas = self.get_object()
        from .execution_service import submit_selection
        runs, replayed = submit_selection(request.user, canvas.pk, request.data)
        loaded_runs = {
            str(run.pk): run for run in
            WorkflowNodeRun.objects
            .filter(id__in=[run.id for run in runs])
            .select_related('workflow_run', 'canvas', 'node')
            .prefetch_related('bindings')
        }
        refreshed_runs = [loaded_runs[str(run.pk)] for run in runs]
        response_serializer = WorkflowNodeRunSerializer(refreshed_runs, many=True, context=self.get_serializer_context())
        return Response({
            'runs': response_serializer.data,
            'summary': {
                'total_count': len(refreshed_runs),
                'queued_count': len([run for run in refreshed_runs if run.status == 'queued']),
                'failed_count': len([run for run in refreshed_runs if run.status == 'failed']),
                'blocked_count': len([run for run in refreshed_runs if run.status == 'blocked']),
                'pending_count': len([run for run in refreshed_runs if run.status == 'pending']),
            },
            'request_id': runs[0].execution_context.get('request_id'),
            'replayed': replayed,
        }, status=status.HTTP_200_OK if replayed else status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'], renderer_classes=[ServerSentEventRenderer])
    def stream(self, request, pk=None):
        canvas = self.get_object()
        queryset = WorkflowNodeRunEvent.objects.filter(canvas=canvas)

        def terminal_checker():
            latest_run = (
                WorkflowRun.objects
                .filter(node_runs__canvas=canvas)
                .order_by('-created_at')
                .distinct()
                .first()
            )
            if not latest_run or latest_run.status not in {'completed', 'failed', 'cancelled'}:
                return None
            return {
                'type': 'pipeline_done' if latest_run.status == 'completed' else 'pipeline_error',
                'canvas_id': str(canvas.id),
                'workflow_run_id': str(latest_run.id),
                'status': latest_run.status,
                'error': latest_run.error_message or '',
            }

        return build_sse_response(iter_workflow_event_stream(
            queryset,
            connected_payload={'canvas_id': str(canvas.id), 'type': 'connected'},
            terminal_checker=terminal_checker,
        ))


class WorkflowNodeViewSet(ProtectedStateWritesMixin, ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowNodeSerializer
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['canvas', 'node_type', 'status', 'is_enabled']
    search_fields = ['node_key', 'title']
    ordering_fields = ['created_at', 'updated_at', 'node_key']
    ordering = ['created_at']

    def get_queryset(self):
        return (
            WorkflowNode.objects
            .filter(canvas__project__user=self.request.user, canvas__created_by=self.request.user)
            .select_related('canvas')
        )

    @action(detail=True, methods=['post'])
    def execute(self, request, pk=None):
        node = self.get_object()
        from .execution_service import submit_node
        runs, replayed = submit_node(request.user, node.pk, request.data)
        run = runs[0]
        response = WorkflowNodeRunSerializer(run, context=self.get_serializer_context())
        return Response({**response.data, 'replayed': replayed},
                        status=status.HTTP_200_OK if replayed else status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def capabilities(self, request, pk=None):
        from .node_capabilities import read_capabilities
        node = self.get_object()
        return Response(read_capabilities(request.user, node.canvas_id, node.pk))

    @action(detail=True, methods=['get'])
    def runs(self, request, pk=None):
        node = self.get_object()
        queryset = node.runs.select_related('canvas', 'node', 'workflow_run').prefetch_related('bindings').order_by('-sequence', '-created_at')
        serializer = WorkflowNodeRunSerializer(queryset, many=True, context=self.get_serializer_context())
        return Response(serializer.data)


class WorkflowEdgeViewSet(ProtectedStateWritesMixin, ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowEdgeSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['canvas', 'source_node', 'target_node', 'is_enabled']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['created_at']

    def get_queryset(self):
        return (
            WorkflowEdge.objects
            .filter(canvas__project__user=self.request.user, canvas__created_by=self.request.user)
            .select_related('canvas', 'source_node', 'target_node')
        )


class WorkflowRunViewSet(ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['status', 'trigger_mode', 'project', 'series', 'definition']
    search_fields = ['external_run_id', 'current_node_key']
    ordering_fields = ['created_at', 'updated_at', 'started_at', 'completed_at']
    ordering = ['-created_at']

    def get_queryset(self):
        return (
            WorkflowRun.objects
            .filter(project__user=self.request.user, created_by=self.request.user)
            .select_related('definition', 'project', 'series', 'created_by')
            .prefetch_related('node_runs__bindings', 'bindings')
        )

    def get_serializer_class(self):
        if self.action == 'create':
            return WorkflowRunCreateSerializer
        if self.action == 'retrieve':
            return WorkflowRunDetailSerializer
        return WorkflowRunListSerializer

    @action(detail=True, methods=['post'])
    def start(self, request, pk=None):
        workflow_run = self.get_object()
        workflow_run.status = 'running'
        workflow_run.started_at = workflow_run.started_at or timezone.now()
        workflow_run.error_message = ''
        workflow_run.save(update_fields=['status', 'started_at', 'error_message', 'updated_at'])
        return Response({'message': '工作流已启动', 'workflow_run_id': str(workflow_run.id)})

    @action(detail=True, methods=['post'])
    def pause(self, request, pk=None):
        workflow_run = self.get_object()
        workflow_run.status = 'paused'
        workflow_run.save(update_fields=['status', 'updated_at'])
        return Response({'message': '工作流已暂停', 'workflow_run_id': str(workflow_run.id)})

    @action(detail=True, methods=['post'])
    def resume(self, request, pk=None):
        workflow_run = self.get_object()
        workflow_run.status = 'running'
        workflow_run.save(update_fields=['status', 'updated_at'])
        return Response({'message': '工作流已恢复', 'workflow_run_id': str(workflow_run.id)})

    @action(detail=True, methods=['post'])
    def retry(self, request, pk=None):
        workflow_run = self.get_object()
        workflow_run.status = 'pending'
        workflow_run.error_message = ''
        workflow_run.completed_at = None
        workflow_run.save(update_fields=['status', 'error_message', 'completed_at', 'updated_at'])
        workflow_run.node_runs.update(
            status='pending',
            error_message='',
            completed_at=None,
            started_at=None,
        )
        return Response({'message': '工作流已重置为待运行', 'workflow_run_id': str(workflow_run.id)})

    @action(detail=True, methods=['get'], renderer_classes=[ServerSentEventRenderer])
    def stream(self, request, pk=None):
        workflow_run = self.get_object()
        queryset = WorkflowNodeRunEvent.objects.filter(workflow_run=workflow_run)

        def terminal_checker():
            refreshed = WorkflowRun.objects.get(id=workflow_run.id)
            if refreshed.status not in {'completed', 'failed', 'cancelled'}:
                return None
            return {
                'type': 'pipeline_done' if refreshed.status == 'completed' else 'pipeline_error',
                'workflow_run_id': str(refreshed.id),
                'canvas_id': '',
                'status': refreshed.status,
                'error': refreshed.error_message or '',
            }

        return build_sse_response(iter_workflow_event_stream(
            queryset,
            connected_payload={'workflow_run_id': str(workflow_run.id), 'type': 'connected'},
            terminal_checker=terminal_checker,
        ))


class WorkflowNodeRunViewSet(ExpiringWorkflowMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['workflow_run', 'node_key', 'node_type', 'status']
    search_fields = ['external_task_id', 'idempotency_key']
    ordering_fields = ['created_at', 'updated_at', 'sequence']
    ordering = ['workflow_run', 'sequence']

    @action(detail=True, methods=['post'], url_path='cancel-unstarted')
    def cancel_unstarted(self, request, pk=None):
        from .node_executors.lifecycle import cancel_unstarted_run

        run = cancel_unstarted_run(request.user, self.get_object().pk)
        return Response(WorkflowNodeRunSerializer(run).data)

    @action(detail=True, methods=['post'], url_path='retry-image')
    def retry_image(self, request, pk=None):
        from .image_derivation import retry_batch_image
        original = self.get_object()
        retried = retry_batch_image(request.user, original.canvas_id, original.pk)
        return Response(WorkflowNodeRunSerializer(retried).data)

    def perform_content_negotiation(self, request, force=False):
        try:
            return super().perform_content_negotiation(request, force)
        except exceptions.NotAcceptable:
            accept_header = request.META.get('HTTP_ACCEPT', '')
            if 'text/event-stream' in accept_header:
                renderer = ServerSentEventRenderer()
                return (renderer, renderer.media_type)
            raise

    def get_queryset(self):
        return (
            WorkflowNodeRun.objects
            .filter(
                Q(canvas__project__user=self.request.user, canvas__created_by=self.request.user) |
                Q(workflow_run__project__user=self.request.user, workflow_run__created_by=self.request.user)
            )
            .select_related('workflow_run', 'canvas', 'node')
            .prefetch_related('bindings')
            .distinct()
        )

    def get_serializer_class(self):
        if self.action == 'create':
            return WorkflowNodeRunCreateSerializer
        if self.action in ['update', 'partial_update']:
            return WorkflowNodeRunUpdateSerializer
        return WorkflowNodeRunSerializer

    @action(detail=True, methods=['post'])
    def apply(self, request, pk=None):
        node_run = self.get_object()
        result = apply_workflow_node_result(node_run)
        serializer = WorkflowNodeApplyResultSerializer({
            'message': '节点结果已回填到 ai_story',
            'result': result,
            'node_run': node_run,
        })
        return Response(serializer.data, status=status.HTTP_200_OK)

    def perform_destroy(self, instance):
        from django.db import transaction
        from django.shortcuts import get_object_or_404
        from .state_service import StateConflict

        with transaction.atomic():
            if instance.canvas_id:
                get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=instance.canvas_id)
            run = get_object_or_404(WorkflowNodeRun.objects.select_for_update(), pk=instance.pk)
            if run.execution_context:
                raise StateConflict('此运行由共享执行服务管理，需保留执行记录。')
            if run.status not in TERMINAL_NODE_RUN_STATUSES:
                raise StateConflict('该节点运行尚未结束，请保留运行记录以接收执行结果。')
            run.delete()

    @action(detail=True, methods=['get'], renderer_classes=[ServerSentEventRenderer])
    def stream(self, request, pk=None):
        node_run = self.get_object()

        def event_stream():
            yield f"data: {json.dumps({'type': 'connected', 'node_run_id': str(node_run.id)}, ensure_ascii=False)}\n\n"
            last_payload = None
            last_task_state = None
            idle_count = 0
            for _ in range(600):
                refreshed = self.get_queryset().get(id=node_run.id)
                payload = {
                    'type': 'status',
                    'node_run_id': str(refreshed.id),
                    'task_id': refreshed.external_task_id or '',
                    'status': refreshed.status,
                    'node_type': refreshed.node_type,
                    'error_message': refreshed.error_message or '',
                    'normalized_output': refreshed.normalized_output or {},
                    'output_payload': refreshed.output_payload or {},
                    'started_at': refreshed.started_at.isoformat() if refreshed.started_at else None,
                    'completed_at': refreshed.completed_at.isoformat() if refreshed.completed_at else None,
                }
                changed = payload != last_payload
                if changed:
                    yield f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'
                    last_payload = payload

                if refreshed.external_task_id:
                    task_state = AsyncResult(refreshed.external_task_id).state
                    if task_state in {'PENDING', 'RECEIVED', 'STARTED', 'RETRY', 'SUCCESS', 'FAILURE', 'REVOKED'}:
                        if task_state != last_task_state:
                            meta_payload = {
                                'type': 'task_state',
                                'node_run_id': str(refreshed.id),
                                'task_id': refreshed.external_task_id,
                                'task_state': task_state,
                            }
                            yield f'data: {json.dumps(meta_payload, ensure_ascii=False)}\n\n'
                            last_task_state = task_state
                            changed = True

                if refreshed.status in {'completed', 'failed', 'cancelled'}:
                    final_type = 'done' if refreshed.status == 'completed' else 'error'
                    final_payload = {
                        'type': final_type,
                        'node_run_id': str(refreshed.id),
                        'task_id': refreshed.external_task_id or '',
                        'status': refreshed.status,
                        'normalized_output': refreshed.normalized_output or {},
                        'output_payload': refreshed.output_payload or {},
                        'error': refreshed.error_message or '',
                    }
                    yield f'data: {json.dumps(final_payload, ensure_ascii=False)}\n\n'
                    break

                idle_count = 0 if changed else idle_count + 1
                time.sleep(3 if idle_count >= 3 else 1)

            yield f"data: {json.dumps({'type': 'stream_end', 'node_run_id': str(node_run.id)}, ensure_ascii=False)}\n\n"

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream; charset=utf-8')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response


class WorkflowBindingViewSet(ExpiringWorkflowMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowBindingSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['workflow_run', 'node_run', 'binding_type']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['created_at']

    def get_queryset(self):
        return (
            WorkflowBinding.objects
            .filter(
                Q(canvas__project__user=self.request.user, canvas__created_by=self.request.user) |
                Q(workflow_run__project__user=self.request.user, workflow_run__created_by=self.request.user)
            )
            .select_related('workflow_run', 'canvas', 'node', 'node_run')
            .distinct()
        )


class WorkflowNodeRunEventViewSet(ExpiringWorkflowMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowNodeRunEventSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['workflow_run', 'canvas', 'node', 'node_run', 'event_type']
    ordering_fields = ['created_at']
    ordering = ['created_at']

    def get_queryset(self):
        return (
            WorkflowNodeRunEvent.objects
            .filter(
                Q(canvas__project__user=self.request.user, canvas__created_by=self.request.user) |
                Q(workflow_run__project__user=self.request.user, workflow_run__created_by=self.request.user)
            )
            .select_related('workflow_run', 'canvas', 'node', 'node_run')
            .distinct()
        )


class WorkflowCallbackEventViewSet(ExpiringWorkflowMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowCallbackEventSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['workflow_run', 'node_run', 'provider', 'process_status']
    ordering_fields = ['received_at', 'processed_at']
    ordering = ['-received_at']

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if self.action == 'create':
            outcome = getattr(self, 'callback_outcome', 'rejected')
            logging.getLogger(__name__).info(
                'legacy_workflow_callback status=%d outcome=%s', response.status_code, outcome,
            )
        return response

    def get_queryset(self):
        return (
            WorkflowCallbackEvent.objects
            .filter(
                Q(canvas__project__user=self.request.user, canvas__created_by=self.request.user) |
                Q(workflow_run__project__user=self.request.user, workflow_run__created_by=self.request.user)
            )
            .select_related('workflow_run', 'canvas', 'node_run')
            .distinct()
        )

    def list(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def retrieve(self, request, pk=None):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event = serializer.save()
        self.callback_outcome = 'replayed' if serializer.context.get('callback_replayed') else 'recorded'
        response_serializer = self.get_serializer(event)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)
