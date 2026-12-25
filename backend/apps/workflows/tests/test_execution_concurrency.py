"""Real row-lock races; deliberately skipped on SQLite."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from rest_framework.exceptions import ValidationError

from apps.content.models import GeneratedImage, Storyboard
from apps.models.models import ModelProvider
from apps.projects.models import Project, StoryboardEvent
from apps.workflows.execution_dispatch import dispatch_node_run
from apps.workflows.execution_service import submit_node
from apps.workflows.image_derivation import derive_images
from apps.workflows.models import (
    WorkflowCanvas,
    WorkflowExecutionRequest,
    WorkflowNode,
    WorkflowNodeRun,
)
from apps.workflows.node_executors.lifecycle import cancel_unstarted_run, mark_run_running
from apps.workflows.services import apply_workflow_node_result
from apps.workflows.state_service import StateConflict


@skipUnlessDBFeature("has_select_for_update")
class ExecutionConcurrencyTests(TransactionTestCase):
    def test_concurrent_image_backfill_replays_one_receipt(self):
        canvas = self.node.canvas
        storyboard = Storyboard.objects.create(project=canvas.project, sequence_number=1)
        run = WorkflowNodeRun.objects.create(
            canvas=canvas, node_key='image', node_type='image_generation', status='completed',
            normalized_output={'storyboards': [{
                'storyboard_id': str(storyboard.pk),
                'images': [{'image_url': 'https://example.invalid/frame.png'}],
            }]},
        )
        first, second = self.race(lambda _: apply_workflow_node_result(run))

        self.assertEqual(first, second)
        self.assertEqual(GeneratedImage.objects.filter(storyboard=storyboard).count(), 1)
        self.assertEqual(run.bindings.filter(binding_type='stage').count(), 1)
        self.assertEqual(StoryboardEvent.objects.filter(project=canvas.project).count(), 1)

    def test_cancel_and_worker_claim_have_one_winner(self):
        with patch('apps.workflows.tasks.execute_workflow_node_task.apply_async'):
            runs, _ = submit_node(self.user, self.node.pk, {'request_id': 'cancel-claim'})
        run = runs[0]

        def operate(index):
            if index == 0:
                try:
                    cancel_unstarted_run(self.user, run.pk)
                except StateConflict:
                    return False
                return True
            return mark_run_running(str(run.pk)) is not None

        cancelled, claimed = self.race(operate)
        self.assertNotEqual(cancelled, claimed)
        run.refresh_from_db()
        self.assertEqual(run.status, 'cancelled' if cancelled else 'running')
        self.assertEqual(run.started_at is not None, claimed)
        self.assertEqual(run.events.filter(event_type='run_cancelled').count(), int(cancelled))
        self.assertEqual(run.events.filter(event_type='run_started').count(), int(claimed))

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"1","per_image":"0.60","daily_limit":"1"}')
    def test_image_batches_share_daily_budget_under_canvas_lock(self):
        canvas = self.node.canvas
        canvas.state_revision_enforced = True
        canvas.save(update_fields=['state_revision_enforced'])
        source = canvas.nodes.create(node_type='image_generation', node_key='image')
        ModelProvider.objects.create(name='Budget image', provider_type='text2image', model_name='fixture')
        payload = {'operation': 'batch', 'node_id': str(source.pk), 'count': 1,
                   'input_payload': {'prompt': 'Fixture'}, 'request_id': 'first', 'base_revision': 0}
        locking = Event()

        def observe(execute, sql, params, many, context):
            if 'FOR UPDATE' in sql.upper() and WorkflowCanvas._meta.db_table in sql:
                locking.set()
            return execute(sql, params, many, context)

        def submit_second(revision):
            try:
                with connection.execute_wrapper(observe):
                    return derive_images(self.user, canvas.pk, {
                        **payload, 'request_id': 'second', 'base_revision': revision,
                    })
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                first = derive_images(self.user, canvas.pk, payload)
                second = pool.submit(submit_second, first['revision'])
                self.assertTrue(locking.wait(timeout=5))
                self.assertFalse(second.done())
            with self.assertRaisesMessage(ValidationError, '超过画布每日图片批次预算'):
                second.result(timeout=10)
        self.assertEqual(canvas.execution_requests.count(), 1)
        self.assertEqual(canvas.node_runs.count(), 1)
        canvas.refresh_from_db()
        self.assertEqual(canvas.edit_revision, first['revision'])

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="execution-race")
        project = Project.objects.create(user=self.user, name="Race")
        canvas = WorkflowCanvas.objects.create(
            project=project, created_by=self.user, name="Race"
        )
        self.node = WorkflowNode.objects.create(
            canvas=canvas,
            node_key="node",
            node_type="rewrite",
            config_data={"prompt": "rewrite"},
        )
        ModelProvider.objects.create(
            name="race-model",
            provider_type="llm",
            model_name="race-model",
            api_url="https://example.invalid",
            api_key="not-used",
        )

    def race(self, operation):
        barrier = Barrier(2)

        def call(index):
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                return operation(index)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(call, range(2)))

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET='{"unit":"USD","limit":"1","daily_limit":"1","per_provider_type":{"llm":"0.60"}}')
    def test_distinct_nodes_share_daily_budget_under_canvas_lock(self, publish):
        nodes = [self.node, self.node.canvas.nodes.create(
            node_key="second", node_type="rewrite", config_data={"prompt": "rewrite"},
        )]

        def submit(index):
            try:
                submit_node(self.user, nodes[index].pk, {"request_id": f"budget-{index}"})
            except ValidationError as exc:
                return exc.detail["code"]
            return "accepted"

        self.assertCountEqual(self.race(submit), ["accepted", "node_execution_budget_exceeded"])
        self.assertEqual(WorkflowExecutionRequest.objects.count(), 1)
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
        self.assertEqual(publish.call_count, 1)

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    def test_same_request_race_creates_and_dispatches_one_run(self, publish):
        def submit(index):
            runs, replayed = submit_node(
                self.user, self.node.pk, {"request_id": "same"}
            )
            return str(runs[0].pk), replayed

        result = self.race(submit)
        self.assertEqual(result[0][0], result[1][0])
        self.assertEqual(sorted(r[1] for r in result), [False, True])
        self.assertEqual(WorkflowExecutionRequest.objects.count(), 1)
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
        self.assertEqual(publish.call_count, 1)

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    def test_different_requests_cannot_start_same_node_twice(self, publish):
        def submit(index):
            try:
                submit_node(self.user, self.node.pk, {"request_id": f"request-{index}"})
                return "accepted"
            except StateConflict:
                return "conflict"

        self.assertEqual(sorted(self.race(submit)), ["accepted", "conflict"])
        self.assertEqual(publish.call_count, 1)

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    def test_duplicate_worker_delivery_has_one_claim(self, publish):
        runs, _ = submit_node(self.user, self.node.pk, {"request_id": "worker"})
        result = self.race(lambda index: mark_run_running(str(runs[0].pk)) is not None)
        self.assertEqual(sorted(result), [False, True])

    @patch("apps.workflows.execution_dispatch.dispatch_node_run")
    def test_two_dispatchers_publish_once(self, suppressed):
        runs, _ = submit_node(self.user, self.node.pk, {"request_id": "outbox"})
        # dispatch_node_run above is the real imported function, not the patched callback.
        with patch(
            "apps.workflows.tasks.execute_workflow_node_task.apply_async"
        ) as publish:
            result = self.race(lambda index: dispatch_node_run(str(runs[0].pk)))
        self.assertEqual(sorted(result), [False, True])
        self.assertEqual(publish.call_count, 1)


@skipUnlessDBFeature("has_select_for_update")
class AgentExecutionConcurrencyTests(TransactionTestCase):
    setUp = ExecutionConcurrencyTests.setUp
    race = ExecutionConcurrencyTests.race

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    def test_overlapping_batches_cannot_overspend_one_run_per_node_grant(self, publish):
        from rest_framework.exceptions import PermissionDenied
        from apps.workflows.execution_service import submit_execution
        from apps.workflows.state_auth import activate, prepare_execution_authorization

        canvas = self.node.canvas
        canvas.state_revision_enforced = True
        canvas.save()
        second = WorkflowNode.objects.create(
            canvas=canvas,
            node_key="second",
            node_type="rewrite",
            config_data={"prompt": "rewrite"},
        )
        third = WorkflowNode.objects.create(
            canvas=canvas,
            node_key="third",
            node_type="rewrite",
            config_data={"prompt": "rewrite"},
        )
        grant = prepare_execution_authorization(
            self.user,
            canvas.pk,
            {"node_ids": [str(n.pk) for n in (self.node, second, third)]},
        )
        grant.update(scope_key="race", run_id="agent-quota-race")
        activate(self.user.pk, "race", "agent-quota-race")

        def submit(index):
            try:
                nodes = (self.node, second) if index == 0 else (second, third)
                submit_execution(
                    self.user,
                    canvas.pk,
                    [{"node_id": str(n.pk)} for n in nodes],
                    request_id=f"agent-{index}",
                    kind="selection",
                    base_revision=0,
                    agent_grant=grant,
                )
                return "accepted"
            except PermissionDenied:
                return "denied"

        self.assertEqual(sorted(self.race(submit)), ["accepted", "denied"])
        self.assertEqual(WorkflowNodeRun.objects.count(), 2)
        self.assertEqual(WorkflowExecutionRequest.objects.count(), 1)

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    def test_state_commit_and_execution_cannot_cross_the_same_base_version(
        self, publish
    ):
        from rest_framework.exceptions import ValidationError
        from apps.workflows.graph_state import read_graph, commit_graph
        from apps.workflows.execution_service import submit_execution
        from apps.workflows.state_auth import activate, prepare_execution_authorization

        canvas = self.node.canvas
        canvas.state_revision_enforced = True
        canvas.save()
        document = read_graph(self.user, canvas.pk)["document"]
        document["nodes"][0]["config_data"]["prompt"] = "new instruction"
        grant = prepare_execution_authorization(
            self.user, canvas.pk, {"node_ids": [str(self.node.pk)]}
        )
        grant.update(scope_key="race", run_id="agent-edit-race")
        activate(self.user.pk, "race", "agent-edit-race")

        def write(index):
            try:
                if index == 0:
                    commit_graph(
                        self.user,
                        canvas.pk,
                        {
                            "schema_version": 1,
                            "base_revision": 0,
                            "request_id": "edit",
                            "document": document,
                        },
                    )
                    return "edited"
                submit_execution(
                    self.user,
                    canvas.pk,
                    [{"node_id": str(self.node.pk)}],
                    request_id="execute",
                    kind="selection",
                    base_revision=0,
                    agent_grant=grant,
                )
                return "executed"
            except (StateConflict, ValidationError):
                return "rejected"

        result = self.race(write)
        self.assertEqual(result.count("rejected"), 1)
        if "executed" in result:
            self.assertEqual(
                WorkflowNodeRun.objects.get().input_payload["instruction"], "rewrite"
            )
        else:
            self.assertFalse(WorkflowNodeRun.objects.exists())

    @patch("apps.workflows.tasks.execute_workflow_node_task.apply_async")
    def test_completion_and_graph_edit_preserve_runtime_facts_without_lock_inversion(
        self, publish
    ):
        from rest_framework.exceptions import ValidationError
        from apps.workflows.graph_state import read_graph, commit_graph
        from apps.workflows.node_executors.lifecycle import finalize_success

        canvas = self.node.canvas
        canvas.state_revision_enforced = True
        canvas.save()
        runs, _ = submit_node(self.user, self.node.pk, {"request_id": "completing"})
        document = read_graph(self.user, canvas.pk)["document"]
        document["nodes"][0]["title"] = "user edit"

        def finish_or_edit(index):
            if index == 0:
                finalize_success(
                    str(runs[0].pk),
                    output_payload={"text": "actual"},
                    normalized_output={"text": "actual"},
                )
                return "completed"
            try:
                commit_graph(
                    self.user,
                    canvas.pk,
                    {
                        "schema_version": 1,
                        "base_revision": 0,
                        "request_id": "edit-at-completion",
                        "document": document,
                    },
                )
                return "edited"
            except ValidationError:
                return "active-task"

        result = self.race(finish_or_edit)
        self.assertIn("completed", result)
        self.node.refresh_from_db()
        self.assertEqual(self.node.status, "completed")
        self.assertEqual(self.node.latest_output, {"text": "actual"})
