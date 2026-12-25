"""工作流节点运行的生命周期管理。"""

from typing import Any, Dict

from django.db import transaction
from django.utils import timezone

from ..models import WorkflowCanvas, WorkflowNodeDispatch, WorkflowNodeRun
from ..node_schema_runtime import apply_node_schema_output_normalization
from ..services import (
    auto_apply_workflow_node_result,
    block_downstream_pending_runs,
    can_auto_apply_workflow_node_result,
    create_node_run_event,
    handle_node_run_completed,
    update_node_execution_facts,
    launch_ready_node_runs,
    sync_workflow_run_status,
)


def mark_run_running(node_run_id: str, task_id: str = '') -> WorkflowNodeRun:
    """将节点运行标记为运行中状态。"""
    with transaction.atomic():
        canvas_id = WorkflowNodeRun.objects.values_list('canvas_id', flat=True).get(pk=node_run_id)
        if canvas_id:
            WorkflowCanvas.objects.select_for_update().get(pk=canvas_id)
        node_run = WorkflowNodeRun.objects.select_for_update().select_related('node').get(id=node_run_id)
        if node_run.status not in {'pending', 'queued'}:
            return None  # Broker redelivery must never repeat a paid call.
        if node_run.execution_context and node_run.status != 'queued':
            return None  # Managed downstream work must first pass dependency scheduling.
        from ..state_auth import execution_grant_live

        context = node_run.execution_context or {}
        if not execution_grant_live(context.get('actor_id'), context.get('agent_grant')):
            _cancel_unstarted_run(node_run, 'authorization_changed', '执行授权已结束，尚未调用模型')
            return None
        node_run.status = 'running'
        node_run.error_message = ''
        node_run.started_at = node_run.started_at or timezone.now()
        update_fields = ['status', 'error_message', 'started_at', 'updated_at']
        if task_id and node_run.external_task_id != task_id:
            node_run.external_task_id = task_id
            update_fields.append('external_task_id')
        node_run.save(update_fields=update_fields)
        update_node_execution_facts(node_run, status='running')
        create_node_run_event(node_run, 'run_started', {'task_id': node_run.external_task_id or task_id})
        WorkflowNodeDispatch.objects.filter(node_run=node_run, status__in=['sending', 'unknown']).update(
            status='sent', error_code='', updated_at=timezone.now())
        if node_run.workflow_run_id:
            sync_workflow_run_status(str(node_run.workflow_run_id))
        return node_run


def _lock_completion_run(node_run_id):
    """Completion and graph editing use the same canvas -> run lock order."""
    canvas_id = WorkflowNodeRun.objects.values_list('canvas_id', flat=True).get(pk=node_run_id)
    if canvas_id:
        WorkflowCanvas.objects.select_for_update().get(pk=canvas_id)
    WorkflowNodeRun.objects.select_for_update().get(pk=node_run_id)
    return WorkflowNodeRun.objects.select_related('node', 'canvas', 'workflow_run').get(pk=node_run_id)


def _cancel_unstarted_run(run, reason, message):
    now = timezone.now()
    run.status = 'cancelled'
    run.error_message = message
    run.completed_at = now
    run.save(update_fields=['status', 'error_message', 'completed_at', 'updated_at'])
    update_node_execution_facts(run, status='cancelled')
    WorkflowNodeDispatch.objects.filter(node_run=run).update(
        status='cancelled', error_code=reason, updated_at=now,
    )
    create_node_run_event(run, 'run_cancelled', {'reason': reason})
    block_downstream_pending_runs(run, reason=reason)
    if run.workflow_run_id:
        sync_workflow_run_status(str(run.workflow_run_id))


@transaction.atomic
def cancel_unstarted_run(user, node_run_id):
    from django.http import Http404
    from ..state_service import StateConflict, owned_canvas

    run = _lock_completion_run(node_run_id)
    if not run.canvas_id:
        raise Http404
    owned_canvas(user, run.canvas_id)
    if not run.execution_context:
        raise StateConflict('此节点运行不支持共享取消。')
    if run.status == 'cancelled' and run.started_at is None:
        return run
    if run.status not in ('pending', 'queued') or run.started_at is not None:
        raise StateConflict('任务已经领取或结束，请核对运行与供应商状态。')
    _cancel_unstarted_run(run, 'user_cancelled', '用户已取消，尚未调用模型')
    return run


def finalize_success(
    node_run_id: str,
    *,
    output_payload: Dict[str, Any],
    normalized_output: Dict[str, Any],
) -> None:
    """将节点运行标记为成功完成，并触发后续处理。"""
    with transaction.atomic():
        node_run = _lock_completion_run(node_run_id)
        node_run.status = 'completed'
        node_run.output_payload = output_payload
        normalized_output = apply_node_schema_output_normalization(
            node_run,
            output_payload=output_payload,
            normalized_output=normalized_output,
        )
        node_run.normalized_output = normalized_output
        node_run.error_message = ''
        node_run.completed_at = timezone.now()
        node_run.save(
            update_fields=['status', 'output_payload', 'normalized_output', 'error_message', 'completed_at', 'updated_at']
        )
        create_node_run_event(node_run, 'run_completed', {'has_output': bool(normalized_output or output_payload)})
        handle_node_run_completed(node_run, latest_output=normalized_output)
        if node_run.workflow_run_id:
            launch_ready_node_runs(str(node_run.workflow_run_id))
            sync_workflow_run_status(str(node_run.workflow_run_id))
        if can_auto_apply_workflow_node_result(node_run):
            auto_apply_workflow_node_result(node_run)


def finalize_failure(node_run_id: str, error_message: str) -> None:
    """将节点运行标记为失败。"""
    error_text = (error_message or '节点执行失败').strip()
    with transaction.atomic():
        node_run = _lock_completion_run(node_run_id)
        node_run.status = 'failed'
        node_run.error_message = error_text
        node_run.completed_at = timezone.now()
        node_run.save(update_fields=['status', 'error_message', 'completed_at', 'updated_at'])
        create_node_run_event(node_run, 'run_failed', {'error_message': error_text})
        update_node_execution_facts(node_run, status='failed')
        if node_run.workflow_run_id:
            block_downstream_pending_runs(node_run)
            sync_workflow_run_status(str(node_run.workflow_run_id))
