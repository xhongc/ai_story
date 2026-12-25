"""工作流回填服务。"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Dict, Iterable, List, Optional, Set

from django.db import transaction
from django.utils import timezone

from apps.content.models import CameraMovement, GeneratedImage, GeneratedVideo, Storyboard
from apps.content.rewrite_service import UNSPECIFIED_REVISION, save_rewrite
from apps.projects.models import Project, ProjectStage
from apps.projects.utils import ensure_project_stages
from apps.workflows.models import (
    WorkflowBinding,
    WorkflowCanvasEvent,
    WorkflowEdge,
    WorkflowNode,
    WorkflowNodeRun,
    WorkflowNodeRunEvent,
    WorkflowRun,
)


ACTIVE_NODE_RUN_STATUSES = {'queued', 'running', 'waiting_callback'}
TERMINAL_NODE_RUN_STATUSES = {'completed', 'failed', 'cancelled', 'blocked'}


def _payload_dict(node_run: WorkflowNodeRun) -> Dict[str, Any]:
    payload = node_run.normalized_output or node_run.output_payload or {}
    return payload if isinstance(payload, dict) else {}


def _storyboard_items(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = payload.get('storyboards')
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    return []


def _asset_items(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = payload.get('items')
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    return []


def can_auto_apply_workflow_node_result(node_run: WorkflowNodeRun) -> bool:
    """判断当前节点结果是否满足 ai_story 领域回填的最小结构。"""
    payload = _payload_dict(node_run)
    node_type = node_run.node_type

    if node_type == 'rewrite':
        return bool(payload.get('rewritten_text'))

    if node_type == 'asset_extraction':
        return bool(_asset_items(payload))

    if node_type in {'storyboard', 'camera_movement', 'image_generation', 'video_generation'}:
        return bool(_storyboard_items(payload))

    return False


def get_downstream_node_ids(canvas, source_node_ids: Iterable[str | int]) -> List[str]:
    """获取指定节点集合的所有下游节点。"""
    visited = {str(node_id) for node_id in source_node_ids if node_id}
    if not visited:
        return []
    adjacency = defaultdict(list)
    edges = WorkflowEdge.objects.filter(canvas=canvas, is_enabled=True).values_list('source_node_id', 'target_node_id')
    for source, target in edges.iterator():
        adjacency[str(source)].append(str(target))
    pending = deque(visited)
    downstream_ids: List[str] = []

    while pending:
        for target_id in adjacency[pending.popleft()]:
            if target_id in visited:
                continue
            visited.add(target_id)
            downstream_ids.append(target_id)
            pending.append(target_id)

    return downstream_ids


def mark_nodes_status(node_ids: Iterable[str | int], status: str) -> None:
    node_ids = [str(node_id) for node_id in node_ids if node_id]
    if not node_ids:
        return
    WorkflowNode.objects.filter(id__in=node_ids).exclude(status='running').update(
        status=status,
        updated_at=timezone.now(),
    )


def create_node_run_event(node_run: WorkflowNodeRun, event_type: str, payload: Optional[Dict[str, Any]] = None) -> WorkflowNodeRunEvent:
    """记录节点运行事件。"""
    return WorkflowNodeRunEvent.objects.create(
        workflow_run=node_run.workflow_run,
        canvas=node_run.canvas,
        node=node_run.node,
        node_run=node_run,
        event_type=event_type,
        payload=payload or {},
    )


def validate_workflow_graph(nodes_data: List[Dict[str, Any]], edges_data: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """校验画布图结构，当前最小版只处理环和无效边。"""
    node_refs: Set[str] = set()
    node_ref_by_key: Dict[str, str] = {}
    for index, node in enumerate(nodes_data):
        node_ref = str(node.get('id') or '') or f'node_key:{node.get("node_key") or index}'
        node_refs.add(node_ref)
        node_ref_by_key[node.get('node_key') or node_ref] = node_ref
    errors: List[Dict[str, Any]] = []

    adjacency: Dict[str, Set[str]] = {}
    indegree: Dict[str, int] = {node_ref: 0 for node_ref in node_refs}
    enabled_node_ids = {
        (str(node.get('id') or '') or f'node_key:{node.get("node_key") or index}')
        for index, node in enumerate(nodes_data)
        if node.get('is_enabled', True)
    }

    for edge in edges_data:
        source_ref = str(edge.get('source_node') or '')
        target_ref = str(edge.get('target_node') or '')
        if source_ref not in node_refs or target_ref not in node_refs:
            errors.append({
                'code': 'invalid_edge_node',
                'edge_key': edge.get('edge_key') or '',
                'message': '连线引用了不存在的节点',
            })
            continue
        if source_ref == target_ref:
            errors.append({
                'code': 'self_loop',
                'edge_key': edge.get('edge_key') or '',
                'message': '不允许节点连接到自身',
            })
            continue
        if not edge.get('is_enabled', True):
            continue
        targets = adjacency.setdefault(source_ref, set())
        if target_ref not in targets:
            targets.add(target_ref)
            indegree[target_ref] = indegree.get(target_ref, 0) + 1
        indegree.setdefault(source_ref, indegree.get(source_ref, 0))

    queue = deque([node_id for node_id, degree in indegree.items() if degree == 0])
    visited_count = 0
    while queue:
        node_id = queue.popleft()
        visited_count += 1
        for target_id in adjacency.get(node_id, set()):
            indegree[target_id] -= 1
            if indegree[target_id] == 0:
                queue.append(target_id)

    if indegree and visited_count != len(indegree):
        cycle_node_ids = sorted([node_id for node_id, degree in indegree.items() if degree > 0])
        errors.append({
            'code': 'cycle_detected',
            'node_ids': cycle_node_ids,
            'message': '工作流中存在环，无法执行',
        })

    blocked_nodes = [
        {'node_id': node_id, 'reason': 'disabled'}
        for node_id in sorted(node_refs - enabled_node_ids)
    ]
    return {
        'validation_errors': errors,
        'blocked_nodes': blocked_nodes,
    }


def get_selected_subgraph(canvas, selected_node_ids: Iterable[str | int]) -> Dict[str, Dict[str, Set[str]]]:
    """获取所选节点子图的邻接关系。"""
    selected_ids = {str(node_id) for node_id in selected_node_ids if node_id}
    adjacency: Dict[str, Set[str]] = {node_id: set() for node_id in selected_ids}
    reverse_adjacency: Dict[str, Set[str]] = {node_id: set() for node_id in selected_ids}

    edges = WorkflowEdge.objects.filter(
        canvas=canvas,
        is_enabled=True,
        source_node_id__in=selected_ids,
        target_node_id__in=selected_ids,
    ).values_list('source_node_id', 'target_node_id')
    for source_id, target_id in edges:
        source_id_str = str(source_id)
        target_id_str = str(target_id)
        adjacency.setdefault(source_id_str, set()).add(target_id_str)
        reverse_adjacency.setdefault(target_id_str, set()).add(source_id_str)

    return {
        'adjacency': adjacency,
        'reverse_adjacency': reverse_adjacency,
    }


def topologically_sort_selected_nodes(canvas, selected_node_ids: Iterable[str | int]) -> List[str]:
    """对所选节点做拓扑排序。"""
    selected_ids = [str(node_id) for node_id in selected_node_ids if node_id]
    subgraph = get_selected_subgraph(canvas, selected_ids)
    adjacency = subgraph['adjacency']
    reverse_adjacency = subgraph['reverse_adjacency']
    indegree = {
        node_id: len(reverse_adjacency.get(node_id, set()))
        for node_id in selected_ids
    }
    queue = deque([node_id for node_id in selected_ids if indegree[node_id] == 0])
    ordered_ids: List[str] = []

    while queue:
        node_id = queue.popleft()
        ordered_ids.append(node_id)
        for target_id in sorted(adjacency.get(node_id, set())):
            indegree[target_id] -= 1
            if indegree[target_id] == 0:
                queue.append(target_id)

    if len(ordered_ids) != len(selected_ids):
        raise ValueError('所选节点中存在环，无法执行')
    return ordered_ids


def enqueue_node_run(node_run: WorkflowNodeRun):
    """Persist dispatch intent with the run; publish only after its transaction commits."""
    from .execution_dispatch import enqueue
    return enqueue(node_run)


def launch_ready_node_runs(workflow_run_id: str) -> List[WorkflowNodeRun]:
    """启动当前批次中已经满足执行条件的节点。"""
    ready_runs = resolve_ready_node_runs(workflow_run_id)
    launched_runs: List[WorkflowNodeRun] = []
    for run in ready_runs:
        enqueue_node_run(run)
        launched_runs.append(run)
    sync_workflow_run_status(workflow_run_id)
    return launched_runs


def sync_workflow_run_status(workflow_run_id: str) -> None:
    """根据节点运行状态同步批次状态。"""
    workflow_run = WorkflowRun.objects.filter(id=workflow_run_id).first()
    if not workflow_run:
        return

    runs = list(WorkflowNodeRun.objects.filter(workflow_run_id=workflow_run_id).only('status', 'node_key'))
    if not runs:
        return

    now = timezone.now()
    statuses = {run.status for run in runs}
    update_fields = ['updated_at']
    if any(status in {'running', 'waiting_callback', 'queued'} for status in statuses):
        workflow_run.status = 'running'
        workflow_run.started_at = workflow_run.started_at or now
        update_fields.extend(['status', 'started_at'])
    elif 'failed' in statuses:
        workflow_run.status = 'failed'
        workflow_run.completed_at = now
        update_fields.extend(['status', 'completed_at'])
    elif statuses.issubset({'completed', 'blocked'}):
        workflow_run.status = 'completed'
        workflow_run.completed_at = now
        update_fields.extend(['status', 'completed_at'])
    elif 'cancelled' in statuses and statuses.issubset({'cancelled', 'completed', 'blocked'}):
        workflow_run.status = 'cancelled'
        workflow_run.completed_at = now
        update_fields.extend(['status', 'completed_at'])
    else:
        workflow_run.status = 'pending'
        update_fields.append('status')

    current_run = next((run for run in runs if run.status in ACTIVE_NODE_RUN_STATUSES), None)
    workflow_run.current_node_key = current_run.node_key if current_run else ''
    update_fields.append('current_node_key')
    workflow_run.save(update_fields=list(dict.fromkeys(update_fields)))


@transaction.atomic
def resolve_ready_node_runs(workflow_run_id: str) -> List[WorkflowNodeRun]:
    """查找当前批次中已满足上游条件的待执行节点。"""
    node_runs = list(
        WorkflowNodeRun.objects
        .select_related('node', 'canvas', 'workflow_run')
        .filter(workflow_run_id=workflow_run_id)
    )
    run_by_node_id = {
        str(run.node_id): run
        for run in node_runs
        if run.node_id
    }
    ready_runs: List[WorkflowNodeRun] = []

    for run in node_runs:
        if run.status != 'pending' or not run.node_id:
            continue
        context = run.execution_context or {}
        upstream_ids = [node['id'] for node in context['upstream_nodes']] if context else list(
            WorkflowEdge.objects
            .filter(canvas=run.canvas, is_enabled=True, target_node_id=run.node_id)
            .values_list('source_node_id', flat=True)
        )
        upstream_runs = [run_by_node_id.get(str(node_id)) for node_id in upstream_ids if str(node_id) in run_by_node_id]
        if any(upstream_run and upstream_run.status in ACTIVE_NODE_RUN_STATUSES for upstream_run in upstream_runs):
            continue
        if any(upstream_run and upstream_run.status in {'failed', 'cancelled', 'blocked'} for upstream_run in upstream_runs):
            run.status = 'blocked'
            run.error_message = '存在失败或被阻断的上游节点'
            run.completed_at = timezone.now()
            run.save(update_fields=['status', 'error_message', 'completed_at', 'updated_at'])
            create_node_run_event(run, 'run_blocked', {'reason': 'upstream_failed'})
            update_node_execution_facts(run, status='blocked')
            continue
        if upstream_ids and any(upstream_run is None or upstream_run.status != 'completed' for upstream_run in upstream_runs):
            continue
        ready_runs.append(run)
    return ready_runs


@transaction.atomic
def block_downstream_pending_runs(node_run: WorkflowNodeRun, reason: str = 'upstream_failed') -> None:
    """当节点失败时，阻断同批次下游待执行节点。"""
    if not node_run.workflow_run_id or not node_run.canvas_id or not node_run.node_id:
        return
    if node_run.execution_context:
        planned = list(WorkflowNodeRun.objects.filter(workflow_run_id=node_run.workflow_run_id))
        visited = {str(node_run.node_id)}
        while True:
            children = {str(run.node_id) for run in planned if any(
                node['id'] in visited for node in (run.execution_context or {}).get('upstream_nodes', []))}
            if children <= visited:
                break
            visited.update(children)
        downstream_ids = list(visited - {str(node_run.node_id)})
    else:
        downstream_ids = get_downstream_node_ids(node_run.canvas, [node_run.node_id])
    if not downstream_ids:
        return
    pending_runs = list(
        WorkflowNodeRun.objects
        .select_related('node')
        .filter(
            workflow_run_id=node_run.workflow_run_id,
            node_id__in=downstream_ids,
            status='pending',
        )
    )
    now = timezone.now()
    for pending_run in pending_runs:
        pending_run.status = 'blocked'
        pending_run.error_message = '上游节点执行失败，已阻断'
        pending_run.completed_at = now
        pending_run.save(update_fields=['status', 'error_message', 'completed_at', 'updated_at'])
        create_node_run_event(pending_run, 'run_blocked', {'reason': reason, 'upstream_node_run_id': str(node_run.id)})
        update_node_execution_facts(pending_run, status='blocked')


def mark_downstream_nodes_stale(
    canvas,
    source_node_ids: Iterable[str | int],
    include_sources: bool = False,
    exclude_node_ids: Optional[Iterable[str | int]] = None,
) -> List[str]:
    """将下游节点标记为 stale；未执行过的节点标记为 dirty。"""
    source_node_ids = list(source_node_ids)
    downstream_ids = get_downstream_node_ids(canvas, source_node_ids)
    if include_sources:
        downstream_ids = [*{*downstream_ids, *[str(node_id) for node_id in source_node_ids if node_id]}]
    excluded_ids = {str(node_id) for node_id in (exclude_node_ids or []) if node_id}
    if excluded_ids:
        downstream_ids = [node_id for node_id in downstream_ids if str(node_id) not in excluded_ids]

    if not downstream_ids:
        return []

    queryset = WorkflowNode.objects.filter(id__in=downstream_ids).exclude(status='running')
    stale_ids = list(queryset.filter(status__in=['completed', 'failed', 'stale']).values_list('id', flat=True))
    dirty_ids = list(queryset.exclude(status__in=['completed', 'failed', 'stale', 'running']).values_list('id', flat=True))

    if stale_ids:
        WorkflowNode.objects.filter(id__in=stale_ids).update(status='stale', updated_at=timezone.now())
    if dirty_ids:
        WorkflowNode.objects.filter(id__in=dirty_ids).update(status='dirty', updated_at=timezone.now())
    return [str(node_id) for node_id in downstream_ids]


def _ensure_stage(project: Project, stage_name: str) -> ProjectStage:
    ensure_project_stages(project=project, stage_types=[stage_name])
    return ProjectStage.objects.get(project=project, stage_type=stage_name)


def _mark_stage(project: Project, stage_name: str, *, status_value: str = 'completed', output_data: Optional[dict] = None) -> None:
    ensure_project_stages(project=project, stage_types=[stage_name])
    defaults = {
        'status': status_value,
        'started_at': timezone.now(),
        'completed_at': timezone.now() if status_value in ('completed', 'skipped') else None,
        'error_message': '',
    }
    if output_data is not None:
        defaults['output_data'] = output_data
    ProjectStage.objects.filter(project=project, stage_type=stage_name).update(**defaults)


def media_storyboard_targets(project_id):
    return {
        'project_id': str(project_id),
        'by_sequence': {
            str(sequence): str(identity)
            for sequence, identity in Storyboard.objects.filter(project_id=project_id)
            .values_list('sequence_number', 'pk')
        },
    }


def _batch_upstream_node_ids(run):
    contexts = {
        str(node_id): context or {}
        for node_id, context in WorkflowNodeRun.objects.filter(
            workflow_run_id=run.workflow_run_id, canvas_id=run.canvas_id, node_id__isnull=False,
        ).values_list('node_id', 'execution_context')
    }
    batch_ids = set(run.execution_context['batch_node_ids'])
    pending = [node['id'] for node in run.execution_context.get('upstream_nodes', [])]
    visited = set()
    while pending:
        node_id = pending.pop()
        if node_id in visited or node_id not in batch_ids:
            continue
        visited.add(node_id)
        pending.extend(node['id'] for node in contexts.get(node_id, {}).get('upstream_nodes', []))
    return visited


def _resolve_storyboard(project_id, item: Dict[str, Any], *, targets=None, media_run=None, upstream_ids=None) -> Storyboard:
    from .state_service import StateConflict

    storyboard_id = item.get('storyboard_id') or item.get('id')
    sequence_number = item.get('sequence_number')
    if not storyboard_id and sequence_number in (None, ''):
        raise ValueError('缺少 storyboard_id 或 sequence_number')
    if targets is not None:
        if targets['project_id'] != str(project_id):
            raise StateConflict('回填目标项目已变化，请重新执行。')
        if not storyboard_id:
            storyboard_id = targets['by_sequence'].get(str(int(sequence_number)))
            if not storyboard_id:
                if not media_run.workflow_run_id:
                    raise StateConflict('无法确认新增分镜属于本次工作流，请指定分镜 ID。')
                bindings = WorkflowBinding.objects.filter(
                    workflow_run_id=media_run.workflow_run_id,
                    canvas_id=media_run.canvas_id,
                    node_run__workflow_run_id=media_run.workflow_run_id,
                    node_run__canvas_id=media_run.canvas_id,
                    node_run__node_type='storyboard',
                    node_run__status='completed',
                    binding_type='storyboard',
                    sequence_number=sequence_number,
                )
                if upstream_ids is not None:
                    bindings = bindings.filter(node_run__node_id__in=upstream_ids())
                bindings = bindings.order_by().values_list('target_id', flat=True).distinct()
                matches = list(bindings[:2])
                if len(matches) != 1:
                    raise StateConflict('无法确认新增分镜属于本次工作流，请指定分镜 ID。')
                storyboard_id = matches[0]
    lookup = {'pk': storyboard_id} if storyboard_id else {'sequence_number': sequence_number}
    try:
        return Storyboard.objects.get(project_id=project_id, **lookup)
    except Storyboard.DoesNotExist as exc:
        raise StateConflict('回填目标分镜已不存在，请核对当前分镜后重新执行。') from exc


def _resolve_or_create_storyboard_binding(node_run: WorkflowNodeRun, storyboard: Storyboard) -> None:
    WorkflowBinding.objects.update_or_create(
        workflow_run=node_run.workflow_run,
        canvas=node_run.canvas,
        node=node_run.node,
        node_run=node_run,
        binding_type='storyboard',
        target_key=f'storyboard:{storyboard.sequence_number}',
        defaults={
            'target_id': str(storyboard.id),
            'sequence_number': storyboard.sequence_number,
            'metadata': {},
        },
    )


def _update_generated_media(media, fields):
    changed = []
    for field, value in fields.items():
        if getattr(media, field) != value:
            setattr(media, field, value)
            changed.append(field)
    if changed:
        media.save(update_fields=[*changed, 'updated_at'])


def _upsert_generated_image(
    *,
    node_run: WorkflowNodeRun,
    storyboard: Storyboard,
    image_payload: Dict[str, Any],
    index: int,
) -> GeneratedImage:
    target_key = str(
        image_payload.get('external_task_id')
        or image_payload.get('id')
        or image_payload.get('image_url')
        or f'{storyboard.sequence_number}:{index}'
    )
    binding = WorkflowBinding.objects.filter(
        workflow_run=node_run.workflow_run,
        canvas=node_run.canvas,
        node=node_run.node,
        node_run=node_run,
        binding_type='image',
        target_key=target_key,
    ).first()

    defaults = {
        'storyboard': storyboard,
        'image_url': image_payload.get('image_url') or image_payload.get('url') or '',
        'thumbnail_url': image_payload.get('thumbnail_url') or '',
        'generation_params': {
            **(image_payload.get('generation_params') or {}),
            'external_task_id': image_payload.get('external_task_id') or node_run.external_task_id,
            'source_node_run_id': str(node_run.id),
        },
        'status': image_payload.get('status') or 'completed',
        'width': image_payload.get('width') or 0,
        'height': image_payload.get('height') or 0,
        'file_size': image_payload.get('file_size') or 0,
    }
    if not defaults['image_url']:
        raise ValueError('图片回填缺少 image_url')

    if binding:
        image = GeneratedImage.objects.get(id=binding.target_id)
        _update_generated_media(image, defaults)
    else:
        image = GeneratedImage.objects.create(**defaults)
        WorkflowBinding.objects.create(
            workflow_run=node_run.workflow_run,
            canvas=node_run.canvas,
            node=node_run.node,
            node_run=node_run,
            binding_type='image',
            target_id=str(image.id),
            target_key=target_key,
            sequence_number=storyboard.sequence_number,
            metadata={},
        )
    return image


def _resolve_image_for_video(node_run: WorkflowNodeRun, storyboard: Storyboard, video_payload: Dict[str, Any]) -> GeneratedImage:
    image_id = video_payload.get('image_id')
    if image_id:
        return GeneratedImage.objects.get(id=image_id, storyboard=storyboard)
    image = GeneratedImage.objects.filter(storyboard=storyboard).order_by('-created_at').first()
    if not image:
        raise ValueError(f'分镜 {storyboard.sequence_number} 缺少可关联图片')
    return image


def _resolve_camera_for_video(node_run: WorkflowNodeRun, storyboard: Storyboard, video_payload: Dict[str, Any]) -> CameraMovement:
    camera_id = video_payload.get('camera_movement_id')
    if camera_id:
        return CameraMovement.objects.get(id=camera_id, storyboard=storyboard)
    camera = CameraMovement.objects.filter(storyboard=storyboard).first()
    if not camera:
        raise ValueError(f'分镜 {storyboard.sequence_number} 缺少可关联运镜')
    return camera


def _upsert_generated_video(
    *,
    node_run: WorkflowNodeRun,
    storyboard: Storyboard,
    video_payload: Dict[str, Any],
    index: int,
) -> GeneratedVideo:
    target_key = str(
        video_payload.get('external_task_id')
        or video_payload.get('id')
        or video_payload.get('video_url')
        or f'{storyboard.sequence_number}:{index}'
    )
    binding = WorkflowBinding.objects.filter(
        workflow_run=node_run.workflow_run,
        canvas=node_run.canvas,
        node=node_run.node,
        node_run=node_run,
        binding_type='video',
        target_key=target_key,
    ).first()
    video = GeneratedVideo.objects.select_related('image', 'camera_movement').get(id=binding.target_id) if binding else None
    same_storyboard = video is not None and video.storyboard_id == storyboard.pk
    image = (
        video.image if same_storyboard and not video_payload.get('image_id')
        else _resolve_image_for_video(node_run, storyboard, video_payload)
    )
    camera = (
        video.camera_movement if same_storyboard and not video_payload.get('camera_movement_id')
        else _resolve_camera_for_video(node_run, storyboard, video_payload)
    )

    defaults = {
        'storyboard': storyboard,
        'image': image,
        'camera_movement': camera,
        'video_url': video_payload.get('video_url') or video_payload.get('url') or '',
        'thumbnail_url': video_payload.get('thumbnail_url') or '',
        'duration': video_payload.get('duration') or 0,
        'width': video_payload.get('width') or 0,
        'height': video_payload.get('height') or 0,
        'fps': video_payload.get('fps') or 24,
        'file_size': video_payload.get('file_size') or 0,
        'generation_params': {
            **(video_payload.get('generation_params') or {}),
            'external_task_id': video_payload.get('external_task_id') or node_run.external_task_id,
            'source_node_run_id': str(node_run.id),
        },
        'status': video_payload.get('status') or 'completed',
    }
    if not defaults['video_url']:
        raise ValueError('视频回填缺少 video_url')

    if video is not None:
        _update_generated_media(video, defaults)
    else:
        video = GeneratedVideo.objects.create(**defaults)
        WorkflowBinding.objects.create(
            workflow_run=node_run.workflow_run,
            canvas=node_run.canvas,
            node=node_run.node,
            node_run=node_run,
            binding_type='video',
            target_id=str(video.id),
            target_key=target_key,
            sequence_number=storyboard.sequence_number,
            metadata={},
        )
    return video


def auto_apply_workflow_node_result(node_run):
    from .state_service import StateConflict

    try:
        apply_workflow_node_result(node_run)
    except StateConflict as exc:
        if node_run.status != 'completed' or node_run.node_type not in (
            'rewrite', 'asset_extraction', 'storyboard', 'camera_movement',
            'image_generation', 'video_generation',
        ):
            raise
        message = str(exc.detail)
        create_node_run_event(node_run, 'apply_conflict', {'message': message})
        return message
    return ''


def _check_storyboard_base(node_run, project, revision):
    from .state_service import StateConflict

    base = (node_run.execution_context or {}).get('storyboard_base', node_run.legacy_storyboard_base)
    if base is not None and (
        base['project_id'] != str(project.pk) or base['revision'] != revision
    ):
        raise StateConflict('分镜版本已变化，请核对最新内容后重新执行。')


def asset_extraction_revision(project_id, *, lock=False):
    from .state_service import fingerprint

    stages = ProjectStage.objects.filter(project_id=project_id, stage_type='asset_extraction')
    if lock:
        stages = stages.select_for_update()
    output = stages.values_list('output_data', flat=True).first()
    return fingerprint(output)


@transaction.atomic
def apply_workflow_node_result(node_run: WorkflowNodeRun) -> Dict[str, Any]:
    """将节点标准化输出回填到 ai_story 领域模型。"""

    from django.shortcuts import get_object_or_404
    from .models import WorkflowCanvas
    from .state_service import StateConflict, fingerprint

    if node_run.canvas_id:
        get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=node_run.canvas_id)
    node_run = get_object_or_404(WorkflowNodeRun.objects.select_for_update(), pk=node_run.pk)
    if node_run.execution_context and node_run.status != 'completed':
        raise StateConflict('共享运行完成后才可回填结果。')
    superseded = node_run.node_id and WorkflowNodeRun.objects.filter(
        node_id=node_run.node_id, sequence__gt=node_run.sequence,
    ).exists()
    receipt_types = ('asset_extraction', 'camera_movement', 'image_generation', 'video_generation')
    if superseded and node_run.node_type not in ('rewrite', 'storyboard', *receipt_types):
        raise StateConflict('已有更新的节点运行，请核对最新结果后再回填。')

    project = None
    if node_run.canvas and node_run.canvas.project_id:
        project = node_run.canvas.project
    elif node_run.workflow_run and node_run.workflow_run.project_id:
        project = node_run.workflow_run.project
    if not project:
        raise ValueError('当前节点运行未绑定 project，无法回填')
    if node_run.node_type in ('storyboard', *receipt_types):
        project = Project.objects.select_for_update().get(pk=project.pk)

    payload = _payload_dict(node_run)
    node_type = node_run.node_type
    media_targets = (node_run.execution_context or {}).get(
        'media_storyboard_targets', (node_run.legacy_storyboard_base or {}).get('media_targets'),
    )
    batch_upstream_ids = None

    def read_batch_upstream_ids():
        nonlocal batch_upstream_ids
        if batch_upstream_ids is None:
            batch_upstream_ids = _batch_upstream_node_ids(node_run)
        return batch_upstream_ids

    upstream_ids = read_batch_upstream_ids if 'batch_node_ids' in node_run.execution_context else None

    if node_type in receipt_types:
        receipt_key = {'node_run': node_run, 'binding_type': 'stage', 'target_key': node_type}
        digest = fingerprint(payload)
        receipt = WorkflowBinding.objects.filter(**receipt_key).first()
        if receipt and 'result' in receipt.metadata:
            if receipt.target_id != str(project.pk) or receipt.metadata['fingerprint'] != digest:
                raise StateConflict('该运行已回填其他结果，请核对原记录。')
            return receipt.metadata['result']
        if superseded:
            raise StateConflict('已有更新的节点运行，请核对最新结果后再回填。')

    if node_type == 'rewrite':
        binding_key = {
            'workflow_run': node_run.workflow_run,
            'canvas': node_run.canvas,
            'node': node_run.node,
            'node_run': node_run,
            'binding_type': 'stage',
            'target_key': 'rewrite',
        }
        digest = fingerprint(payload)
        binding = WorkflowBinding.objects.filter(**binding_key).first()
        if binding and 'rewrite_fingerprint' in binding.metadata:
            if binding.metadata['rewrite_fingerprint'] != digest or binding.metadata['project_id'] != str(project.pk):
                raise StateConflict('该运行已回填其他结果，请核对原记录。')
            return {'node_type': node_type, 'rewrite_id': binding.target_id}
        if superseded:
            raise StateConflict('已有更新的节点运行，请核对最新结果后再回填。')
        base = (node_run.execution_context or {}).get('rewrite_base', node_run.legacy_rewrite_base)
        if base is not None and base['project_id'] != str(project.pk):
            raise StateConflict('项目绑定已变化，请重新执行后再回填。')
        rewritten_text = payload.get('rewritten_text')
        if rewritten_text in (None, ''):
            raise ValueError('rewrite 节点缺少 rewritten_text')
        rewrite = save_rewrite(
            project,
            {
                'original_text': payload.get('original_text') or project.original_topic,
                'rewritten_text': rewritten_text,
                'generation_metadata': payload.get('generation_metadata') or {},
            },
            base_revision=base['revision'] if base is not None else UNSPECIFIED_REVISION,
        )
        _mark_stage(project, 'rewrite', output_data=payload)
        WorkflowBinding.objects.update_or_create(
            **binding_key,
            defaults={
                'target_id': str(rewrite.id),
                'metadata': {'rewrite_fingerprint': digest, 'project_id': str(project.pk)},
            },
        )
        return {'node_type': node_type, 'rewrite_id': str(rewrite.id)}

    if node_type == 'storyboard':
        from apps.projects.models import StoryboardStateChange
        from apps.projects.storyboard_state import record_system_change, save_generated_storyboard, snapshot

        storyboards = _storyboard_items(payload)
        if not storyboards:
            raise ValueError('storyboard 节点缺少 storyboards')
        request_id = f'workflow-apply:{node_run.pk}'
        digest = fingerprint(payload)
        previous = StoryboardStateChange.objects.filter(
            project=project, source='system', actor__isnull=True, request_id=request_id,
        ).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('该运行已回填其他结果，请核对原记录。')
            by_sequence = {int(row['sequence_number']): row for row in previous.after['storyboards']}
            return {'node_type': node_type, 'storyboards': [
                {'storyboard_id': by_sequence[int(item['sequence_number'])]['id'],
                 'sequence_number': by_sequence[int(item['sequence_number'])]['sequence_number']}
                for item in storyboards
            ]}
        if superseded:
            raise StateConflict('已有更新的节点运行，请核对最新结果后再回填。')
        before = snapshot(project)
        _check_storyboard_base(node_run, project, before['revision'])
        results = []
        for item in storyboards:
            sequence_number = item.get('sequence_number')
            if sequence_number in (None, ''):
                raise ValueError('分镜回填缺少 sequence_number')
            fields = {
                'scene_description': item.get('scene_description') or '',
                'narration_text': item.get('narration_text') or '',
                'image_prompt': item.get('image_prompt') or '',
                'duration_seconds': item.get('duration_seconds') or 3.0,
                'generation_metadata': item.get('generation_metadata') or {},
            }
            storyboard = save_generated_storyboard(project, sequence_number, fields)
            _resolve_or_create_storyboard_binding(node_run, storyboard)
            results.append({'storyboard_id': str(storyboard.id), 'sequence_number': storyboard.sequence_number})
        _mark_stage(project, 'storyboard', output_data=payload)
        record_system_change(project, before, request_id=request_id, digest=digest)
        return {'node_type': node_type, 'storyboards': results}

    if node_type == 'asset_extraction':
        base = (node_run.execution_context or {}).get(
            'asset_extraction_base', node_run.legacy_asset_extraction_base,
        )
        if base is not None and (
            base['project_id'] != str(project.pk)
            or base['revision'] != asset_extraction_revision(project.pk, lock=True)
        ):
            raise StateConflict('资产抽取阶段已更新，请核对最新内容后重新执行。')
        items = _asset_items(payload)
        if not items:
            raise ValueError('asset_extraction 节点缺少 items')
        _mark_stage(project, 'asset_extraction', output_data={
            'source_text': payload.get('source_text') or payload.get('raw_text') or '',
            'source_type': payload.get('source_type') or 'manual',
            'summary': payload.get('summary') or '',
            'items': items,
            'raw_text': payload.get('text') or '',
            'prompt_template_id': payload.get('prompt_template_id') or '',
            'prompt_template_name': payload.get('prompt_template_name') or '',
        })
        result = {'node_type': node_type, 'items_count': len(items)}

    elif node_type == 'camera_movement':
        from apps.projects.storyboard_state import record_system_change, save_camera_movement, snapshot

        storyboards = _storyboard_items(payload)
        if not storyboards:
            raise ValueError('camera_movement 节点缺少 storyboards')
        before = snapshot(project)
        _check_storyboard_base(node_run, project, before['revision'])
        results = []
        for item in storyboards:
            storyboard = _resolve_storyboard(project.id, item)
            camera_payload = item.get('camera_movement') or item
            camera = save_camera_movement(
                storyboard,
                {
                    'movement_type': camera_payload.get('movement_type') or '',
                    'movement_params': camera_payload.get('movement_params') or {},
                    'generation_metadata': camera_payload.get('generation_metadata') or {},
                },
            )
            WorkflowBinding.objects.update_or_create(
                workflow_run=node_run.workflow_run,
                canvas=node_run.canvas,
                node=node_run.node,
                node_run=node_run,
                binding_type='camera',
                target_key=f'camera:{storyboard.sequence_number}',
                defaults={
                    'target_id': str(camera.id),
                    'sequence_number': storyboard.sequence_number,
                    'metadata': {},
                },
            )
            results.append({'camera_id': str(camera.id), 'storyboard_id': str(storyboard.id)})
        _mark_stage(project, 'camera_movement', output_data=payload)
        record_system_change(project, before, request_id=f'workflow-camera:{node_run.pk}',
                             digest=digest, record_unchanged=False)
        result = {'node_type': node_type, 'cameras': results}

    elif node_type == 'image_generation':
        from apps.projects.storyboard_state import record_system_change, snapshot

        storyboards = _storyboard_items(payload)
        if not storyboards:
            raise ValueError('image_generation 节点缺少 storyboards')
        before = snapshot(project)
        results = []
        for item in storyboards:
            storyboard = _resolve_storyboard(
                project.id, item, targets=media_targets, media_run=node_run, upstream_ids=upstream_ids,
            )
            images = item.get('images') or []
            if not isinstance(images, list) or not images:
                continue
            for index, image_payload in enumerate(images, start=1):
                image = _upsert_generated_image(
                    node_run=node_run,
                    storyboard=storyboard,
                    image_payload=image_payload,
                    index=index,
                )
                results.append({'image_id': str(image.id), 'storyboard_id': str(storyboard.id)})
        _mark_stage(project, 'image_generation', output_data=payload)
        record_system_change(project, before, request_id=f'workflow-image:{node_run.pk}',
                             digest=digest, record_unchanged=False)
        result = {'node_type': node_type, 'images': results}

    elif node_type == 'video_generation':
        from apps.projects.storyboard_state import record_system_change, snapshot

        storyboards = _storyboard_items(payload)
        if not storyboards:
            raise ValueError('video_generation 节点缺少 storyboards')
        before = snapshot(project)
        results = []
        for item in storyboards:
            storyboard = _resolve_storyboard(
                project.id, item, targets=media_targets, media_run=node_run, upstream_ids=upstream_ids,
            )
            videos = item.get('videos') or []
            if not isinstance(videos, list) or not videos:
                continue
            for index, video_payload in enumerate(videos, start=1):
                video = _upsert_generated_video(
                    node_run=node_run,
                    storyboard=storyboard,
                    video_payload=video_payload,
                    index=index,
                )
                results.append({'video_id': str(video.id), 'storyboard_id': str(storyboard.id)})
        _mark_stage(project, 'video_generation', output_data=payload)
        record_system_change(project, before, request_id=f'workflow-video:{node_run.pk}',
                             digest=digest, record_unchanged=False)
        result = {'node_type': node_type, 'videos': results}

    else:
        raise ValueError(f'暂不支持节点类型 {node_type} 的回填')

    metadata = {'fingerprint': digest, 'result': result}
    if node_type == 'asset_extraction':
        metadata['items_count'] = result['items_count']
    WorkflowBinding.objects.update_or_create(**receipt_key, defaults={
        'workflow_run': node_run.workflow_run, 'canvas': node_run.canvas, 'node': node_run.node,
        'target_id': str(project.pk), 'metadata': metadata,
    })
    return result


@transaction.atomic
def update_node_execution_facts(node_run: WorkflowNodeRun, **updates) -> None:
    if not node_run.node_id:
        return
    node = node_run.node
    WorkflowNode.objects.filter(pk=node.pk).update(updated_at=timezone.now(), **updates)
    WorkflowCanvasEvent.objects.create(
        canvas_id=node.canvas_id, kind='execution_result', revision=node.canvas.edit_revision,
        change_id=node_run.pk,
    )


@transaction.atomic
def handle_node_run_completed(node_run: WorkflowNodeRun, *, latest_output: Optional[dict] = None) -> None:
    """节点执行完成后，更新节点状态并传播下游失效。"""
    node = node_run.node
    if not node:
        return

    updates = {
        'status': 'completed',
        'last_executed_at': timezone.now(),
    }
    if latest_output is not None:
        updates['latest_output'] = latest_output
    update_node_execution_facts(node_run, **updates)
    exclude_node_ids: List[str] = []
    if node_run.workflow_run_id:
        exclude_node_ids = list(
            WorkflowNodeRun.objects
            .filter(workflow_run_id=node_run.workflow_run_id)
            .exclude(node_id__isnull=True)
            .exclude(status__in=TERMINAL_NODE_RUN_STATUSES)
            .values_list('node_id', flat=True)
        )
    mark_downstream_nodes_stale(node.canvas, [node.id], exclude_node_ids=exclude_node_ids)
