"""Durable, after-commit publication with no blind retry after uncertain delivery."""

import logging

from django.db import transaction
from django.utils import timezone

from .models import WorkflowCanvas, WorkflowNodeDispatch, WorkflowNodeRun

logger = logging.getLogger(__name__)


def enqueue(node_run):
    from .services import create_node_run_event, update_node_execution_facts

    with transaction.atomic():
        WorkflowCanvas.objects.select_for_update().get(pk=node_run.canvas_id)
        run = WorkflowNodeRun.objects.select_for_update().get(pk=node_run.pk)
        if run.status not in {"pending", "queued"}:
            return
        dispatch, _ = WorkflowNodeDispatch.objects.get_or_create(node_run=run)
        if run.status == "pending":
            run.status = "queued"
            # Stable broker task ID is not a provider's external generation ID.
            run.external_task_id = str(run.pk)
            run.save(update_fields=["status", "external_task_id", "updated_at"])
            update_node_execution_facts(run, status="queued")
            create_node_run_event(
                run, "run_queued", {"task_id": str(run.pk), "dispatch": "pending"}
            )
        if dispatch.status == "pending":
            transaction.on_commit(lambda: dispatch_node_run(str(run.pk)))


def dispatch_node_run(run_id):
    # Compare-and-swap allows multiple outbox scanners and on_commit callbacks.
    if not WorkflowNodeDispatch.objects.filter(
        node_run_id=run_id, status="pending"
    ).update(status="sending", updated_at=timezone.now()):
        return False
    try:
        run = WorkflowNodeRun.objects.select_related(
            "canvas__project", "canvas__created_by"
        ).get(pk=run_id)
        if run.status not in {"pending", "queued"}:
            WorkflowNodeDispatch.objects.filter(
                node_run_id=run_id, status="sending"
            ).update(status="cancelled", updated_at=timezone.now())
            return False
        from .state_auth import execution_grant_live

        if (
            not execution_grant_live(
                (run.execution_context or {}).get("actor_id"),
                (run.execution_context or {}).get("agent_grant"),
            )
            or not run.canvas.created_by_id
            or not run.canvas.created_by.is_active
            or run.canvas.project.user_id != run.canvas.created_by_id
        ):
            from .services import (
                block_downstream_pending_runs,
                create_node_run_event,
                sync_workflow_run_status,
                update_node_execution_facts,
            )

            with transaction.atomic():
                WorkflowCanvas.objects.select_for_update().get(pk=run.canvas_id)
                changed = WorkflowNodeRun.objects.filter(
                    pk=run.pk, status__in=["pending", "queued"]
                ).update(
                    status="cancelled",
                    error_message="执行授权已变化，未派发任务",
                    completed_at=timezone.now(),
                )
                WorkflowNodeDispatch.objects.filter(
                    node_run_id=run_id, status="sending"
                ).update(
                    status="cancelled",
                    error_code="authorization_changed",
                    updated_at=timezone.now(),
                )
                if changed:
                    update_node_execution_facts(run, status="cancelled")
                    create_node_run_event(
                        run, "run_cancelled", {"reason": "authorization_changed"}
                    )
                    block_downstream_pending_runs(run, reason="authorization_changed")
                    if run.workflow_run_id:
                        sync_workflow_run_status(str(run.workflow_run_id))
            return False
        # No automatic publish retries: a network exception may follow delivery.
        from .tasks import execute_workflow_node_task

        execute_workflow_node_task.apply_async(
            args=[str(run.pk)], task_id=str(run.pk), retry=False
        )
    except Exception:
        WorkflowNodeDispatch.objects.filter(
            node_run_id=run_id, status="sending"
        ).update(
            status="unknown",
            error_code="broker_delivery_unknown",
            updated_at=timezone.now(),
        )
        logger.warning("Node dispatch delivery uncertain: run=%s", run_id)
        return False
    WorkflowNodeDispatch.objects.filter(node_run_id=run_id, status="sending").update(
        status="sent", error_code="", updated_at=timezone.now()
    )
    return True


def dispatch_pending(limit=100):
    """Recover committed-but-never-published intents only; never replay sending/unknown."""
    ids = list(
        WorkflowNodeDispatch.objects.filter(status="pending")
        .order_by("created_at")
        .values_list("node_run_id", flat=True)[:limit]
    )
    return sum(bool(dispatch_node_run(str(identity))) for identity in ids)
