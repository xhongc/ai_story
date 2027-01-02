"""工作流序列化器。"""

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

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
from .node_schema_runtime import (
    apply_node_schema_output_normalization,
)
from .services import (
    TERMINAL_NODE_RUN_STATUSES,
    auto_apply_workflow_node_result,
    block_downstream_pending_runs,
    can_auto_apply_workflow_node_result,
    handle_node_run_completed,
    update_node_execution_facts,
    create_node_run_event,
    mark_downstream_nodes_stale,
    validate_workflow_graph,
)


class WorkflowDefinitionSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkflowDefinition
        fields = [
            'id', 'key', 'name', 'version', 'source_system', 'graph_schema',
            'is_active', 'created_by', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']


class WorkflowNodeSchemaSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)

    class Meta:
        model = WorkflowNodeSchema
        fields = [
            'id', 'key', 'name', 'description', 'system_prompt', 'schema_config', 'ui_config',
            'is_active', 'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_by_name', 'created_at', 'updated_at']

    def validate_schema_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('schema_config 必须是对象')
        from .storyboard_sources import validate_output_contract
        validate_output_contract(value)
        return value

    def validate_ui_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('ui_config 必须是对象')
        return value


class WorkflowEdgeSerializer(serializers.ModelSerializer):
    def validate(self, attrs):
        canvas = attrs.get('canvas') or (self.instance.canvas if self.instance else None)
        for field in ('source_node', 'target_node'):
            node = attrs.get(field) or (getattr(self.instance, field) if self.instance else None)
            if canvas and node and node.canvas_id != canvas.id:
                raise serializers.ValidationError('连线端点必须属于当前画布')
        return attrs

    class Meta:
        model = WorkflowEdge
        fields = [
            'id', 'canvas', 'edge_key', 'source_node', 'target_node',
            'source_handle', 'target_handle', 'metadata', 'is_enabled',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class WorkflowNodeSerializer(serializers.ModelSerializer):
    latest_run_error = serializers.SerializerMethodField()

    def get_latest_run_error(self, obj):
        return (getattr(obj, 'latest_run_error', None) or '') if obj.status == 'failed' else ''

    def update(self, instance, validated_data):
        # A partial UI edit must not write stale task status/output from its loaded instance.
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save(update_fields=[*validated_data, 'updated_at'])
        return instance

    def validate_config_data(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('config_data 必须是对象')
        return value

    def validate(self, attrs):
        canvas = attrs.get('canvas') or (self.instance.canvas if self.instance else None)
        config = attrs.get('config_data', self.instance.config_data if self.instance else {}) or {}
        node_type = attrs.get('node_type', self.instance.node_type if self.instance else '')
        if canvas and canvas.state_revision_enforced and config.get('type', node_type) == 'director':
            from .director_contract import validate_scene
            validate_scene(config.get('directorScene'))
        return attrs

    class Meta:
        model = WorkflowNode
        fields = [
            'id', 'canvas', 'node_key', 'node_type', 'title', 'status',
            'position_x', 'position_y', 'width', 'height', 'config_data',
            'input_mapping', 'output_schema', 'latest_output', 'latest_run_error', 'is_enabled',
            'last_executed_at', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'last_executed_at', 'status', 'latest_output']


class WorkflowBindingSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkflowBinding
        fields = [
            'id', 'workflow_run', 'canvas', 'node', 'node_run',
            'binding_type', 'target_id', 'target_key', 'sequence_number',
            'metadata', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class WorkflowNodeRunEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkflowNodeRunEvent
        fields = [
            'id', 'workflow_run', 'canvas', 'node', 'node_run',
            'event_type', 'payload', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class WorkflowNodeRunSerializer(serializers.ModelSerializer):
    bindings = WorkflowBindingSerializer(many=True, read_only=True)
    request_id = serializers.SerializerMethodField()
    dispatch_state = serializers.SerializerMethodField()
    execution_contract = serializers.SerializerMethodField()
    generation_input = serializers.SerializerMethodField()

    def get_generation_input(self, obj):
        if obj.node_type not in {'image_generation', 'video_generation'}:
            return None
        payload = (obj.execution_context or {}).get('resolved_input')
        if not payload:
            return {'resolved': False, 'prompt': '', 'images': []}
        images = payload.get('image_urls') or payload.get('source_images') or []
        # Expose only the user-facing projection, never execution credentials.
        return {'resolved': True, 'prompt': str(payload.get('prompt') or ''),
                'images': [{'number': index + 1, 'url': url}
                           for index, url in enumerate(images) if isinstance(url, str)
                           and not url.startswith('data:')]}


    def get_request_id(self, obj):
        return (obj.execution_context or {}).get('request_id')

    def get_execution_contract(self, obj):
        context = obj.execution_context or {}
        if not context:
            return None
        schema = context.get('node_schema') or {}
        return {'schema_version': context['schema_version'], 'contract_version': context['contract_version'],
                'node_schema': {'key': schema['key'], 'version': schema['version']} if schema else None,
                'provider': context.get('provider')}

    def get_dispatch_state(self, obj):
        from .models import WorkflowNodeDispatch
        try:
            return {'status': obj.dispatch.status, 'error_code': obj.dispatch.error_code}
        except WorkflowNodeDispatch.DoesNotExist:
            return {'status': 'not_scheduled', 'error_code': ''}

    class Meta:
        model = WorkflowNodeRun
        fields = [
            'id', 'workflow_run', 'canvas', 'node', 'node_key', 'node_type',
            'status', 'sequence', 'trigger_source', 'external_task_id',
            'idempotency_key', 'input_payload', 'output_payload',
            'normalized_output', 'upstream_snapshot', 'error_message',
            'retry_count', 'started_at', 'completed_at', 'created_at',
            'updated_at', 'bindings',
            'request_id', 'dispatch_state', 'execution_contract', 'generation_input',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class WorkflowNodeRunCreateSerializer(serializers.ModelSerializer):
    @transaction.atomic
    def create(self, validated_data):
        canvas = validated_data.get('canvas')
        workflow_run = validated_data.get('workflow_run')
        project = (canvas.project if canvas else None) or (workflow_run.project if workflow_run else None)
        if not project:
            return super().create(validated_data)

        if validated_data['node_type'] == 'rewrite':
            from apps.content.rewrite_service import rewrite_revision

            validated_data['legacy_rewrite_base'] = {
                'project_id': str(project.pk),
                'revision': rewrite_revision(project),
            }
        elif validated_data['node_type'] == 'asset_extraction':
            from .services import asset_extraction_revision

            validated_data['legacy_asset_extraction_base'] = {
                'project_id': str(project.pk),
                'revision': asset_extraction_revision(project.pk),
            }
        elif validated_data['node_type'] in ('storyboard', 'camera_movement'):
            from apps.projects.storyboard_state import snapshot

            validated_data['legacy_storyboard_base'] = {
                'project_id': str(project.pk),
                'revision': snapshot(project)['revision'],
            }
        elif validated_data['node_type'] in ('image_generation', 'video_generation'):
            from .services import media_storyboard_targets

            validated_data['legacy_storyboard_base'] = {
                'media_targets': media_storyboard_targets(project.pk),
            }
        return super().create(validated_data)

    class Meta:
        model = WorkflowNodeRun
        fields = [
            'id', 'workflow_run', 'canvas', 'node', 'node_key', 'node_type',
            'status', 'sequence', 'trigger_source', 'external_task_id',
            'idempotency_key', 'input_payload', 'output_payload',
            'normalized_output', 'upstream_snapshot', 'error_message',
            'retry_count', 'started_at', 'completed_at',
        ]
        read_only_fields = ['id']

    def validate(self, attrs):
        attrs = super().validate(attrs)
        node = attrs.get('node')
        canvas = attrs.get('canvas')
        workflow_run = attrs.get('workflow_run')

        if node:
            attrs.setdefault('canvas', node.canvas)
            attrs.setdefault('node_key', node.node_key)
            attrs.setdefault('node_type', node.node_type)
        if canvas is None and workflow_run and getattr(workflow_run, 'project_id', None):
            canvas = WorkflowCanvas.objects.filter(project_id=workflow_run.project_id, created_by=workflow_run.created_by).order_by('-updated_at').first()
            if canvas:
                attrs['canvas'] = canvas
        if not attrs.get('canvas') and not attrs.get('workflow_run'):
            raise serializers.ValidationError('至少需要提供 canvas 或 workflow_run')
        if not attrs.get('node_key'):
            raise serializers.ValidationError({'node_key': '缺少 node_key'})
        if not attrs.get('node_type'):
            raise serializers.ValidationError({'node_type': '缺少 node_type'})
        return attrs


class WorkflowNodeRunUpdateSerializer(serializers.ModelSerializer):
    @transaction.atomic
    def update(self, instance, validated_data):
        if instance.canvas_id:
            WorkflowCanvas.objects.select_for_update().get(pk=instance.canvas_id)
        instance = WorkflowNodeRun.objects.select_for_update().get(pk=instance.pk)
        if instance.execution_context:
            from .state_service import StateConflict

            raise StateConflict('此运行由共享执行服务管理，请通过执行入口处理。')
        status_changed = 'status' in validated_data and validated_data['status'] != instance.status
        output_changed = ('normalized_output' in validated_data
                          and validated_data['normalized_output'] != instance.normalized_output)
        run = super().update(instance, validated_data)
        if (run.canvas_id and run.node_id and (status_changed or output_changed)
                and not WorkflowNodeRun.objects.filter(node_id=run.node_id, sequence__gt=run.sequence).exists()):
            if run.status == 'completed':
                handle_node_run_completed(run, latest_output=run.normalized_output)
            else:
                updates = {}
                if status_changed:
                    updates['status'] = 'dirty' if run.status == 'pending' else run.status
                if output_changed:
                    updates['latest_output'] = run.normalized_output
                update_node_execution_facts(run, **updates)
        return run

    class Meta:
        model = WorkflowNodeRun
        fields = [
            'status', 'trigger_source', 'external_task_id', 'idempotency_key',
            'input_payload', 'output_payload', 'normalized_output',
            'upstream_snapshot', 'error_message', 'retry_count',
            'started_at', 'completed_at',
        ]


class WorkflowCanvasListSerializer(serializers.ModelSerializer):
    definition_key = serializers.CharField(source='definition.key', read_only=True)
    nodes_count = serializers.SerializerMethodField()

    class Meta:
        model = WorkflowCanvas
        fields = [
            'id', 'name', 'description', 'definition', 'definition_key',
            'series', 'project', 'status', 'external_canvas_id',
            'graph_metadata', 'viewport', 'created_by',
            'nodes_count', 'created_at', 'updated_at', 'edit_revision', 'state_revision_enforced',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at', 'edit_revision', 'state_revision_enforced']

    def get_nodes_count(self, obj):
        if hasattr(obj, 'nodes_count'):
            return obj.nodes_count
        return obj.nodes.count()


class WorkflowCanvasDetailSerializer(serializers.ModelSerializer):
    definition = WorkflowDefinitionSerializer(read_only=True)
    nodes = WorkflowNodeSerializer(many=True, read_only=True)
    edges = WorkflowEdgeSerializer(many=True, read_only=True)

    class Meta:
        model = WorkflowCanvas
        fields = [
            'id', 'name', 'description', 'definition', 'series', 'project',
            'status', 'external_canvas_id', 'graph_metadata', 'viewport',
            'created_by', 'created_at', 'updated_at', 'nodes', 'edges', 'edit_revision', 'state_revision_enforced',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at', 'edit_revision', 'state_revision_enforced']


class WorkflowCanvasCreateSerializer(serializers.ModelSerializer):
    definition_key = serializers.CharField(write_only=True, required=False, allow_blank=True)
    request_id = serializers.UUIDField(write_only=True, required=False)

    class Meta:
        model = WorkflowCanvas
        fields = [
            'id', 'name', 'description', 'definition', 'definition_key',
            'series', 'project', 'status', 'external_canvas_id',
            'graph_metadata', 'viewport', 'request_id',
        ]
        read_only_fields = ['id']

    def validate(self, attrs):
        attrs = super().validate(attrs)
        request = self.context.get('request')
        user = self.context.get('actor') or getattr(request, 'user', None)
        project = attrs.get('project')
        series = attrs.get('series')
        if user and user.is_authenticated:
            if project and project.user_id != user.id:
                raise serializers.ValidationError({'project': '不能使用其他用户的项目创建工作流'})
            if series and series.user_id != user.id:
                raise serializers.ValidationError({'series': '不能使用其他用户的作品创建工作流'})
            if project and series and project.series_id and project.series_id != series.id:
                raise serializers.ValidationError({'series': '作品与项目不匹配'})

        definition = attrs.get('definition')
        definition_key = (attrs.pop('definition_key', '') or '').strip()
        if not definition and definition_key:
            definition = WorkflowDefinition.objects.filter(key=definition_key, is_active=True).order_by('-version').first()
            if not definition:
                raise serializers.ValidationError({'definition_key': '未找到可用的工作流定义'})
            attrs['definition'] = definition
        return attrs

    def create(self, validated_data):
        request = self.context.get('request')
        user = self.context.get('actor') or getattr(request, 'user', None)
        if user and user.is_authenticated:
            validated_data['created_by'] = user
        request_id = validated_data.pop('request_id', None)
        if request_id is None:
            return super().create(validated_data)

        from apps.projects.models import Project
        from .models import CanvasCreateReceipt
        from .state_service import StateConflict, fingerprint

        project = validated_data['project']
        raw = self.initial_data
        intent = fingerprint(raw.dict() if hasattr(raw, 'dict') else dict(raw))
        with transaction.atomic():
            if not Project.objects.select_for_update().filter(pk=project.pk, user=user).exists():
                raise serializers.ValidationError({'project': '项目不可访问'})
            check_authorization = self.context.get('check_authorization')
            if check_authorization:
                check_authorization()
            previous = CanvasCreateReceipt.objects.filter(project=project, request_id=request_id).first()
            if previous:
                if previous.fingerprint != intent or previous.canvas_id is None:
                    raise StateConflict('创建请求已使用或原画布已删除。')
                return previous.canvas
            canvas = super().create(validated_data)
            CanvasCreateReceipt.objects.create(
                project=project, request_id=request_id, fingerprint=intent, canvas=canvas,
            )
            return canvas


class WorkflowGraphNodeInputSerializer(serializers.Serializer):
    def validate_config_data(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('config_data 必须是对象')
        return value

    id = serializers.UUIDField(required=False)
    canvas = serializers.UUIDField(required=False)
    node_key = serializers.CharField(max_length=100)
    node_type = serializers.CharField(max_length=50)
    title = serializers.CharField(required=False, allow_blank=True, default='')
    status = serializers.ChoiceField(choices=WorkflowNode.STATUS_CHOICES, required=False, default='idle')
    position_x = serializers.FloatField(required=False, default=0)
    position_y = serializers.FloatField(required=False, default=0)
    width = serializers.IntegerField(required=False, default=320)
    height = serializers.IntegerField(required=False, default=180)
    config_data = serializers.JSONField(required=False, default=dict)
    input_mapping = serializers.JSONField(required=False, default=dict)
    output_schema = serializers.JSONField(required=False, default=dict)
    latest_output = serializers.JSONField(required=False, default=dict)
    is_enabled = serializers.BooleanField(required=False, default=True)


class WorkflowGraphEdgeInputSerializer(serializers.Serializer):
    id = serializers.UUIDField(required=False)
    canvas = serializers.UUIDField(required=False)
    edge_key = serializers.CharField(max_length=100)
    source_node = serializers.UUIDField()
    target_node = serializers.UUIDField()
    source_handle = serializers.CharField(required=False, allow_blank=True, default='')
    target_handle = serializers.CharField(required=False, allow_blank=True, default='')
    metadata = serializers.JSONField(required=False, default=dict)
    is_enabled = serializers.BooleanField(required=False, default=True)


class WorkflowCanvasGraphSerializer(serializers.Serializer):
    nodes = WorkflowGraphNodeInputSerializer(many=True)
    edges = WorkflowGraphEdgeInputSerializer(many=True)
    base_revision = serializers.IntegerField(required=False, min_value=0)
    request_id = serializers.CharField(required=False, max_length=100)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        canvas = self.context['canvas']
        node_ids = set()
        node_keys = set()
        for node in attrs.get('nodes', []):
            node_canvas = node.get('canvas')
            if node_canvas and str(node_canvas.id if hasattr(node_canvas, 'id') else node_canvas) != str(canvas.id):
                raise serializers.ValidationError('nodes 中存在不属于当前 canvas 的记录')
            node_id = str(node.get('id') or '')
            if node_id:
                if node_id in node_ids:
                    raise serializers.ValidationError('重复的节点 ID')
                node_ids.add(node_id)
            node_key = node.get('node_key')
            if node_key in node_keys:
                raise serializers.ValidationError({'nodes': f'重复 node_key: {node_key}'})
            node_keys.add(node_key)
        edge_ids, edge_keys = set(), set()
        for edge in attrs.get('edges', []):
            edge_id = str(edge.get('id') or '')
            if edge_id and edge_id in edge_ids:
                raise serializers.ValidationError('重复的边 ID')
            edge_ids.add(edge_id)
            if edge['edge_key'] in edge_keys:
                raise serializers.ValidationError('重复的 edge_key')
            edge_keys.add(edge['edge_key'])
        for model, ids in [(WorkflowNode, node_ids), (WorkflowEdge, edge_ids - {''})]:
            if model.objects.filter(pk__in=ids).exclude(canvas=canvas).exists():
                raise serializers.ValidationError('节点或边 ID 已属于其他画布')
        validation = validate_workflow_graph(attrs.get('nodes', []), attrs.get('edges', []))
        if validation['validation_errors']:
            raise serializers.ValidationError({
                'validation_errors': validation['validation_errors'],
                'blocked_nodes': validation['blocked_nodes'],
            })
        self.validation_result = validation
        attrs['graph_validation'] = validation
        return attrs

    @transaction.atomic
    def save(self, **kwargs):
        canvas = self.context['canvas']
        nodes_data = self.validated_data.get('nodes', [])
        edges_data = self.validated_data.get('edges', [])
        previous_nodes = {
            str(node.id): {
                'node_key': node.node_key,
                'node_type': node.node_type,
                'title': node.title,
                'position_x': node.position_x,
                'position_y': node.position_y,
                'width': node.width,
                'height': node.height,
                'config_data': node.config_data,
                'input_mapping': node.input_mapping,
                'output_schema': node.output_schema,
                'is_enabled': node.is_enabled,
            }
            for node in canvas.nodes.select_for_update().all()
        }
        previous_edges = {
            str(edge.id): {
                'edge_key': edge.edge_key,
                'source_node_id': str(edge.source_node_id),
                'target_node_id': str(edge.target_node_id),
                'source_handle': edge.source_handle,
                'target_handle': edge.target_handle,
                'metadata': edge.metadata,
                'is_enabled': edge.is_enabled,
            }
            for edge in canvas.edges.select_for_update().all()
        }

        existing_nodes = {str(node.id): node for node in canvas.nodes.select_for_update().all()}
        # Free renamed keys before writing the candidate, allowing atomic key swaps.
        import uuid
        desired_node_keys = {str(row.get('id')): row['node_key'] for row in nodes_data}
        for identity, node in existing_nodes.items():
            if identity not in desired_node_keys or node.node_key != desired_node_keys[identity]:
                WorkflowNode.objects.filter(pk=node.pk).update(node_key='swap:' + uuid.uuid4().hex)
        desired_edge_keys = {str(row.get('id')): row['edge_key'] for row in edges_data}
        for edge in canvas.edges.all():
            if str(edge.pk) not in desired_edge_keys or edge.edge_key != desired_edge_keys[str(edge.pk)]:
                WorkflowEdge.objects.filter(pk=edge.pk).update(edge_key='swap:' + uuid.uuid4().hex)
        kept_node_ids = set()
        key_to_node = {}
        changed_source_node_ids = set()

        for node_data in nodes_data:
            node_data = dict(node_data)
            node_id = str(node_data.pop('id', '') or '')
            node_data['canvas'] = canvas
            node_data.pop('status', None)
            node_data.pop('latest_output', None)
            if node_id and node_id in existing_nodes:
                node = existing_nodes[node_id]
                previous = previous_nodes.get(node_id, {})
                has_changed = any(previous.get(field) != node_data.get(field) for field in [
                    'node_key', 'node_type', 'title', 'position_x', 'position_y',
                    'width', 'height', 'config_data', 'input_mapping',
                    'output_schema', 'is_enabled',
                ])
                for field, value in node_data.items():
                    setattr(node, field, value)
                node.save()
                if has_changed:
                    changed_source_node_ids.add(str(node.id))
            else:
                if node_id:
                    node = WorkflowNode.objects.create(id=node_id, **node_data)
                else:
                    node = WorkflowNode.objects.create(**node_data)
                changed_source_node_ids.add(str(node.id))
            kept_node_ids.add(str(node.id))
            key_to_node[node.node_key] = node

        removed_node_ids = list(canvas.nodes.exclude(id__in=kept_node_ids).values_list('id', flat=True))
        if removed_node_ids:
            changed_source_node_ids.update(str(node_id) for node_id in removed_node_ids)
        canvas.nodes.exclude(id__in=kept_node_ids).delete()

        existing_edges = {str(edge.id): edge for edge in canvas.edges.select_for_update().all()}
        kept_edge_ids = set()
        for edge_data in edges_data:
            edge_data = dict(edge_data)
            edge_id = str(edge_data.pop('id', '') or '')
            source_node = edge_data.get('source_node')
            target_node = edge_data.get('target_node')
            if not isinstance(source_node, WorkflowNode):
                source_node = WorkflowNode.objects.get(id=source_node, canvas=canvas)
            if not isinstance(target_node, WorkflowNode):
                target_node = WorkflowNode.objects.get(id=target_node, canvas=canvas)
            edge_data['canvas'] = canvas
            edge_data['source_node'] = source_node
            edge_data['target_node'] = target_node
            if edge_id and edge_id in existing_edges:
                edge = existing_edges[edge_id]
                previous = previous_edges.get(edge_id, {})
                has_changed = any(previous.get(field) != (
                    str(source_node.id) if field == 'source_node_id' else
                    str(target_node.id) if field == 'target_node_id' else
                    edge_data.get(field)
                ) for field in ['edge_key', 'source_node_id', 'target_node_id', 'source_handle', 'target_handle', 'metadata', 'is_enabled'])
                for field, value in edge_data.items():
                    setattr(edge, field, value)
                edge.save()
                if has_changed:
                    changed_source_node_ids.add(str(source_node.id))
            else:
                if edge_id:
                    edge = WorkflowEdge.objects.create(id=edge_id, **edge_data)
                else:
                    edge = WorkflowEdge.objects.create(**edge_data)
                changed_source_node_ids.add(str(source_node.id))
            kept_edge_ids.add(str(edge.id))

        removed_edges = canvas.edges.exclude(id__in=kept_edge_ids)
        changed_source_node_ids.update(str(node_id) for node_id in removed_edges.values_list('source_node_id', flat=True))
        removed_edges.delete()
        canvas.status = 'active'
        canvas.save(update_fields=['status', 'updated_at'])
        if changed_source_node_ids:
            mark_downstream_nodes_stale(canvas, changed_source_node_ids, include_sources=False)
        return canvas


class WorkflowNodeExecuteSerializer(serializers.Serializer):
    """Compatibility adapter; all domain checks and writes live in the service."""
    input_payload = serializers.JSONField(required=False, default=dict)
    trigger_source = serializers.CharField(required=False, allow_blank=True, default='manual')
    upstream_snapshot = serializers.JSONField(required=False, default=dict)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=255, default='')
    request_id = serializers.CharField(required=False, max_length=255)
    base_revision = serializers.IntegerField(required=False, min_value=0)
    schema_version = serializers.IntegerField(required=False, min_value=1, max_value=1)
    expected_contract_version = serializers.CharField(required=False)
    expected_schema_version = serializers.CharField(required=False)

    def save(self, **kwargs):
        from .execution_service import submit_node
        node = self.context['node']
        request = self.context.get('request')
        actor = request.user if request else self.context.get('actor')
        runs, self.replayed = submit_node(actor, node.pk, dict(self.validated_data))
        return runs[0]


class WorkflowSelectionNodeExecuteSerializer(WorkflowNodeExecuteSerializer):
    node_id = serializers.UUIDField()


class WorkflowCanvasExecuteSelectionSerializer(serializers.Serializer):
    nodes = WorkflowSelectionNodeExecuteSerializer(many=True)
    request_id = serializers.CharField(required=False, max_length=255)
    base_revision = serializers.IntegerField(required=False, min_value=0)
    schema_version = serializers.IntegerField(required=False, min_value=1, max_value=1)

    def save(self, **kwargs):
        from .execution_service import submit_selection
        canvas = self.context['canvas']
        request = self.context.get('request')
        actor = request.user if request else self.context.get('actor')
        runs, self.replayed = submit_selection(actor, canvas.pk, dict(self.validated_data))
        return runs


class WorkflowNodeApplyResultSerializer(serializers.Serializer):
    message = serializers.CharField(read_only=True)
    result = serializers.JSONField(read_only=True)
    node_run = WorkflowNodeRunSerializer(read_only=True)


class WorkflowRunListSerializer(serializers.ModelSerializer):
    definition_key = serializers.CharField(source='definition.key', read_only=True)

    class Meta:
        model = WorkflowRun
        fields = [
            'id', 'definition', 'definition_key', 'series', 'project', 'status',
            'trigger_mode', 'external_run_id', 'current_node_key', 'started_at',
            'completed_at', 'created_by', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']


class WorkflowRunDetailSerializer(serializers.ModelSerializer):
    definition = WorkflowDefinitionSerializer(read_only=True)
    node_runs = WorkflowNodeRunSerializer(many=True, read_only=True)
    bindings = WorkflowBindingSerializer(many=True, read_only=True)

    class Meta:
        model = WorkflowRun
        fields = [
            'id', 'definition', 'series', 'project', 'status', 'trigger_mode',
            'external_run_id', 'current_node_key', 'context_data', 'final_output',
            'error_message', 'started_at', 'completed_at', 'created_by',
            'created_at', 'updated_at', 'node_runs', 'bindings',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']


class WorkflowRunCreateSerializer(serializers.ModelSerializer):
    definition_key = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = WorkflowRun
        fields = [
            'id', 'definition', 'definition_key', 'series', 'project', 'status',
            'trigger_mode', 'external_run_id', 'current_node_key', 'context_data',
            'final_output',
        ]
        read_only_fields = ['id']

    def validate(self, attrs):
        attrs = super().validate(attrs)
        definition = attrs.get('definition')
        definition_key = (attrs.pop('definition_key', '') or '').strip()
        if not definition and definition_key:
            definition = WorkflowDefinition.objects.filter(key=definition_key, is_active=True).order_by('-version').first()
            if not definition:
                raise serializers.ValidationError({'definition_key': '未找到可用的工作流定义'})
            attrs['definition'] = definition
        return attrs

    def create(self, validated_data):
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated:
            validated_data['created_by'] = request.user
        return super().create(validated_data)


class WorkflowCallbackEventSerializer(serializers.ModelSerializer):
    idempotency_key = serializers.CharField()
    workflow_run_id = serializers.UUIDField(write_only=True, required=False)
    canvas_id = serializers.UUIDField(write_only=True, required=False)
    node_id = serializers.UUIDField(write_only=True, required=False)
    node_run_id = serializers.UUIDField(write_only=True, required=False)
    external_run_id = serializers.CharField(write_only=True, required=False, allow_blank=True)
    status = serializers.ChoiceField(
        choices=WorkflowNodeRun.STATUS_CHOICES, write_only=True, required=False, allow_blank=True,
    )
    normalized_output = serializers.JSONField(write_only=True, required=False)
    auto_apply = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = WorkflowCallbackEvent
        fields = [
            'id', 'workflow_run', 'canvas', 'node_run', 'provider', 'event_type',
            'idempotency_key', 'external_task_id', 'payload', 'process_status',
            'error_message', 'received_at', 'processed_at',
            'workflow_run_id', 'canvas_id', 'node_id', 'node_run_id',
            'external_run_id', 'status', 'normalized_output', 'auto_apply',
        ]
        read_only_fields = [
            'id', 'workflow_run', 'canvas', 'node_run', 'process_status',
            'error_message', 'received_at', 'processed_at',
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        workflow_run_id = attrs.pop('workflow_run_id', None)
        canvas_id = attrs.pop('canvas_id', None)
        node_id = attrs.pop('node_id', None)
        node_run_id = attrs.pop('node_run_id', None)
        external_run_id = (attrs.pop('external_run_id', '') or '').strip()
        user = self.context['request'].user
        workflow_runs = WorkflowRun.objects.filter(project__user=user, created_by=user)
        canvases = WorkflowCanvas.objects.filter(project__user=user, created_by=user)

        workflow_run = None
        if workflow_run_id:
            workflow_run = workflow_runs.filter(id=workflow_run_id).first()
        elif external_run_id:
            workflow_run = workflow_runs.filter(external_run_id=external_run_id).order_by('-created_at').first()
        if (workflow_run_id or external_run_id) and not workflow_run:
            raise serializers.ValidationError('未找到有权访问的工作流运行。')

        canvas = None
        if canvas_id:
            canvas = canvases.filter(id=canvas_id).first()
            if not canvas:
                raise serializers.ValidationError('未找到有权访问的画布。')
        elif workflow_run and workflow_run.project_id:
            canvas = canvases.filter(project_id=workflow_run.project_id).order_by('-updated_at').first()

        if not workflow_run and not canvas:
            raise serializers.ValidationError('缺少有效的 canvas_id 或 workflow_run_id')
        if canvas and workflow_run and canvas.project_id != workflow_run.project_id:
            raise serializers.ValidationError('画布和工作流运行不属于同一项目。')

        node_run = None
        node_runs = WorkflowNodeRun.objects.filter(
            Q(canvas__in=canvases) | Q(canvas__isnull=True, workflow_run__in=workflow_runs),
        )
        if canvas_id:
            node_runs = node_runs.filter(canvas_id=canvas_id)
        if workflow_run:
            node_runs = node_runs.filter(workflow_run=workflow_run)
        if node_run_id:
            node_run = node_runs.filter(id=node_run_id).first()
        elif attrs.get('external_task_id'):
            node_run = node_runs.filter(
                external_task_id=attrs['external_task_id'],
            ).order_by('-created_at').first()
        elif node_id:
            node_run = node_runs.filter(node_id=node_id).order_by('-created_at').first()
        if (node_run_id or node_id) and not node_run:
            raise serializers.ValidationError('未找到当前范围内的节点运行。')

        if node_run and node_run.canvas_id:
            canvas = node_run.canvas
        attrs['workflow_run'] = workflow_run
        attrs['canvas'] = canvas
        attrs['node_run'] = node_run
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        from django.shortcuts import get_object_or_404
        from .state_service import StateConflict, fingerprint

        target = validated_data.get('node_run')
        if target:
            if target.canvas_id:
                get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=target.canvas_id)
            target = get_object_or_404(WorkflowNodeRun.objects.select_for_update(), pk=target.pk)
            if target.execution_context:
                raise StateConflict('此运行由共享执行服务管理，不能通过旧版回调更新。')
            validated_data['node_run'] = target

        status_value = (validated_data.pop('status', '') or '').strip()
        normalized_output = validated_data.pop('normalized_output', None)
        auto_apply = validated_data.pop('auto_apply', False)

        callback_fields = {
            'provider': validated_data['provider'],
            'event_type': validated_data['event_type'],
            'external_task_id': validated_data.get('external_task_id', ''),
            'payload': validated_data.get('payload', {}),
        }
        digest = fingerprint({
            **callback_fields, 'status': status_value,
            'normalized_output': normalized_output, 'auto_apply': auto_apply,
        })
        event, created = WorkflowCallbackEvent.objects.get_or_create(
            idempotency_key=validated_data['idempotency_key'],
            defaults={**validated_data, 'request_fingerprint': digest},
        )
        if not created:
            if (event.canvas_id, event.workflow_run_id, event.node_run_id) != (
                getattr(validated_data.get('canvas'), 'pk', None),
                getattr(validated_data.get('workflow_run'), 'pk', None),
                getattr(target, 'pk', None),
            ):
                raise StateConflict('回调幂等键已用于其他运行。')
            if event.request_fingerprint:
                if event.request_fingerprint != digest:
                    raise StateConflict('回调内容已变化，请使用新的幂等键。')
            elif any(getattr(event, key) != value for key, value in callback_fields.items()):
                raise StateConflict('回调内容与历史记录不一致。')
            self.context['callback_replayed'] = True
            return event

        node_run = event.node_run
        if node_run and node_run.status in TERMINAL_NODE_RUN_STATUSES:
            event.process_status = 'ignored'
            event.processed_at = timezone.now()
            event.save(update_fields=['process_status', 'processed_at'])
            return event
        try:
            if node_run:
                update_fields = []
                if status_value:
                    node_run.status = status_value
                    update_fields.append('status')
                    if status_value == 'running' and not node_run.started_at:
                        node_run.started_at = timezone.now()
                        update_fields.append('started_at')
                    if status_value in TERMINAL_NODE_RUN_STATUSES:
                        node_run.completed_at = timezone.now()
                        update_fields.append('completed_at')
                if event.external_task_id and not node_run.external_task_id:
                    node_run.external_task_id = event.external_task_id
                    update_fields.append('external_task_id')
                if event.payload:
                    node_run.output_payload = event.payload
                    update_fields.append('output_payload')
                if normalized_output is not None:
                    normalized_output = apply_node_schema_output_normalization(
                        node_run,
                        output_payload=event.payload or node_run.output_payload or {},
                        normalized_output=normalized_output,
                    )
                    node_run.normalized_output = normalized_output
                    update_fields.append('normalized_output')
                if update_fields:
                    node_run.save(update_fields=list(dict.fromkeys(update_fields)))
                    if status_value:
                        create_node_run_event(node_run, f'run_{status_value}', {
                            'source': 'callback',
                            'external_task_id': event.external_task_id or node_run.external_task_id,
                        })

                superseded = node_run.node_id and WorkflowNodeRun.objects.filter(
                    node_id=node_run.node_id, sequence__gt=node_run.sequence,
                ).exists()
                if node_run.node_id and not superseded:
                    if status_value == 'completed':
                        handle_node_run_completed(node_run, latest_output=normalized_output)
                    else:
                        node_updates = {}
                        if status_value:
                            node_updates['status'] = 'dirty' if status_value == 'pending' else status_value
                        if normalized_output is not None:
                            node_updates['latest_output'] = normalized_output
                        if node_updates:
                            update_node_execution_facts(node_run, **node_updates)
                        if status_value in TERMINAL_NODE_RUN_STATUSES:
                            block_downstream_pending_runs(node_run, reason=f'upstream_{status_value}')

                should_apply = auto_apply or (
                    status_value == 'completed'
                    and can_auto_apply_workflow_node_result(node_run)
                )
                if should_apply and not superseded and node_run.status not in {'failed', 'cancelled', 'blocked'}:
                    event.error_message = auto_apply_workflow_node_result(node_run)

            event.process_status = 'processed'
            event.processed_at = timezone.now()
            event.save(update_fields=['process_status', 'processed_at', 'error_message'])
        except Exception as exc:
            event.process_status = 'failed'
            event.error_message = str(exc)
            event.processed_at = timezone.now()
            event.save(update_fields=['process_status', 'error_message', 'processed_at'])
            raise

        return event
