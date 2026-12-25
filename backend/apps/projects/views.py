"""
项目管理视图集
职责: 处理HTTP请求和业务逻辑编排
遵循单一职责原则(SRP)
"""


import json
import logging
import uuid
from pathlib import Path

from celery.result import AsyncResult
from django.core.cache import cache
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F, Q
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from jinja2 import Template, TemplateError
import requests
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework_simplejwt.tokens import AccessToken

from apps.models.models import ModelProvider
from apps.prompts.models import PromptTemplate, PromptTemplateSet
from apps.prompts.models import GlobalVariable
from apps.prompts.serializers import GlobalVariableListSerializer, GlobalVariableSerializer
from apps.models.token_utils import create_ai_client_for_user
from core.utils.file_storage import image_storage
from .models import Project, ProjectAssetBinding, ProjectModelConfig, ProjectStage, Series
from .pause_service import request_project_pause
from .queue_service import enqueue_episode_task, force_release_queue_task
from .serializers import (
    ProjectBatchCreateSerializer,
    ProjectAssetBindingSerializer,
    ProjectAssetBindingUpdateSerializer,
    ProjectCreateSerializer,
    ProjectDetailSerializer,
    ProjectListSerializer,
    ProjectModelConfigSerializer,
    ProjectStageSerializer,
    ProjectTemplateSerializer,
    ProjectUpdateSerializer,
    SeriesCreateSerializer,
    SeriesDetailSerializer,
    SeriesListSerializer,
    SeriesUpdateSerializer,
    StageExecuteSerializer,
    StageRetrySerializer,
)
from .utils import get_project_stage_order, get_stage_template_states, is_stage_template_enabled


class SeriesViewSet(viewsets.ModelViewSet):
    """作品管理 ViewSet"""

    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ["name", "description"]
    ordering_fields = ["created_at", "updated_at", "name"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return Series.objects.filter(user=self.request.user).prefetch_related('episodes__stages', 'episodes__queue_tasks')

    def get_serializer_class(self):
        if self.action == 'list':
            return SeriesListSerializer
        if self.action == 'retrieve':
            return SeriesDetailSerializer
        if self.action == 'create':
            return SeriesCreateSerializer
        if self.action in ['update', 'partial_update']:
            return SeriesUpdateSerializer
        return SeriesDetailSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        instance.refresh_from_db()
        detail_serializer = SeriesDetailSerializer(instance, context=self.get_serializer_context())
        return Response(detail_serializer.data)

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)


class ProjectViewSet(viewsets.ModelViewSet):
    """
    项目管理ViewSet

    提供项目的CRUD操作和工作流控制
    """

    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["status", "prompt_template_set", "series"]
    search_fields = ["name", "description", "original_topic"]
    ordering_fields = ["created_at", "updated_at", "name"]
    ordering = ["-created_at"]

    def get_queryset(self):
        """只返回当前用户的项目"""
        queryset = (
            Project.objects.filter(user=self.request.user)
            .select_related("user", "prompt_template_set", "series")
            .prefetch_related("stages", "asset_bindings__asset", "queue_tasks")
        )

        series_id = self.request.query_params.get('series') or self.request.query_params.get('series_id')
        if series_id:
            queryset = queryset.filter(series_id=series_id)

        return queryset

    def get_serializer_class(self):
        """根据动作选择序列化器"""
        if self.action == 'batch_create':
            return ProjectBatchCreateSerializer
        if self.action == 'asset_bindings':
            if self.request.method.lower() == 'get':
                return ProjectAssetBindingSerializer
            return ProjectAssetBindingUpdateSerializer
        if self.action == "list":
            return ProjectListSerializer
        elif self.action == "retrieve":
            return ProjectDetailSerializer
        elif self.action == "create":
            return ProjectCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return ProjectUpdateSerializer
        return ProjectDetailSerializer

    def _get_accessible_assets(self, user):
        from .asset_catalog import accessible_assets

        return accessible_assets(user)

    def _serialize_asset_stage(self, stage):
        output_data = stage.output_data or {}
        return {
            'source_text': output_data.get('source_text', ''),
            'source_type': output_data.get('source_type', 'original_topic'),
            'summary': output_data.get('summary', ''),
            'items': output_data.get('items', []),
            'raw_text': output_data.get('raw_text', ''),
            'updated_at': output_data.get('updated_at'),
        }

    def _serialize_asset_choice(self, asset):
        return {
            'id': str(asset.id),
            'key': asset.key,
            'group': asset.group,
            'description': asset.description,
            'variable_type': asset.variable_type,
            'scope': asset.scope,
            'scope_display': asset.get_scope_display(),
        }

    @transaction.atomic
    def _ensure_project_asset_binding(self, project, asset):
        Project.objects.select_for_update().get(pk=project.pk)
        ProjectAssetBinding.objects.get_or_create(project=project, asset=asset)

    def _get_project_image_provider(self, project):
        config = getattr(project, 'model_config', None)
        if config:
            providers = list(config.image_providers.all())
            if providers:
                return providers[0]

        template_set = getattr(project, 'prompt_template_set', None)
        if not template_set:
            template_set = PromptTemplateSet.objects.filter(is_default=True).first()

        if template_set:
            template = PromptTemplate.objects.select_related('model_provider').filter(
                template_set=template_set,
                stage_type='image_generation',
                is_active=True,
            ).first()
            if template and template.model_provider:
                return template.model_provider

        return ModelProvider.objects.filter(provider_type='text2image', is_active=True).first()

    def _build_image_asset_file(self, image_url):
        if not image_url:
            raise ValueError('缺少图片地址')

        if image_url.startswith('/api/v1/content/storage/image/'):
            relative_path = image_url.split('/api/v1/content/storage/image/', 1)[1]
            file_path = image_storage.base_dir / relative_path
            if not file_path.exists():
                raise ValueError('预览图片不存在，无法保存为资产')
            return ContentFile(file_path.read_bytes(), name=Path(relative_path).name)

        response = requests.get(image_url, timeout=30)
        response.raise_for_status()
        filename = Path(image_url.split('?', 1)[0]).name or f'{uuid.uuid4().hex}.png'
        return ContentFile(response.content, name=filename)

    def _extract_asset_item(self, stage, temp_id):
        from .asset_preview import extract_item

        return extract_item(stage, temp_id)

    def _persist_asset_item(self, stage, output_data, items, item_index, item):
        from .asset_preview import persist_item

        persist_item(stage, output_data, items, item_index, item)

    def _serialize_asset_binding_results(self, project):
        bindings = project.asset_bindings.select_related('asset').all()
        serializer = ProjectAssetBindingSerializer(bindings, many=True, context=self.get_serializer_context())
        return {'results': serializer.data, 'count': len(serializer.data)}

    def _get_node_chat_template(self, project, node_type):
        stage_type_map = {
            'storyboard': 'storyboard',
            'camera_movement': 'camera_movement',
        }
        stage_type = stage_type_map.get(node_type)
        if not stage_type:
            return None

        template_set = getattr(project, 'prompt_template_set', None)
        if not template_set:
            template_set = PromptTemplateSet.objects.filter(is_default=True).first()

        if not template_set:
            return None

        return PromptTemplate.objects.select_related('model_provider').filter(
            template_set=template_set,
            stage_type=stage_type,
            is_active=True,
        ).first()

    def _get_default_llm_provider(self):
        provider = ModelProvider.objects.filter(
            provider_type='llm',
            is_active=True,
        ).first()
        if not provider:
            raise ValueError('未找到可用的 LLM 模型提供商')
        return provider

    def _get_node_chat_provider(self, project, node_type):
        config = getattr(project, 'model_config', None)
        provider = None

        if config:
            field_name = {
                'storyboard': 'storyboard_providers',
                'camera_movement': 'camera_providers',
            }.get(node_type)
            if field_name:
                providers = list(getattr(config, field_name).all())
                if providers:
                    provider = providers[0]

        if not provider:
            template = self._get_node_chat_template(project, node_type)
            if template and template.model_provider:
                provider = template.model_provider

        if not provider:
            provider = self._get_default_llm_provider()

        return provider

    def _get_node_chat_asset_context(self, project):
        from .asset_context import build_project_asset_context

        return build_project_asset_context(project)

    def _render_node_chat_system_prompt(self, project, node_type, node_payload):
        template = self._get_node_chat_template(project, node_type)
        if not template:
            return ''

        template_vars = {
            **self._get_node_chat_asset_context(project),
            'project': {
                'name': project.name,
                'description': project.description,
                'original_topic': project.original_topic,
            },
            'node': node_payload,
            'chat_mode': 'node_edit',
        }

        try:
            return Template(template.template_content).render(**template_vars)
        except TemplateError as exc:
            raise ValueError(f'节点对话模板渲染失败: {str(exc)}')

    def _build_storyboard_node_payload(self, storyboard):
        return {
            'id': str(storyboard.id),
            'sequence_number': storyboard.sequence_number,
            'scene_description': storyboard.scene_description or '',
            'narration_text': storyboard.narration_text or '',
            'image_prompt': storyboard.image_prompt or '',
            'duration_seconds': storyboard.duration_seconds,
        }

    def _build_camera_node_payload(self, camera):
        storyboard = camera.storyboard
        return {
            'id': str(camera.id),
            'storyboard_id': str(storyboard.id),
            'sequence_number': storyboard.sequence_number,
            'scene_description': storyboard.scene_description or '',
            'narration_text': storyboard.narration_text or '',
            'image_prompt': storyboard.image_prompt or '',
            'movement_type': camera.movement_type or '',
            'movement_params': camera.movement_params,
        }

    def _resolve_node_chat_target(self, project, node_type, node_id):
        from apps.content.models import Storyboard, CameraMovement

        if node_type == 'storyboard':
            storyboard = get_object_or_404(Storyboard, id=node_id, project=project)
            return storyboard, self._build_storyboard_node_payload(storyboard)

        if node_type == 'camera_movement':
            camera = get_object_or_404(
                CameraMovement.objects.select_related('storyboard'),
                id=node_id,
                storyboard__project=project,
            )
            return camera, self._build_camera_node_payload(camera)

        raise ValueError('不支持的节点类型')

    def _build_node_chat_user_prompt(self, node_type, node_payload, messages, user_message):
        node_title = '分镜节点' if node_type == 'storyboard' else '运镜节点'
        output_format = {
            'storyboard': {
                'reply_text': '自然语言回复',
                'apply_patch': {
                    'scene_description': '字符串',
                    'narration_text': '字符串',
                    'image_prompt': '字符串',
                    'duration_seconds': '数字，可选',
                }
            },
            'camera_movement': {
                'reply_text': '自然语言回复',
                'apply_patch': {
                    'movement_type': '字符串',
                    'movement_params': {
                        'description': '字符串',
                    }
                }
            }
        }[node_type]

        conversation = []
        for item in messages or []:
            role = item.get('role') or 'user'
            content = item.get('content') or ''
            if content.strip():
                conversation.append(f'[{role}] {content}')

        conversation_text = '\n'.join(conversation) if conversation else '无历史对话'

        prompt = f"""你是一个视频创作工作流中的{node_title}协作助手。

当前节点内容如下：
{json.dumps(node_payload, ensure_ascii=False, indent=2)}

历史对话：
{conversation_text}

本轮用户诉求：
{user_message}

请根据用户诉求修改当前节点内容，并严格返回 JSON，不要输出 Markdown 代码块。
要求：
1. `reply_text` 用中文解释你做了什么修改。
2. `apply_patch` 只返回应该写回当前节点的字段。
3. 不要返回多余字段。
4. 如果用户要求不明确，请在 `reply_text` 中给出合理假设，但仍提供可应用结果。

返回格式：
{json.dumps(output_format, ensure_ascii=False, indent=2)}
"""
        return prompt

    def _extract_node_chat_result(self, raw_text, node_type, node_payload):
        try:
            json_text = raw_text.strip()
            if '```json' in json_text:
                json_text = json_text.split('```json', 1)[1].split('```', 1)[0].strip()
            elif '```' in json_text:
                json_text = json_text.split('```', 1)[1].split('```', 1)[0].strip()
            data = json.loads(json_text)
        except Exception as exc:
            raise ValueError(f'节点对话结果解析失败: {str(exc)}')

        reply_text = (data.get('reply_text') or '').strip()
        apply_patch = data.get('apply_patch') or {}

        if node_type == 'storyboard':
            normalized_patch = {
                'scene_description': apply_patch.get('scene_description', node_payload.get('scene_description', '')),
                'narration_text': apply_patch.get('narration_text', node_payload.get('narration_text', '')),
                'image_prompt': apply_patch.get('image_prompt', node_payload.get('image_prompt', '')),
            }
            if 'duration_seconds' in apply_patch and apply_patch.get('duration_seconds') not in (None, ''):
                normalized_patch['duration_seconds'] = apply_patch.get('duration_seconds')
            return {
                'reply_text': reply_text or '我已经根据你的要求调整了分镜内容。',
                'apply_patch': normalized_patch,
            }

        current_movement_params = node_payload.get('movement_params') or {}
        patch_params = apply_patch.get('movement_params') or {}
        normalized_patch = {
            'movement_type': apply_patch.get('movement_type', node_payload.get('movement_type', '')),
            'movement_params': {
                **current_movement_params,
                **patch_params,
            }
        }
        return {
            'reply_text': reply_text or '我已经根据你的要求调整了运镜参数。',
            'apply_patch': normalized_patch,
        }

    def _authenticate_stream_user(self, request):
        token = (request.query_params.get('access_token') or '').strip()
        if not token:
            return None

        try:
            access_token = AccessToken(token)
            user_id = access_token.get('user_id')
            if not user_id:
                return None
            return get_user_model().objects.filter(id=user_id).first()
        except Exception:
            return None

    @action(detail=True, methods=['post'], url_path='node-chat-init')
    def node_chat_init(self, request, pk=None):
        project = self.get_object()
        node_type = (request.data.get('node_type') or '').strip()
        node_id = request.data.get('node_id')
        user_message = (request.data.get('user_message') or '').strip()
        messages = request.data.get('messages') or []

        if node_type not in ('storyboard', 'camera_movement'):
            return Response({'error': '不支持的节点类型'}, status=status.HTTP_400_BAD_REQUEST)
        if not node_id:
            return Response({'error': '缺少 node_id'}, status=status.HTTP_400_BAD_REQUEST)
        if not user_message:
            return Response({'error': '缺少 user_message'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            _, node_payload = self._resolve_node_chat_target(project, node_type, node_id)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        stream_token = uuid.uuid4().hex
        cache.set(
            f'project_node_chat_stream:{stream_token}',
            {
                'project_id': str(project.id),
                'user_id': request.user.id,
                'node_type': node_type,
                'node_id': str(node_id),
                'user_message': user_message,
                'messages': messages,
                'node_payload': node_payload,
            },
            timeout=300,
        )

        return Response({'stream_token': stream_token})

    @action(detail=True, methods=['get'], url_path='node-chat-stream', permission_classes=[AllowAny])
    def node_chat_stream(self, request, pk=None):
        user = self._authenticate_stream_user(request)
        if not user:
            return Response({'error': '未授权访问'}, status=status.HTTP_401_UNAUTHORIZED)

        project = Project.objects.filter(id=pk, user=user).first()
        if not project:
            return Response({'error': '项目不存在或无权限访问'}, status=status.HTTP_404_NOT_FOUND)

        stream_token = request.query_params.get('stream_token', '').strip()
        if not stream_token:
            return Response({'error': '缺少 stream_token'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = f'project_node_chat_stream:{stream_token}'
        stream_payload = cache.get(cache_key)
        if not stream_payload:
            return Response({'error': '流式对话令牌无效或已过期'}, status=status.HTTP_400_BAD_REQUEST)

        if stream_payload.get('project_id') != str(project.id):
            return Response({'error': '项目不匹配'}, status=status.HTTP_403_FORBIDDEN)
        if stream_payload.get('user_id') != user.id:
            return Response({'error': '无权访问该流式对话'}, status=status.HTTP_403_FORBIDDEN)

        def event_stream():
            try:
                node_type = stream_payload.get('node_type')
                node_id = stream_payload.get('node_id')
                user_message = stream_payload.get('user_message') or ''
                messages = stream_payload.get('messages') or []
                _, node_payload = self._resolve_node_chat_target(project, node_type, node_id)
                provider = self._get_node_chat_provider(project, node_type)
                ai_client = create_ai_client_for_user(provider, user=request.user)
                system_prompt = self._render_node_chat_system_prompt(project, node_type, node_payload)
                prompt = self._build_node_chat_user_prompt(node_type, node_payload, messages, user_message)
                max_tokens = getattr(provider, 'max_tokens', None) or ai_client.config.get('max_tokens', 2000)
                temperature = getattr(provider, 'temperature', None)
                if temperature is None:
                    temperature = ai_client.config.get('temperature', 0.7)

                yield f"data: {json.dumps({'type': 'connected'}, ensure_ascii=False)}\n\n"

                final_text = ''
                for event in ai_client.generate_stream(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                ):
                    if event.get('type') == 'token':
                        final_text = event.get('full_text') or final_text
                        payload = {
                            'type': 'token',
                            'content': event.get('content', ''),
                            'full_text': final_text,
                        }
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    elif event.get('type') == 'done':
                        final_text = event.get('full_text') or final_text
                        result = self._extract_node_chat_result(final_text, node_type, node_payload)
                        payload = {
                            'type': 'done',
                            'reply_text': result['reply_text'],
                            'apply_patch': result['apply_patch'],
                            'raw_text': final_text,
                            'metadata': event.get('metadata') or {},
                        }
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    elif event.get('type') == 'error':
                        payload = {'type': 'error', 'error': event.get('error') or '节点对话生成失败'}
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            except Exception as exc:
                payload = json.dumps({'type': 'error', 'error': str(exc)}, ensure_ascii=False)
                yield f'data: {payload}\n\n'
            finally:
                cache.delete(cache_key)

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream; charset=utf-8')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response

    def create(self, request, *args, **kwargs):
        if 'request_id' not in request.data:
            return super().create(request, *args, **kwargs)
        from .project_lifecycle import create_project

        return Response(create_project(request.user, request.data), status=status.HTTP_201_CREATED)

    def perform_create(self, serializer):
        """创建项目时自动设置当前用户"""
        serializer.save(user=self.request.user)

    def destroy(self, request, *args, **kwargs):
        from django.http import Http404
        from .project_lifecycle import delete_project

        try:
            project_id = uuid.UUID(kwargs['pk'])
        except ValueError as exc:
            raise Http404 from exc
        delete_project(request.user, project_id, request.data)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        instance = get_object_or_404(Project.objects.select_for_update(), pk=instance.pk, user=request.user)
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        instance.refresh_from_db()
        detail_serializer = ProjectDetailSerializer(instance, context=self.get_serializer_context())
        return Response(detail_serializer.data)

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)

    @action(detail=True, methods=['get', 'put'])
    def metadata(self, request, pk=None):
        from .project_metadata import commit_metadata, read_metadata

        project = self.get_object()
        if request.method == 'GET':
            return Response(read_metadata(project))
        return Response(commit_metadata(request.user, project.pk, request.data))

    @action(detail=True, methods=['get'], url_path='metadata/events')
    def metadata_events(self, request, pk=None):
        from apps.workflows.native_state_views import event_page
        from .models import ProjectMetadataChange

        project = self.get_object()
        events = ProjectMetadataChange.objects.filter(project=project).defer('before', 'after')
        return event_page(request, events, lambda row: {
            'kind': 'project_metadata', 'created_at': row.created_at,
        })

    @action(detail=True, methods=['get'], url_path='delete-proposals')
    def delete_proposals(self, request, pk=None):
        from .models import ProjectDeleteProposal
        from .project_lifecycle import present_delete_proposal

        project = self.get_object()
        rows = ProjectDeleteProposal.objects.filter(actor=request.user, project_id=project.pk)
        return Response({'proposals': [present_delete_proposal(row) for row in rows.order_by('-created_at')[:50]]})

    @action(detail=False, methods=['post'], url_path=r'delete-proposals/(?P<proposal_id>[0-9a-fA-F-]{36})')
    def decide_delete_proposal(self, request, proposal_id):
        from rest_framework.fields import UUIDField
        from .project_lifecycle import decide_project_delete

        return Response(decide_project_delete(request.user, UUIDField().run_validation(proposal_id),
                                              request.data.get('action')))

    @action(detail=False, methods=['post'])
    def batch_create(self, request):
        """批量创建分集。"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        projects = serializer.save()
        response_serializer = ProjectListSerializer(
            projects,
            many=True,
            context=self.get_serializer_context(),
        )
        return Response(
            {
                'count': len(response_serializer.data),
                'results': response_serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['get'])
    def available_assets(self, request, pk=None):
        """获取当前项目可用的资产列表。"""
        from .asset_catalog import read_asset_catalog

        project = self.get_object()
        return Response(read_asset_catalog(request.user, project,
            bound_only=request.query_params.get('bound_only') == 'true',
            context=self.get_serializer_context()))

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser, JSONParser])
    def publish_asset(self, request, pk=None):
        project = self.get_object()
        data = request.data.copy()
        data['scope'] = 'user'
        data['is_active'] = True
        kind = data.get('variable_type')
        if kind not in ('image', 'video'):
            return Response({'error': '仅支持发布图片和视频资产'}, status=status.HTTP_400_BAD_REQUEST)
        if not request.FILES.get(f'{kind}_file'):
            return Response({'error': '缺少媒体文件'}, status=status.HTTP_400_BAD_REQUEST)
        data.pop('video_file' if kind == 'image' else 'image_file', None)
        serializer = GlobalVariableSerializer(data=data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            asset = serializer.save()
            self._ensure_project_asset_binding(project, asset)
        return Response({'message': '已发布到本项目资产', 'asset': serializer.data}, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get', 'patch'])
    def asset_bindings(self, request, pk=None):
        """获取或更新项目资产绑定。"""
        from .asset_catalog import read_bindings, replace_bindings

        project = self.get_object()
        context = self.get_serializer_context()
        if request.method == 'GET':
            return Response(read_bindings(project, context=context))
        serializer = ProjectAssetBindingUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(replace_bindings(
            request.user, project.pk, serializer.validated_data['asset_ids'],
            base_revision=request.data.get('base_revision'), request_id=request.data.get('request_id'),
            context=context,
        ))

    def _register_project_task(self, project_id, task_id):
        from .task_registry import update_project_task_ids

        update_project_task_ids(project_id, add=task_id)

    def _start_pipeline_directly(self, project):
        from apps.projects.tasks import run_full_pipeline_task

        if project.status != "processing":
            project.status = "processing"
            project.save()

        task = run_full_pipeline_task.delay(
            project_id=str(project.id),
            user_id=self.request.user.id
        )
        self._register_project_task(project.id, task.id)

        channel = f"ai_story:project:{project.id}:pipeline"

        return Response(
            {
                "task_id": task.id,
                "channel": channel,
                "message": "工作流已启动",
                "project_id": str(project.id),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=["get"])
    def stages(self, request, pk=None):
        """
        获取项目的所有阶段（简化版）
        GET /api/v1/projects/{id}/stages/

        返回格式:
        - 只返回 rewrite 和 storyboard 两条记录
        - storyboard 的 domain_data 中整合了 image_generation、camera_movement、video_generation 数据
        - 数据按分镜场景分组，每个场景包含对应的图片、运镜、视频数据
        """
        project = self.get_object()
        stage_template_states = get_stage_template_states(project)

        # 获取 rewrite / asset_extraction / storyboard 阶段
        rewrite_stage = project.stages.filter(stage_type='rewrite').first()
        asset_extraction_stage = project.stages.filter(stage_type='asset_extraction').first()
        storyboard_stage = project.stages.filter(stage_type='storyboard').first()

        # 获取其他阶段用于数据整合
        image_stage = project.stages.filter(stage_type='image_generation').first()
        multi_grid_stage = project.stages.filter(stage_type='multi_grid_image').first()
        camera_stage = project.stages.filter(stage_type='camera_movement').first()
        video_stage = project.stages.filter(stage_type='video_generation').first()
        image_edit_stage = project.stages.filter(stage_type='image_edit').first()

        result = []

        # 1. 添加 rewrite 阶段（即使不存在也返回空结构）
        if rewrite_stage:
            rewrite_serializer = ProjectStageSerializer(rewrite_stage)
            rewrite_data = rewrite_serializer.data
            rewrite_data['template_enabled'] = stage_template_states.get('rewrite', True)
            result.append(rewrite_data)
        else:
            # 返回空的结构化数据
            result.append({
                'id': None,
                'project': project.id,
                'stage_type': 'rewrite',
                'stage_type_display': '剧本精修',
                'status': 'pending',
                'status_display': '待处理',
                'input_data': None,
                'output_data': None,
                'retry_count': 0,
                'max_retries': 3,
                'error_message': None,
                'started_at': None,
                'completed_at': None,
                'created_at': None,
                'template_enabled': stage_template_states.get('rewrite', True),
                'domain_data': {
                    'content_rewrite': None
                }
            })

        if asset_extraction_stage:
            asset_extraction_serializer = ProjectStageSerializer(asset_extraction_stage)
            asset_extraction_data = asset_extraction_serializer.data
            asset_extraction_data['template_enabled'] = stage_template_states.get('asset_extraction', True)
            asset_extraction_data['domain_data'] = self._serialize_asset_stage(asset_extraction_stage)
            result.append(asset_extraction_data)
        else:
            result.append({
                'id': None,
                'project': project.id,
                'stage_type': 'asset_extraction',
                'stage_type_display': '资产抽取',
                'status': 'pending',
                'status_display': '待处理',
                'input_data': None,
                'output_data': None,
                'retry_count': 0,
                'max_retries': 3,
                'error_message': None,
                'started_at': None,
                'completed_at': None,
                'created_at': None,
                'template_enabled': stage_template_states.get('asset_extraction', True),
                'domain_data': {
                    'source_text': '',
                    'source_type': 'original_topic',
                    'summary': '',
                    'items': [],
                    'raw_text': '',
                    'updated_at': None,
                }
            })

        # 2. 添加 storyboard 阶段（整合其他阶段数据）
        if storyboard_stage:
            storyboard_serializer = ProjectStageSerializer(storyboard_stage)
            storyboard_data = storyboard_serializer.data
            storyboard_data['template_enabled'] = stage_template_states.get('storyboard', True)

            # 整合其他阶段的数据到 domain_data 中
            if storyboard_data.get('domain_data'):
                storyboard_data['domain_data'] = self._integrate_stage_data(
                    project,
                    storyboard_data['domain_data'],
                    image_stage,
                    multi_grid_stage,
                    camera_stage,
                    video_stage,
                    image_edit_stage,
                    stage_template_states
                )

            result.append(storyboard_data)

        return Response(result)

    def _integrate_stage_data(self, project, storyboard_domain_data, image_stage, multi_grid_stage, camera_stage, video_stage, image_edit_stage, stage_template_states=None):
        """
        将 image_generation、multi_grid_image、camera_movement、video_generation、image_edit 数据整合到 storyboard 的 domain_data 中

        Args:
            project: 项目对象
            storyboard_domain_data: storyboard 的原始 domain_data
            image_stage: image_generation 阶段对象
            multi_grid_stage: multi_grid_image 阶段对象
            camera_stage: camera_movement 阶段对象
            video_stage: video_generation 阶段对象
            image_edit_stage: image_edit 阶段对象
            stage_template_states: 各阶段模板启用状态

        Returns:
            dict: 整合后的 domain_data
        """
        from apps.content.models import GeneratedImage, CameraMovement, GeneratedVideo, MultiGridImageTask, EditedImage

        stage_template_states = stage_template_states or {}

        # 获取所有分镜场景
        storyboards = storyboard_domain_data.get('storyboards', [])

        # 为每个分镜场景整合数据
        for sb_data in storyboards:
            storyboard_id = sb_data.get('id')

            # 初始化默认数据结构
            sb_data['image_generation'] = {
                'template_enabled': stage_template_states.get('image_generation', True),
                'status': image_stage.status if image_stage else 'pending',
                'images': []
            }
            sb_data['multi_grid_image'] = {
                'template_enabled': stage_template_states.get('multi_grid_image', True),
                'status': multi_grid_stage.status if multi_grid_stage else 'pending',
                'tasks': []
            }
            sb_data['camera_movement'] = {
                'template_enabled': stage_template_states.get('camera_movement', True),
                'status': camera_stage.status if camera_stage else 'pending',
                'data': None
            }
            sb_data['video_generation'] = {
                'template_enabled': stage_template_states.get('video_generation', True),
                'status': video_stage.status if video_stage else 'pending',
                'videos': []
            }
            sb_data['image_edit'] = {
                'template_enabled': stage_template_states.get('image_edit', True),
                'status': image_edit_stage.status if image_edit_stage else 'pending',
                'results': []
            }

            if not storyboard_id:
                continue

            try:
                # 1. 整合 image_generation 数据
                if image_stage:
                    images = GeneratedImage.objects.filter(
                        storyboard_id=storyboard_id
                    ).select_related('model_provider').order_by('-created_at')

                    sb_data['image_generation']['images'] = [
                        {
                            'id': str(img.id),
                            'image_url': img.image_url,
                            'thumbnail_url': img.thumbnail_url,
                            'width': img.width,
                            'height': img.height,
                            'file_size': img.file_size,
                            'status': img.status,
                            'status_display': img.get_status_display(),
                            'model_provider': {
                                'id': str(img.model_provider.id) if img.model_provider else None,
                                'name': img.model_provider.name if img.model_provider else None,
                                'model_name': img.model_provider.model_name if img.model_provider else None,
                            } if img.model_provider else None,
                            'generation_params': img.generation_params,
                            'retry_count': img.retry_count,
                            'created_at': img.created_at.isoformat() if img.created_at else None,
                        }
                        for img in images
                    ]

                # 2. 整合 multi_grid_image 数据
                if multi_grid_stage:
                    tasks = MultiGridImageTask.objects.filter(
                        storyboard_id=storyboard_id
                    ).select_related('model_provider').prefetch_related('tiles').order_by('-created_at')

                    sb_data['multi_grid_image']['tasks'] = [
                        {
                            'id': str(task.id),
                            'source_image_url': task.source_image_url,
                            'grid_rows': task.grid_rows,
                            'grid_cols': task.grid_cols,
                            'tile_gap': task.tile_gap,
                            'outer_padding': task.outer_padding,
                            'status': task.status,
                            'model_provider': {
                                'id': str(task.model_provider.id) if task.model_provider else None,
                                'name': task.model_provider.name if task.model_provider else None,
                                'model_name': task.model_provider.model_name if task.model_provider else None,
                            } if task.model_provider else None,
                            'tiles': [
                                {
                                    'id': str(tile.id),
                                    'tile_index': tile.tile_index,
                                    'row_index': tile.row_index,
                                    'col_index': tile.col_index,
                                    'crop_box': tile.crop_box,
                                    'tile_image_url': tile.tile_image_url,
                                    'width': tile.width,
                                    'height': tile.height,
                                    'status': tile.status,
                                }
                                for tile in task.tiles.all().order_by('tile_index')
                            ],
                        }
                        for task in tasks
                    ]

                # 3. 整合 camera_movement 数据
                if camera_stage:
                    try:
                        camera = CameraMovement.objects.select_related('model_provider').get(
                            storyboard_id=storyboard_id
                        )
                        sb_data['camera_movement']['data'] = {
                            'id': str(camera.id),
                            'movement_type': camera.movement_type,
                            'movement_type_display': camera.get_movement_type_display() if camera.movement_type else None,
                            'movement_params': camera.movement_params,
                            'model_provider': {
                                'id': str(camera.model_provider.id) if camera.model_provider else None,
                                'name': camera.model_provider.name if camera.model_provider else None,
                                'model_name': camera.model_provider.model_name if camera.model_provider else None,
                            } if camera.model_provider else None,
                            'prompt_used': camera.prompt_used,
                            'generation_metadata': camera.generation_metadata,
                            'created_at': camera.created_at.isoformat() if camera.created_at else None,
                            'updated_at': camera.updated_at.isoformat() if camera.updated_at else None,
                        }
                    except CameraMovement.DoesNotExist:
                        pass

                # 4. 整合 video_generation 数据
                if video_stage:
                    videos = GeneratedVideo.objects.filter(
                        storyboard_id=storyboard_id
                    ).select_related('model_provider', 'image', 'camera_movement').order_by('-created_at')

                    sb_data['video_generation']['videos'] = [
                        {
                            'id': str(video.id),
                            'video_url': video.video_url,
                            'thumbnail_url': video.thumbnail_url,
                            'duration': video.duration,
                            'width': video.width,
                            'height': video.height,
                            'fps': video.fps,
                            'file_size': video.file_size,
                            'status': video.status,
                            'status_display': video.get_status_display(),
                            'image_id': str(video.image.id) if video.image else None,
                            'camera_movement_id': str(video.camera_movement.id) if video.camera_movement else None,
                            'model_provider': {
                                'id': str(video.model_provider.id) if video.model_provider else None,
                                'name': video.model_provider.name if video.model_provider else None,
                                'model_name': video.model_provider.model_name if video.model_provider else None,
                            } if video.model_provider else None,
                            'generation_params': video.generation_params,
                            'retry_count': video.retry_count,
                            'created_at': video.created_at.isoformat() if video.created_at else None,
                        }
                        for video in videos
                    ]


                # 5. 整合 image_edit 数据
                if image_edit_stage:
                    edited_images = EditedImage.objects.filter(
                        storyboard_id=storyboard_id
                    ).select_related('model_provider', 'multi_grid_task', 'multi_grid_tile').order_by('-created_at')

                    sb_data['image_edit']['results'] = [
                        {
                            'id': str(item.id),
                            'source_stage_type': item.source_stage_type,
                            'source_image_url': item.source_image_url,
                            'edited_image_url': item.edited_image_url,
                            'status': item.status,
                            'tile_index': item.multi_grid_tile.tile_index if item.multi_grid_tile else None,
                            'row_index': item.multi_grid_tile.row_index if item.multi_grid_tile else None,
                            'col_index': item.multi_grid_tile.col_index if item.multi_grid_tile else None,
                            'width': item.width,
                            'height': item.height,
                            'model_provider': {
                                'id': str(item.model_provider.id) if item.model_provider else None,
                                'name': item.model_provider.name if item.model_provider else None,
                                'model_name': item.model_provider.model_name if item.model_provider else None,
                            } if item.model_provider else None,
                            'generation_params': item.generation_params,
                            'generation_metadata': item.generation_metadata,
                            'created_at': item.created_at.isoformat() if item.created_at else None,
                        }
                        for item in edited_images
                    ]

            except Exception as e:
                # 记录错误但不中断处理
                import logging
                logger = logging.getLogger(__name__)
                logger.error(f"整合分镜 {storyboard_id} 的数据失败: {str(e)}", exc_info=True)

        return storyboard_domain_data

    @action(detail=True, methods=["post"])
    def execute_stage(self, request, pk=None):
        """
        执行指定阶段
        POST /api/v1/projects/projects/{id}/execute_stage/
        Body: {
            "stage_name": "rewrite",
            "input_data": {...},
            "use_streaming": false  // 可选，true=SSE流式(旧方式), false=Celery异步(默认)
        }

        模式1 (默认): Celery异步任务
        返回:
        {
            "task_id": "celery-task-id",
            "channel": "ai_story:project:xxx:stage:rewrite",
            "message": "任务已启动"
        }
        """
        project = self.get_object()
        serializer = StageExecuteSerializer(
            data=request.data, context={"project_id": str(project.id)}
        )
        serializer.is_valid(raise_exception=True)

        stage_name = serializer.validated_data["stage_name"]
        input_data = serializer.validated_data.get("input_data", {})
        if "original_topic" in input_data and "raw_text" not in input_data:
            input_data["raw_text"] = input_data["original_topic"]
        # 获取阶段
        stage = get_object_or_404(ProjectStage, project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            now = timezone.now()
            stage.status = 'skipped'
            stage.started_at = now
            stage.completed_at = now
            stage.error_message = f'{stage.get_stage_type_display()} 对应提示词模板未开启，已跳过该阶段'
            stage.save(update_fields=['status', 'started_at', 'completed_at', 'error_message'])

            return Response(
                {
                    'message': stage.error_message,
                    'skipped': True,
                    'stage': ProjectStageSerializer(stage).data,
                    'project_id': str(project.id),
                },
                status=status.HTTP_200_OK,
            )

        # 模式2: Celery异步任务 (默认，推荐)
        return self._execute_stage_async(project, stage_name, input_data)

    def _execute_stage_async(self, project, stage_name, input_data, *, retry_started_at=None):
        """
        使用Celery异步执行阶段 (推荐方式)
        """
        from apps.projects.tasks import (
            execute_image2video_stage,
            execute_llm_stage,
            execute_image_edit_stage,
            execute_multi_grid_image_stage,
            execute_text2image_stage,
        )

        def dispatch(task, **kwargs):
            if retry_started_at is None:
                return task.delay(**kwargs)
            return task.apply_async(
                kwargs=kwargs, headers={'manual_stage_retry_at': retry_started_at.isoformat()}, retry=False,
            )

        # 根据阶段类型启动对应的Celery任务
        if stage_name in ["rewrite", "asset_extraction", "storyboard", "camera_movement"]:
            # LLM类阶段
            print("execute_llm_stage", settings.CELERY_BROKER_URL, execute_llm_stage.app.conf.broker_url)
            task = dispatch(execute_llm_stage,
                project_id=str(project.id),
                stage_name=stage_name,
                input_data=input_data,
                user_id=self.request.user.id,
            )
        elif stage_name == "image_generation":
            storyboard_ids = input_data.get("storyboard_ids", None)
            force_regenerate = input_data.get("force_regenerate", False)
            task = dispatch(execute_text2image_stage,
                project_id=str(project.id),
                storyboard_ids=storyboard_ids,
                force_regenerate=force_regenerate,
                user_id=self.request.user.id,
            )
        elif stage_name == "multi_grid_image":
            storyboard_ids = input_data.get("storyboard_ids", None)
            force_regenerate = input_data.get("force_regenerate", False)
            task = dispatch(execute_multi_grid_image_stage,
                project_id=str(project.id),
                storyboard_ids=storyboard_ids,
                force_regenerate=force_regenerate,
                user_id=self.request.user.id,
                grid_rows=input_data.get("grid_rows", 2),
                grid_cols=input_data.get("grid_cols", 2),
                tile_gap=input_data.get("tile_gap", 0),
                outer_padding=input_data.get("outer_padding", 0),
            )
        elif stage_name == "image_edit":
            storyboard_ids = input_data.get("storyboard_ids", None)
            force_regenerate = input_data.get("force_regenerate", False)
            task = dispatch(execute_image_edit_stage,
                project_id=str(project.id),
                storyboard_ids=storyboard_ids,
                force_regenerate=force_regenerate,
                user_id=self.request.user.id,
                strength=input_data.get("strength", 0.35),
                width=input_data.get("width", None),
                height=input_data.get("height", None),
            )
        elif stage_name == "video_generation":
            # 图生视频阶段
            storyboard_ids = input_data.get("storyboard_ids", None)
            force_regenerate = input_data.get("force_regenerate", False)
            task = dispatch(execute_image2video_stage,
                project_id=str(project.id),
                storyboard_ids=storyboard_ids,
                force_regenerate=force_regenerate,
                user_id=self.request.user.id,
            )
        else:
            return Response(
                {"error": f"未知阶段类型: {stage_name}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 构建Redis频道名称
        channel = f"ai_story:project:{project.id}:stage:{stage_name}"
        registration_warning = {}
        try:
            self._register_project_task(project.id, task.id)
        except Exception:
            logging.getLogger(__name__).exception("Stage task %s was dispatched but registration failed", task.id)
            registration_warning = {"warning": "任务已投递，但未能登记到项目任务列表。"}

        return Response(
            {
                "task_id": task.id,
                "channel": channel,
                "stage": stage_name,
                "message": f"阶段 {stage_name} 任务已启动",
                "project_id": str(project.id),
                **registration_warning,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def _check_asset_extraction_revision(self, stage, base_revision):
        if base_revision is None:
            return
        from apps.workflows.state_service import StateConflict, fingerprint

        current_revision = fingerprint(stage.output_data)
        if base_revision != current_revision:
            raise StateConflict({
                'detail': '资产抽取结果已更新，请刷新后重新提交。',
                'current_revision': current_revision,
            })

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def apply_asset_extraction(self, request, pk=None):
        from rest_framework.fields import UUIDField
        from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
        from .models import ProjectAssetBindingChange

        project = self.get_object()
        get_object_or_404(Project.objects.select_for_update(), pk=project.pk, user=request.user)
        request_items = request.data.get('items') or []
        request_id = request.data.get('request_id')
        base_revision = request.data.get('base_revision')
        if request_id is not None:
            request_id = UUIDField().run_validation(request_id)
            intent = ['apply_asset_extraction', request_items]
            if base_revision is not None:
                intent.append(base_revision)
            digest = fingerprint(intent)
            previous = ProjectAssetBindingChange.objects.filter(project=project, request_id=request_id).first()
            if previous:
                self._check_asset_receipt_user(previous, request.user)
                if previous.fingerprint != digest:
                    raise StateConflict('request_id 已用于其他资产绑定请求。')
                return Response(previous.result)
        stage = get_object_or_404(ProjectStage.objects.select_for_update(), project=project, stage_type='asset_extraction')
        self._check_asset_extraction_revision(stage, base_revision)
        output_data = stage.output_data or {}
        stage_items = output_data.get('items') or []

        stage_item_map = {item.get('temp_id'): dict(item) for item in stage_items if item.get('temp_id')}
        accessible_assets = {
            str(asset.id): asset
            for asset in self._get_accessible_assets(request.user)
        }

        results = []
        for entry in request_items:
            temp_id = entry.get('temp_id')
            action = entry.get('action')
            stage_item = stage_item_map.get(temp_id)
            if not stage_item or action not in {'bind_existing', 'create_new', 'overwrite_existing', 'skip'}:
                continue

            stage_item['selected_action'] = action
            stage_item['selected_asset_id'] = entry.get('asset_id')
            result_entry = {'temp_id': temp_id, 'action': action, 'status': 'skipped'}

            if action == 'skip':
                result_entry['status'] = 'skipped'
                results.append(result_entry)
                stage_item_map[temp_id] = stage_item
                continue

            if action in {'bind_existing', 'overwrite_existing'}:
                asset_id = str(entry.get('asset_id') or '')
                asset = accessible_assets.get(asset_id)
                if not asset:
                    result_entry['status'] = 'error'
                    result_entry['error'] = '指定资产不存在或无权限访问'
                    results.append(result_entry)
                    stage_item_map[temp_id] = stage_item
                    continue

                if action == 'overwrite_existing':
                    asset.key = entry.get('asset', {}).get('key') or stage_item.get('key') or asset.key
                    asset.group = entry.get('asset', {}).get('group') or stage_item.get('group') or asset.group
                    asset.description = entry.get('asset', {}).get('description') or asset.description
                    asset.variable_type = entry.get('asset', {}).get('variable_type') or stage_item.get('variable_type') or asset.variable_type
                    stage_value = entry.get('asset', {}).get('value', stage_item.get('value'))
                    asset.value = json.dumps(stage_value, ensure_ascii=False) if asset.variable_type == 'json' else str(stage_value or '')
                    asset.save()

                self._ensure_project_asset_binding(project, asset)
                stage_item['selected_asset_id'] = str(asset.id)
                stage_item['match_status'] = 'matched'
                result_entry['status'] = 'applied'
                result_entry['asset'] = self._serialize_asset_choice(asset)
                results.append(result_entry)
                stage_item_map[temp_id] = stage_item
                continue

            if action == 'create_new':
                asset_payload = entry.get('asset') or {}
                key = asset_payload.get('key') or stage_item.get('key')
                variable_type = asset_payload.get('variable_type') or stage_item.get('variable_type') or 'json'
                value = asset_payload.get('value', stage_item.get('value'))
                asset = GlobalVariable.objects.create(
                    key=key,
                    value=json.dumps(value, ensure_ascii=False) if variable_type == 'json' else str(value or ''),
                    variable_type=variable_type,
                    scope='user',
                    group=asset_payload.get('group') or stage_item.get('group') or '',
                    description=asset_payload.get('description') or '从资产抽取节点生成',
                    created_by=request.user,
                    is_active=True,
                )
                self._ensure_project_asset_binding(project, asset)
                stage_item['selected_asset_id'] = str(asset.id)
                stage_item['match_status'] = 'matched'
                result_entry['status'] = 'applied'
                result_entry['asset'] = self._serialize_asset_choice(asset)
                results.append(result_entry)
                stage_item_map[temp_id] = stage_item

        output_data['items'] = [stage_item_map.get(item.get('temp_id'), item) for item in stage_items]
        output_data['updated_at'] = timezone.now().isoformat()
        stage.output_data = output_data
        stage.save(update_fields=['output_data'])

        result = {
            'message': '资产抽取结果已应用',
            'results': results,
            'stage': ProjectStageSerializer(stage).data,
            'bindings': self._serialize_asset_binding_results(project),
        }
        if request_id is not None:
            ProjectAssetBindingChange.objects.create(
                project=project, request_id=request_id, fingerprint=digest, result=json_snapshot(result),
                submitter_id=str(request.user.pk),
            )
        return Response(result)

    @action(detail=True, methods=['patch'])
    @transaction.atomic
    def asset_extraction_item(self, request, pk=None):
        from rest_framework.fields import UUIDField
        from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
        from .models import ProjectAssetBindingChange

        project = self.get_object()
        temp_id = request.data.get('temp_id')

        if not temp_id:
            return Response({'error': '缺少 temp_id'}, status=status.HTTP_400_BAD_REQUEST)

        editable_fields = [
            'key', 'label', 'group', 'variable_type', 'value', 'description', 'generation_prompt',
            'selected_action', 'selected_asset_id',
        ]
        edits = {field: request.data[field] for field in editable_fields if field in request.data}
        base_revision = request.data.get('base_revision')
        request_id = request.data.get('request_id')
        get_object_or_404(Project.objects.select_for_update(), pk=project.pk, user=request.user)
        if request_id is not None:
            request_id = UUIDField().run_validation(request_id)
            digest = fingerprint(['asset_extraction_item', temp_id, base_revision, edits])
            previous = ProjectAssetBindingChange.objects.filter(project=project, request_id=request_id).first()
            if previous is not None:
                self._check_asset_receipt_user(previous, request.user)
                if previous.fingerprint != digest:
                    raise StateConflict('request_id 已用于其他资产请求。')
                return Response(previous.result)

        stage = get_object_or_404(ProjectStage.objects.select_for_update(), project=project, stage_type='asset_extraction')
        self._check_asset_extraction_revision(stage, base_revision)
        output_data, items, item_index, item = self._extract_asset_item(stage, temp_id)
        if item is None:
            return Response({'error': '未找到对应的抽取项'}, status=status.HTTP_404_NOT_FOUND)

        item.update(edits)
        self._persist_asset_item(stage, output_data, items, item_index, item)

        result = {
            'message': '抽取项已更新',
            'item': item,
            'stage': ProjectStageSerializer(stage).data,
        }
        if request_id is not None:
            ProjectAssetBindingChange.objects.create(
                project=project, request_id=request_id, fingerprint=digest, result=json_snapshot(result),
                submitter_id=str(request.user.pk),
            )
        return Response(result)

    @action(detail=True, methods=['get'], url_path='asset-request-receipt', filter_backends=[])
    def asset_request_receipt(self, request, pk=None):
        from django.db.models import Case, Value, When
        from django.db.models.fields.json import KeyTransform
        from rest_framework.fields import UUIDField
        from apps.models.audit import visible_usage_logs
        from .models import ProjectAssetBindingChange

        project = self.get_object()
        request_id = UUIDField().run_validation(request.query_params.get('request_id'))
        receipt = get_object_or_404(ProjectAssetBindingChange, project=project, request_id=request_id)
        self._check_asset_receipt_user(receipt, request.user)
        result = receipt.result
        calls = []
        if not result or receipt.preview_context:
            logs = visible_usage_logs(request.user).filter(
                project_id=project.pk, source='api', stage_type='asset_extraction',
                request_data__context__request_id=str(request_id),
            ).order_by('-created_at', '-pk')
            calls = list(logs.annotate(
                task_id=KeyTransform('task_id', KeyTransform('metadata', 'response_data')),
                provider_status=KeyTransform('provider_status', KeyTransform('metadata', 'response_data')),
                provider_status_confirmed=Case(
                    When(response_data__metadata__provider_status_confirmed=True, then=Value(True)),
                    default=Value(False),
                ),
                outcome_unknown=Case(
                    When(response_data__metadata__outcome_unknown=True, then=Value(True)),
                    default=Value(False),
                ),
            ).values(
                'id', 'status', 'cost_source', 'outcome_unknown', 'task_id',
                'provider_status', 'provider_status_confirmed', 'cost', 'cost_unit',
            )[:10])
            for call in calls:
                if call['task_id'] is None:
                    del call['task_id']
                if call['provider_status'] is None:
                    del call['provider_status']
                    del call['provider_status_confirmed']
                if call['cost'] is None:
                    del call['cost']
                    del call['cost_unit']
                else:
                    call['cost'] = str(call['cost'])
        return Response({
            'request_id': str(receipt.request_id),
            'accepted_at': receipt.created_at.isoformat(),
            'status': 'completed' if result else 'pending',
            'http_status': result.get('http_status', status.HTTP_200_OK) if result else None,
            'result': result.get('body', result) if result else None,
            'model_calls': calls,
        }, headers={'Cache-Control': 'private, no-store'})

    @staticmethod
    def _check_asset_receipt_user(receipt, user):
        from django.http import Http404

        if not receipt.belongs_to_submitter(user):
            raise Http404

    @action(detail=True, methods=['post'])
    def asset_extraction_generate_image(self, request, pk=None):
        from rest_framework.fields import UUIDField
        from apps.models.audit import audit_context
        from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
        from .models import ProjectAssetBindingChange

        project = self.get_object()
        temp_id = request.data.get('temp_id')
        prompt = (request.data.get('prompt') or '').strip()

        if not temp_id:
            return Response({'error': '缺少 temp_id'}, status=status.HTTP_400_BAD_REQUEST)
        if not prompt:
            return Response({'error': '缺少生成提示词'}, status=status.HTTP_400_BAD_REQUEST)

        base_revision = request.data.get('base_revision')
        request_id = request.data.get('request_id')
        receipt = None

        def replay(saved):
            self._check_asset_receipt_user(saved, request.user)
            if saved.fingerprint != digest:
                raise StateConflict('request_id 已用于其他资产请求。')
            if not saved.result:
                raise StateConflict('图片预览请求已受理，结果尚未确认。')
            if 'http_status' in saved.result:
                return Response(saved.result['body'], status=saved.result['http_status'])
            return Response(saved.result)

        def fail(message, http_status):
            body = {'error': message}
            if receipt is not None:
                saved = ProjectAssetBindingChange.objects.filter(pk=receipt.pk, result={}).update(
                    result={'body': body, 'http_status': http_status}, preview_check_at=None,
                )
                if not saved:
                    return replay(ProjectAssetBindingChange.objects.get(pk=receipt.pk))
            return Response(body, status=http_status)

        if request_id is not None:
            request_id = UUIDField().run_validation(request_id)
            digest = fingerprint(['asset_extraction_generate_image', temp_id, prompt, base_revision])
            previous = ProjectAssetBindingChange.objects.filter(project=project, request_id=request_id).first()
            if previous:
                return replay(previous)
        stage = get_object_or_404(ProjectStage, project=project, stage_type='asset_extraction')
        self._check_asset_extraction_revision(stage, base_revision)
        _, _, _, item = self._extract_asset_item(stage, temp_id)
        if item is None:
            return Response({'error': '未找到对应的抽取项'}, status=status.HTTP_404_NOT_FOUND)

        provider = self._get_project_image_provider(project)
        if not provider:
            return Response({'error': '未配置可用的文生图模型'}, status=status.HTTP_400_BAD_REQUEST)

        client = create_ai_client_for_user(provider, user=request.user)
        width = int(provider.extra_config.get('width', 1024)) if provider.extra_config else 1024
        height = int(provider.extra_config.get('height', 1024)) if provider.extra_config else 1024

        if request_id is not None:
            with transaction.atomic():
                get_object_or_404(
                    Project.objects.select_for_update(), pk=project.pk, user=request.user, user__is_active=True,
                )
                receipt, created = ProjectAssetBindingChange.objects.get_or_create(
                    project=project, request_id=request_id,
                    defaults={'fingerprint': digest, 'result': {}, 'submitter_id': str(request.user.pk)},
                )
                if not created:
                    return replay(receipt)
                current_stage = get_object_or_404(ProjectStage.objects.select_for_update(), pk=stage.pk)
                self._check_asset_extraction_revision(current_stage, base_revision)
                if current_stage.completed_at != stage.completed_at or self._extract_asset_item(current_stage, temp_id)[3] != item:
                    raise StateConflict('资产抽取阶段或抽取项已更新，请刷新后重新生成。')
                receipt.preview_context = {
                    'stage_id': str(current_stage.pk),
                    'stage_completed_at': (
                        current_stage.completed_at.isoformat() if current_stage.completed_at else None
                    ),
                    'temp_id': temp_id,
                    'item_fingerprint': fingerprint(item),
                    'prompt': prompt,
                    'user_id': str(request.user.pk),
                    'provider_id': str(provider.pk),
                }
                receipt.save(update_fields=['preview_context'])

        with audit_context(
            user_id=request.user.pk, project_id=str(project.pk), source='api',
            stage_type='asset_extraction', request_id=str(request_id) if request_id else None,
        ):
            try:
                response = client.generate(
                    api_url=provider.api_url,
                    model=provider.model_name,
                    prompt=prompt,
                    ratio='1:1',
                    resolution='2k',
                    width=width,
                    height=height,
                )
            except requests.exceptions.RequestException:
                if receipt is None:
                    raise
                return replay(ProjectAssetBindingChange.objects.get(pk=receipt.pk))

        images = response.data if hasattr(response, 'data') else None
        if receipt is not None and (getattr(response, 'metadata', None) or {}).get('outcome_unknown'):
            return replay(ProjectAssetBindingChange.objects.get(pk=receipt.pk))
        if isinstance(images, dict):
            images = [images]
        if not response or not getattr(response, 'success', False):
            return fail(getattr(response, 'error', None) or '文生图生成失败', status.HTTP_400_BAD_REQUEST)

        if not isinstance(images, list) or not images:
            return fail('供应商响应缺少可用的图片地址。', status.HTTP_502_BAD_GATEWAY)
        image = images[0]
        if not isinstance(image, dict) or not isinstance(image.get('url'), str) or not image['url'].strip():
            return fail('供应商响应缺少可用的图片地址。', status.HTTP_502_BAD_GATEWAY)

        from .asset_preview import save_preview

        provider_info = {
            'id': str(provider.id),
            'name': provider.name,
            'model_name': provider.model_name,
        }
        with transaction.atomic():
            get_object_or_404(
                Project.objects.select_for_update(), pk=project.pk, user=request.user, user__is_active=True,
            )
            current_stage = ProjectStage.objects.select_for_update().filter(pk=stage.pk).first()
            if receipt is not None:
                receipt = ProjectAssetBindingChange.objects.select_for_update().get(pk=receipt.pk)
                if receipt.result:
                    return replay(receipt)
            if current_stage is None or current_stage.completed_at != stage.completed_at:
                return fail('图片已生成，但资产抽取阶段已更新。请刷新后核对。', status.HTTP_409_CONFLICT)
            target = self._extract_asset_item(current_stage, temp_id)
            if target[3] != item:
                return fail('图片已生成，但抽取项已修改。请刷新后核对。', status.HTTP_409_CONFLICT)
            result = save_preview(current_stage, target, image, prompt, provider_info)
            if receipt is not None:
                receipt.result = json_snapshot(result)
                receipt.preview_check_at = None
                receipt.save(update_fields=['result', 'preview_check_at'])
        return Response(result)

    @action(detail=True, methods=['post'])
    def asset_extraction_confirm_image(self, request, pk=None):
        from rest_framework.fields import UUIDField
        from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
        from .models import ProjectAssetBindingChange

        project = self.get_object()
        temp_id = request.data.get('temp_id')
        base_revision = request.data.get('base_revision')
        request_id = request.data.get('request_id')

        if not temp_id:
            return Response({'error': '缺少 temp_id'}, status=status.HTTP_400_BAD_REQUEST)

        def read_receipt():
            previous = ProjectAssetBindingChange.objects.filter(project=project, request_id=request_id).first()
            if previous is not None:
                self._check_asset_receipt_user(previous, request.user)
                if previous.fingerprint != digest:
                    raise StateConflict('request_id 已用于其他资产请求。')
                return Response(previous.result)

        if request_id is not None:
            request_id = UUIDField().run_validation(request_id)
            intent = {key: request.data.get(key) for key in (
                'temp_id', 'base_revision', 'key', 'value', 'group', 'description',
            )}
            digest = fingerprint(['asset_extraction_confirm_image', intent])
            previous_response = read_receipt()
            if previous_response is not None:
                return previous_response

        stage = get_object_or_404(ProjectStage, project=project, stage_type='asset_extraction')
        self._check_asset_extraction_revision(stage, base_revision)
        _, _, _, item = self._extract_asset_item(stage, temp_id)
        if item is None:
            return Response({'error': '未找到对应的抽取项'}, status=status.HTTP_404_NOT_FOUND)

        preview = item.get('generated_image_preview') or {}
        preview_url = preview.get('url')
        if not preview_url:
            return Response({'error': '当前抽取项没有可确认的图片预览'}, status=status.HTTP_400_BAD_REQUEST)

        asset_key = (request.data.get('key') or item.get('key') or '').strip()
        if not asset_key:
            return Response({'error': '资产键不能为空'}, status=status.HTTP_400_BAD_REQUEST)

        existing_asset = GlobalVariable.objects.filter(
            key=asset_key,
            created_by=request.user,
            scope='user',
        ).first()
        if existing_asset:
            return Response({'error': f'资产键 {asset_key} 已存在，请先修改资产键'}, status=status.HTTP_400_BAD_REQUEST)

        image_file = self._build_image_asset_file(preview_url)
        with transaction.atomic():
            get_object_or_404(
                Project.objects.select_for_update(), pk=project.pk, user=request.user, user__is_active=True,
            )
            if request_id is not None:
                previous_response = read_receipt()
                if previous_response is not None:
                    return previous_response
            current_stage = ProjectStage.objects.select_for_update().filter(pk=stage.pk).first()
            if current_stage is None or current_stage.completed_at != stage.completed_at:
                return Response({'error': '资产抽取阶段已更新，请刷新后重新确认。'},
                                status=status.HTTP_409_CONFLICT)
            self._check_asset_extraction_revision(current_stage, base_revision)
            output_data, items, item_index, current_item = self._extract_asset_item(current_stage, temp_id)
            if current_item != item:
                return Response({'error': '抽取项或图片预览已更新，请刷新后重新确认。'},
                                status=status.HTTP_409_CONFLICT)
            stage, item = current_stage, current_item
            if GlobalVariable.objects.filter(key=asset_key, created_by=request.user, scope='user').exists():
                return Response({'error': f'资产键 {asset_key} 已存在，请先修改资产键'},
                                status=status.HTTP_400_BAD_REQUEST)

            asset = GlobalVariable(
                key=asset_key,
                value=(request.data.get('value') or item.get('generation_prompt') or item.get('value') or '').strip(),
                variable_type='image',
                scope='user',
                group=(request.data.get('group') or item.get('group') or '图片资产').strip(),
                description=(request.data.get('description') or item.get('description') or f'从资产抽取节点确认生成：{item.get("label") or asset_key}').strip(),
                created_by=request.user,
                is_active=True,
            )
            asset.image_file.save(image_file.name, image_file, save=False)
            asset.save()

            self._ensure_project_asset_binding(project, asset)

            candidates = item.get('candidates') or []
            candidates.insert(0, {
                'asset_id': str(asset.id),
                'key': asset.key,
                'group': asset.group,
                'description': asset.description,
                'variable_type': asset.variable_type,
                'scope': asset.scope,
                'scope_display': asset.get_scope_display(),
            })
            item['candidates'] = candidates[:4]
            item['selected_asset_id'] = str(asset.id)
            item['selected_action'] = 'bind_existing'
            item['variable_type'] = 'image'
            item['match_status'] = 'matched'
            item['confirmed_image_asset'] = self._serialize_asset_choice(asset)
            self._persist_asset_item(stage, output_data, items, item_index, item)

            result = {
                'message': '图片资产已创建并绑定',
                'asset': GlobalVariableListSerializer(asset, context=self.get_serializer_context()).data,
                'item': item,
                'stage': ProjectStageSerializer(stage).data,
                'bindings': self._serialize_asset_binding_results(project),
            }
            if request_id is not None:
                ProjectAssetBindingChange.objects.create(
                    project=project, request_id=request_id, fingerprint=digest, result=json_snapshot(result),
                    submitter_id=str(request.user.pk),
                )
        return Response(result)

    @action(detail=True, methods=['get'])
    def asset_extraction_assets(self, request, pk=None):
        queryset = self._get_accessible_assets(request.user)
        serializer = GlobalVariableListSerializer(queryset, many=True, context=self.get_serializer_context())
        return Response({'results': serializer.data, 'count': len(serializer.data)})

    @action(detail=True, methods=["get"])
    def task_status(self, request, pk=None):
        """
        获取Celery任务状态
        GET /api/v1/projects/{id}/task-status/?task_id=xxx

        返回:
        {
            "task_id": "xxx",
            "state": "PENDING|STARTED|SUCCESS|FAILURE|RETRY",
            "result": {...},
            "info": {...}
        }
        """
        project = self.get_object()
        task_id = request.query_params.get("task_id")

        if not task_id:
            return Response(
                {"error": "缺少task_id参数"}, status=status.HTTP_400_BAD_REQUEST
            )

        # 获取Celery任务结果
        task_result = AsyncResult(task_id)

        response_data = {
            "task_id": task_id,
            "state": task_result.state,
            "project_id": str(project.id),
        }

        if task_result.state == "PENDING":
            response_data["info"] = "任务等待执行"
        elif task_result.state == "STARTED":
            response_data["info"] = "任务正在执行"
        elif task_result.state == "SUCCESS":
            response_data["result"] = task_result.result
            response_data["info"] = "任务执行成功"
        elif task_result.state == "FAILURE":
            response_data["error"] = str(task_result.info)
            response_data["info"] = "任务执行失败"
        elif task_result.state == "RETRY":
            response_data["info"] = "任务正在重试"
        else:
            response_data["info"] = task_result.info

        return Response(response_data)

    @action(detail=True, methods=["post"])
    def retry_stage(self, request, pk=None):
        """
        重试失败的阶段
        POST /api/v1/projects/{id}/retry-stage/
        Body: {"stage_name": "rewrite"}
        """
        project = self.get_object()
        serializer = StageRetrySerializer(
            data=request.data, context={"project_id": str(project.id)}
        )
        serializer.is_valid(raise_exception=True)

        stage_name = serializer.validated_data["stage_name"]
        stage = get_object_or_404(ProjectStage, project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            return Response({'error': '阶段提示词模板未开启。'}, status=409)
        started_at = timezone.now()
        claimed = ProjectStage.objects.filter(
            pk=stage.pk, status='failed', retry_count__lt=F('max_retries'),
        ).update(
            retry_count=F('retry_count') + 1, status='processing',
            error_message='', started_at=started_at,
        )
        if not claimed:
            return Response({'error': '阶段当前不可重试，请刷新状态。'}, status=409)
        try:
            response = self._execute_stage_async(
                project, stage_name, stage.input_data or {}, retry_started_at=started_at,
            )
        except Exception:
            ProjectStage.objects.filter(
                pk=stage.pk, status='processing', started_at=started_at,
            ).update(status='failed', error_message='阶段任务投递未确认，请核对队列状态。')
            stage.refresh_from_db()
            return Response({
                'error': '阶段任务投递未确认，请核对队列状态。',
                'stage': ProjectStageSerializer(stage).data,
            }, status=503)
        stage.refresh_from_db()
        response.data['stage'] = ProjectStageSerializer(stage).data
        return response

    @action(detail=True, methods=["post"])
    def pause(self, request, pk=None):
        """
        暂停项目
        POST /api/v1/projects/{id}/pause/
        """
        project = self.get_object()

        try:
            result = request_project_pause(project.pk) or {}
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if result.get('failed_task_ids') or result.get('registry_unavailable'):
            return Response({
                **result,
                'error': '暂停请求已保存，后台将重试确认任务状态。',
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        if 'project' not in result:
            return Response({
                **result,
                'message': '暂停请求已保存，等待任务进入终态。',
            }, status=status.HTTP_202_ACCEPTED)

        project = result['project']

        return Response(
            {
                "message": "项目已暂停",
                "project": ProjectDetailSerializer(project).data,
                "revoked_task_ids": result['revoked_task_ids'],
            }
        )

    @action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        """
        恢复暂停的项目
        POST /api/v1/projects/{id}/resume/
        """
        project = self.get_object()

        if project.status != "paused":
            return Response(
                {"error": "只有暂停的项目才能恢复"}, status=status.HTTP_400_BAD_REQUEST
            )

        if not project.series_id:
            return self._start_pipeline_directly(project)

        queue_result = enqueue_episode_task(
            project=project,
            created_by=request.user,
            task_type='pipeline',
        )
        queue_task = queue_result['queue_task']
        channel = f"ai_story:project:{project.id}:pipeline"

        return Response(
            {
                "message": "项目已恢复并重新加入队列" if not queue_result['started'] else "项目已恢复",
                "project": ProjectDetailSerializer(project).data,
                "task_id": queue_task.celery_task_id or None,
                "queue_task_id": str(queue_task.id),
                "queue_status": queue_task.status,
                "queue_position": queue_result['queue_position'],
                "channel": channel,
                "project_id": str(project.id),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=["post"])
    def rollback_stage(self, request, pk=None):
        """
        回滚到指定阶段
        POST /api/v1/projects/{id}/rollback-stage/
        Body: {"stage_name": "rewrite"}
        """
        project = self.get_object()
        stage_name = request.data.get("stage_name")

        if not stage_name:
            return Response(
                {"error": "缺少阶段名称"}, status=status.HTTP_400_BAD_REQUEST
            )

        stage = get_object_or_404(ProjectStage, project=project, stage_type=stage_name)

        # 重置该阶段及后续阶段
        stage_order = get_project_stage_order(get_stage_template_states(project))
        current_index = stage_order.index(stage_name)

        # 重置当前及后续阶段
        for stage_type in stage_order[current_index:]:
            ProjectStage.objects.filter(project=project, stage_type=stage_type).update(
                status="pending",
                output_data={},
                error_message="",
                retry_count=0,
                started_at=None,
                completed_at=None,
            )

        # 更新项目状态
        project.status = "draft"
        project.save()

        return Response(
            {
                "message": f"已回滚到阶段 {stage.get_stage_type_display()}",
                "project": ProjectDetailSerializer(project).data,
            }
        )

    @action(detail=True, methods=["get"])
    def model_config(self, request, pk=None):
        """
        获取项目模型配置
        GET /api/v1/projects/{id}/model-config/
        """
        project = self.get_object()
        config, created = ProjectModelConfig.objects.get_or_create(project=project)
        serializer = ProjectModelConfigSerializer(config)
        return Response(serializer.data)

    @action(detail=True, methods=["patch"])
    def update_model_config(self, request, pk=None):
        """
        更新项目模型配置
        PATCH /api/v1/projects/{id}/update-model-config/
        """
        project = self.get_object()
        config, created = ProjectModelConfig.objects.get_or_create(project=project)
        serializer = ProjectModelConfigSerializer(
            config, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    @action(detail=True, methods=["post"])
    def save_as_template(self, request, pk=None):
        """
        将项目保存为模板
        POST /api/v1/projects/{id}/save-as-template/
        Body: {"template_name": "我的模板", "include_model_config": true}
        """
        project = self.get_object()
        serializer = ProjectTemplateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        template_name = serializer.validated_data["template_name"]
        include_model_config = serializer.validated_data["include_model_config"]

        # TODO: 实现模板保存逻辑
        # 1. 复制项目基本信息
        # 2. 复制提示词集配置
        # 3. 如果include_model_config=True,复制模型配置
        # 4. 保存为可复用模板

        return Response(
            {
                "message": f"项目已保存为模板: {template_name}",
                "template_name": template_name,
            }
        )

    @action(detail=True, methods=["post"])
    def export(self, request, pk=None):
        """
        导出项目(合成视频、生成字幕)
        POST /api/v1/projects/{id}/export/
        Body: {"include_subtitles": true, "video_format": "mp4"}
        """
        project = self.get_object()

        if project.status != "completed":
            return Response(
                {"error": "只有完成的项目才能导出"}, status=status.HTTP_400_BAD_REQUEST
            )

        include_subtitles = request.data.get("include_subtitles", True)
        video_format = request.data.get("video_format", "mp4")

        # TODO: 实现视频导出逻辑
        # 1. 获取所有生成的视频片段
        # 2. 按分镜顺序合成完整视频
        # 3. 如果include_subtitles=True,生成并嵌入字幕
        # 4. 返回下载链接

        return Response(
            {
                "message": "导出任务已创建",
                "export_id": "TODO",
                "status": "processing",
            }
        )

    @action(detail=False, methods=["get"])
    def statistics(self, request):
        """
        获取项目统计信息
        GET /api/v1/projects/statistics/
        """
        user = request.user
        projects = Project.objects.filter(user=user)

        stats = {
            "total_projects": projects.count(),
            "draft_projects": projects.filter(status="draft").count(),
            "processing_projects": projects.filter(status="processing").count(),
            "completed_projects": projects.filter(status="completed").count(),
            "failed_projects": projects.filter(status="failed").count(),
            "paused_projects": projects.filter(status="paused").count(),
        }

        return Response(stats)

    @action(detail=True, methods=["patch"])
    @transaction.atomic
    def update_stage_data(self, request, pk=None):
        """
        更新指定阶段的输入/输出数据
        PATCH /api/v1/projects/{id}/update-stage-data/
        Body: {
            "stage_name": "rewrite",
            "input_data": {...},
            "output_data": {...}
        }
        """
        from rest_framework.fields import UUIDField
        from apps.workflows.state_service import StateConflict, fingerprint, json_snapshot
        from .models import ProjectAssetBindingChange

        project = self.get_object()
        stage_name = request.data.get("stage_name")

        if not stage_name:
            return Response(
                {"error": "缺少阶段名称"}, status=status.HTTP_400_BAD_REQUEST
            )

        changes = {field: request.data[field] for field in ('input_data', 'output_data') if field in request.data}
        replaces_asset_output = stage_name == 'asset_extraction' and 'output_data' in changes
        base_revision = request.data.get('base_revision')
        request_id = request.data.get('request_id') if replaces_asset_output else None
        if stage_name == 'asset_extraction' and changes:
            get_object_or_404(Project.objects.select_for_update(), pk=project.pk, user=request.user)
        if request_id is not None:
            request_id = UUIDField().run_validation(request_id)
            digest = fingerprint(['update_asset_stage_data', base_revision, changes])
            previous = ProjectAssetBindingChange.objects.filter(project=project, request_id=request_id).first()
            if previous is not None:
                self._check_asset_receipt_user(previous, request.user)
                if previous.fingerprint != digest:
                    raise StateConflict('request_id 已用于其他资产请求。')
                return Response(previous.result)

        try:
            stage = ProjectStage.objects.select_for_update().get(
                project=project, stage_type=stage_name,
            )
        except ProjectStage.DoesNotExist:
            return Response(
                {"error": f"阶段 {stage_name} 不存在"}, status=status.HTTP_404_NOT_FOUND
            )

        if replaces_asset_output:
            self._check_asset_extraction_revision(stage, base_revision)
        if changes:
            for field, value in changes.items():
                setattr(stage, field, value)
            stage.save(update_fields=list(changes))
            stage.refresh_from_db()

        result = {
            "message": f"阶段 {stage.get_stage_type_display()} 数据已更新",
            "stage": ProjectStageSerializer(stage).data,
        }
        if request_id is not None:
            ProjectAssetBindingChange.objects.create(
                project=project, request_id=request_id, fingerprint=digest, result=json_snapshot(result),
                submitter_id=str(request.user.pk),
            )
        return Response(result)

    @action(detail=True, methods=["patch"])
    def update_rewrite(self, request, pk=None):
        """
        更新文案改写内容
        PATCH /api/v1/projects/projects/{id}/update_rewrite/
        Body: {
            "rewritten_text": "...",
            "original_text": "..."  # 可选
        }
        """
        project = self.get_object()
        rewritten_text = request.data.get("rewritten_text", None)

        if rewritten_text is None:
            return Response(
                {"error": "缺少 rewritten_text"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.content.rewrite_service import submit_rewrite

        payload = {key: request.data[key] for key in (
            'original_text', 'rewritten_text', 'base_revision', 'request_id',
        ) if key in request.data}
        return Response({'message': '文案改写已更新', 'rewrite': submit_rewrite(project, payload)})

    @action(detail=True, methods=['get'], url_path='rewrite')
    def rewrite_state(self, request, pk=None):
        from apps.content.models import ContentRewrite

        project = self.get_object()
        rewrite = ContentRewrite.objects.filter(project=project).values(
            'id', 'original_text', 'rewritten_text', 'updated_at',
        ).first()
        if rewrite is None:
            return Response({'revision': None, 'document': None})
        return Response({
            'revision': rewrite['updated_at'].isoformat(),
            'document': {
                'id': str(rewrite['id']),
                'original_text': rewrite['original_text'],
                'rewritten_text': rewrite['rewritten_text'],
            },
        })

    @action(detail=True, methods=['get'], url_path='rewrite/events')
    def rewrite_events(self, request, pk=None):
        from apps.content.models import ContentRewriteEvent
        from apps.workflows.native_state_views import event_page

        project = self.get_object()
        events = ContentRewriteEvent.objects.filter(rewrite__project=project)
        return event_page(request, events, lambda event: {
            'kind': 'rewrite_updated',
            'rewrite_id': str(event.rewrite_id),
            'revision': event.revision.isoformat(),
        })

    @action(detail=True, methods=["patch"])
    def update_storyboard(self, request, pk=None):
        """
        更新分镜内容
        PATCH /api/v1/projects/projects/{id}/update_storyboard/
        Body: {
            "storyboard_id": "...",
            "scene_description": "...",
            "narration_text": "...",
            "image_prompt": "...",
            "duration_seconds": 3.0
        }
        """
        project = self.get_object()
        storyboard_id = request.data.get("storyboard_id")

        if not storyboard_id:
            return Response(
                {"error": "缺少 storyboard_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from rest_framework.fields import UUIDField
        storyboard_id = UUIDField().run_validation(storyboard_id)

        allowed_fields = [
            "scene_description",
            "narration_text",
            "image_prompt",
            "duration_seconds",
        ]

        updates = {}
        for field in allowed_fields:
            if field in request.data:
                updates[field] = request.data[field]

        if not updates:
            return Response(
                {"error": "未提供可更新的字段"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .storyboard_state import patch_storyboard
        state = patch_storyboard(request.user, project.pk, storyboard_id, updates,
                                 request.data.get('base_revision'), request.data.get('request_id'))
        return Response({"message": "分镜已更新", **state})

    @action(detail=True, methods=["patch"])
    @transaction.atomic
    def update_camera_movement(self, request, pk=None):
        """
        更新运镜参数
        PATCH /api/v1/projects/projects/{id}/update_camera_movement/
        Body: {
            "camera_id": "...",
            "movement_type": "...",
            "movement_params": {...}
        }
        """
        from apps.content.models import CameraMovement
        from apps.workflows.state_service import fingerprint
        from .storyboard_state import owned_project, record_system_change, save_camera_movement, snapshot

        project = self.get_object()
        project = owned_project(request.user, project.pk)
        camera_id = request.data.get("camera_id")

        if not camera_id:
            return Response(
                {"error": "缺少 camera_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        camera = get_object_or_404(
            CameraMovement,
            id=camera_id,
            storyboard__project=project,
        )

        allowed_fields = [
            "movement_type",
            "movement_params",
        ]

        updates = {}
        for field in allowed_fields:
            if field in request.data:
                updates[field] = request.data[field]

        if not updates:
            return Response(
                {"error": "未提供可更新的字段"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        before = snapshot(project)
        camera = save_camera_movement(camera.storyboard, updates)
        record_system_change(project, before, request_id=f'camera-edit:{uuid.uuid4().hex}',
                             digest=fingerprint(updates), record_unchanged=False)

        return Response(
            {
                "message": "运镜参数已更新",
                "camera_movement": {
                    "id": str(camera.id),
                    "movement_type": camera.movement_type,
                    "movement_params": camera.movement_params,
                    "updated_at": camera.updated_at.isoformat() if camera.updated_at else None,
                },
            }
        )

    @action(detail=True, methods=["post"])
    def retry_pipeline(self, request, pk=None):
        """
        重新发起当前分集的完整流程任务。
        POST /api/v1/projects/{id}/retry_pipeline/
        """
        project = self.get_object()

        if project.status == 'processing':
            return Response(
                {"error": "当前分集正在执行中，无需重试"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project.stages.exclude(status='completed').update(
            status='pending',
            error_message='',
            started_at=None,
            completed_at=None,
        )
        project.completed_at = None
        project.save(update_fields=['completed_at', 'updated_at'])

        return self.run_pipeline(request, pk=pk)

    @action(detail=True, methods=["post"])
    def force_release_queue(self, request, pk=None):
        """
        手动释放当前分集的队列任务。
        POST /api/v1/projects/{id}/force_release_queue/
        """
        project = self.get_object()
        reason = request.data.get('reason', '').strip()
        queue_task = force_release_queue_task(project, reason=reason)

        if not queue_task:
            return Response(
                {"error": "当前分集没有可释放的队列任务"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project.refresh_from_db()
        return Response(
            {
                "message": "队列任务已释放",
                "queue_task_id": str(queue_task.id),
                "queue_status": queue_task.status,
                "project": ProjectDetailSerializer(project).data,
            }
        )

    @action(detail=True, methods=["post"])
    def run_pipeline(self, request, pk=None):
        """
        运行完整工作流（同一作品下按分集串行排队）
        POST /api/v1/projects/{id}/run_pipeline/
        """
        project = self.get_object()

        if not project.series_id:
            return self._start_pipeline_directly(project)

        queue_result = enqueue_episode_task(
            project=project,
            created_by=request.user,
            task_type='pipeline',
        )
        queue_task = queue_result['queue_task']
        channel = f"ai_story:project:{project.id}:pipeline"

        response_status = status.HTTP_202_ACCEPTED
        if queue_result['started']:
            message = '工作流已启动'
        elif queue_result['already_exists']:
            message = '该分集已有待执行任务'
        else:
            message = '当前有分集正在执行，已进入等待队列'

        return Response(
            {
                'task_id': queue_task.celery_task_id or None,
                'queue_task_id': str(queue_task.id),
                'queue_status': queue_task.status,
                'queue_position': queue_result['queue_position'],
                'channel': channel,
                'message': message,
                'project_id': str(project.id),
            },
            status=response_status,
        )

    @action(detail=True, methods=["post"])
    def generate_jianying_draft(self, request, pk=None):
        """
        生成剪映草稿
        POST /api/v1/projects/{id}/generate_jianying_draft/
        Body: {
            "background_music": "/path/to/music.mp3",  // 可选
            "draft_folder_path": "/path/to/drafts",    // 可选
            "music_volume": 0.6,                       // 可选，默认0.6
            "add_intro_animation": true,               // 可选，默认true
            "subtitle_size": 15,                       // 可选，默认15
            "width": 1080,                             // 可选，默认1080
            "height": 1920                             // 可选，默认1920（竖屏）
        }

        返回:
        {
            "task_id": "celery-task-id",
            "channel": "ai_story:project:xxx:jianying_draft",
            "message": "剪映草稿生成任务已启动"
        }
        """
        from apps.projects.tasks import generate_jianying_draft

        project = self.get_object()

        from apps.content.models import GeneratedVideo

        has_generated_video = GeneratedVideo.objects.filter(
            storyboard__project=project,
            status="completed"
        ).exists()

        if not has_generated_video:
            return Response(
                {"error": "没有找到已生成的视频，无法生成剪映草稿"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 获取可选参数
        background_music = request.data.get("background_music")
        options = {
            "draft_folder_path": request.data.get("draft_folder_path"),
            "music_volume": request.data.get("music_volume", 0.6),
            "add_intro_animation": request.data.get("add_intro_animation", True),
            "subtitle_size": request.data.get("subtitle_size", 15),
            "width": request.data.get("width", 1080),
            "height": request.data.get("height", 1920),
        }

        # 过滤掉None值
        options = {k: v for k, v in options.items() if v is not None}

        # 启动Celery任务
        task = generate_jianying_draft.delay(
            project_id=str(project.id),
            user_id=self.request.user.id,
            background_music=background_music,
            **options
        )
        self._register_project_task(project.id, task.id)

        # 构建Redis频道名称
        channel = f"ai_story:project:{project.id}:jianying_draft"

        return Response(
            {
                "task_id": task.id,
                "channel": channel,
                "draft_path": task.result.get("draft_path", "todo"),
            },
            status=status.HTTP_200_OK,
        )


class ProjectStageViewSet(viewsets.ReadOnlyModelViewSet):
    """
    项目阶段ViewSet

    只读API,用于查询阶段信息
    """

    permission_classes = [IsAuthenticated]
    serializer_class = ProjectStageSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ["stage_type", "status", "project"]
    ordering = ["created_at"]

    def get_queryset(self):
        """只返回当前用户项目的阶段"""
        return ProjectStage.objects.filter(
            project__user=self.request.user
        ).select_related("project")


class ProjectModelConfigViewSet(viewsets.ModelViewSet):
    """
    项目模型配置ViewSet
    """

    permission_classes = [IsAuthenticated]
    serializer_class = ProjectModelConfigSerializer

    def get_queryset(self):
        """只返回当前用户项目的配置"""
        return (
            ProjectModelConfig.objects.filter(project__user=self.request.user)
            .select_related("project")
            .prefetch_related(
                "rewrite_providers",
                "storyboard_providers",
                "image_providers",
                "camera_providers",
                "video_providers",
            )
        )
