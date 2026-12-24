"""工作流节点异步任务。"""

import logging
from typing import Any, Dict

from celery import shared_task

from .models import WorkflowNodeRun
from apps.models.audit import audit_context
from .node_schema_runtime import prepare_node_run_input_payload
from .node_executors import (
    execute_asset_extraction,
    execute_audio,
    execute_dynamic_schema,
    execute_image_generation,
    execute_rewrite,
    execute_storyboard,
    execute_video_generation,
    finalize_failure,
    finalize_success,
    mark_run_running,
)

logger = logging.getLogger(__name__)


def _dispatch_node_execution(node_run: WorkflowNodeRun) -> Dict[str, Any]:
    """根据节点类型分发到对应的执行函数。"""
    input_payload = prepare_node_run_input_payload(node_run)
    if node_run.execution_context:
        # Record the effective dependency inputs, not just the original UI hints.
        node_run.execution_context = {**node_run.execution_context, 'resolved_input': input_payload}
        node_run.save(update_fields=['execution_context', 'updated_at'])
    project = getattr(getattr(node_run, 'canvas', None), 'project', None)
    user_id = getattr(project, 'user_id', None)
    if node_run.node_type == 'rewrite':
        return execute_rewrite(input_payload, user_id=user_id)
    if node_run.node_type == 'asset_extraction':
        return execute_asset_extraction(node_run, input_payload)
    if node_run.node_type == 'storyboard':
        return execute_storyboard(node_run, input_payload)
    if node_run.node_type == 'image_generation':
        return execute_image_generation(input_payload, user_id=user_id)
    if node_run.node_type == 'video_generation':
        return execute_video_generation(input_payload, user_id=user_id)
    if node_run.node_type == 'audio':
        return execute_audio(input_payload)
    if node_run.node_type == 'dynamic_schema':
        return execute_dynamic_schema(node_run, input_payload)
    raise RuntimeError(f'暂不支持节点类型 {node_run.node_type} 的异步执行')


@shared_task(bind=True, autoretry_for=(), retry_backoff=False, retry_kwargs=None)
def execute_workflow_node_task(self, node_run_id: str) -> Dict[str, Any]:
    """异步执行单个工作流节点。"""
    node_run = mark_run_running(node_run_id, self.request.id or '')
    if node_run is None:
        return {'node_run_id': node_run_id, 'skipped': True, 'reason': 'already_claimed_or_terminal'}
    try:
        from core.ai_client.provider_scope import provider_scope
        from .execution_service import execution_provider
        provider = execution_provider(node_run)
        project = node_run.canvas.project
        context = node_run.execution_context or {}
        grant = context.get('agent_grant') or {}
        with provider_scope(provider), audit_context(
            user_id=project.user_id, project_id=str(project.id), source='workflow',
            stage_type=node_run.node_type, node_run_id=str(node_run.id),
            canvas_id=str(node_run.canvas_id), request_id=context.get('request_id'),
            agent_run_id=context.get('agent_run_id') or grant.get('run_id'),
        ):
            result = _dispatch_node_execution(node_run)
        finalize_success(
            node_run_id,
            output_payload=result['output_payload'],
            normalized_output=result['normalized_output'],
        )
        return {
            'success': True,
            'node_run_id': node_run_id,
            'task_id': self.request.id,
        }
    except Exception as exc:
        logger.exception('工作流节点执行失败: node_run_id=%s node_type=%s', node_run_id, node_run.node_type)
        finalize_failure(node_run_id, str(exc))
        raise


@shared_task
def dispatch_pending_workflow_nodes():
    from .execution_dispatch import dispatch_pending
    return dispatch_pending()


@shared_task(ignore_result=True)
def execute_director_capture(job_id):
    from .director_capture import run_capture
    run_capture(job_id)


@shared_task(ignore_result=True)
def recover_director_captures():
    from .director_capture import recover_captures
    recover_captures()


@shared_task(ignore_result=True)
def execute_composition_render(job_id):
    from .composition_render import run_render
    run_render(job_id)


@shared_task(ignore_result=True)
def recover_composition_renders():
    from .composition_render import recover_renders
    recover_renders()
