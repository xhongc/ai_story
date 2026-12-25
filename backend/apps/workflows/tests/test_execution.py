"""Command acceptance and transport failures without any paid model requests."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIClient

from apps.models.models import ModelProvider
from apps.projects.models import Project
from apps.workflows.execution_dispatch import dispatch_node_run, dispatch_pending
from apps.workflows.execution_service import (
    execution_provider,
    submit_node,
    submit_selection,
)
from apps.workflows.models import (
    WorkflowCanvas,
    WorkflowEdge,
    WorkflowExecutionRequest,
    WorkflowNode,
    WorkflowNodeDispatch,
    WorkflowNodeRun,
    WorkflowNodeRunEvent,
    WorkflowNodeSchema,
    WorkflowRun,
)
from apps.workflows.node_capabilities import read_capabilities
from apps.workflows.node_executors.lifecycle import finalize_failure, mark_run_running
from apps.workflows.node_schema_runtime import (
    prepare_node_run_input_payload,
    resolve_node_schema,
)
from apps.workflows.state_service import StateConflict
from apps.workflows.tasks import execute_workflow_node_task


class ExecutionTests(TestCase):
    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET='{"unit":"USD","limit":"1","daily_limit":"1","per_provider_type":{"llm":"0.60"}}')
    def test_node_budget_is_reserved_once_and_rejects_second_command(self):
        payload = {"request_id": "first", "nodes": [{"node_id": str(self.node.pk)}]}
        runs, _ = submit_selection(self.user, self.canvas.pk, payload)
        command = self.canvas.execution_requests.get()
        self.assertEqual(command.payload["node_execution_budget"]["amount"], "0.60")
        self.assertEqual(submit_selection(self.user, self.canvas.pk, payload), (runs, True))
        runs[0].status = "completed"
        runs[0].save(update_fields=["status"])
        with self.assertRaises(ValidationError) as exceeded:
            submit_selection(self.user, self.canvas.pk, {**payload, "request_id": "second"})
        self.assertEqual(exceeded.exception.detail["code"], "node_execution_budget_exceeded")
        self.assertEqual(self.canvas.execution_requests.count(), 1)
        self.assertEqual(self.canvas.node_runs.count(), 1)

    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET='{"unit":"USD","limit":"0.50","daily_limit":"1","per_provider_type":{"llm":"0.60"}}')
    def test_over_budget_node_requires_confirmation_bound_to_original_execution(self):
        payload = {"request_id": "quoted", "input_payload": {"instruction": "original"}}
        with self.assertRaises(ValidationError) as exceeded:
            submit_node(self.user, self.node.pk, payload)
        self.assertFalse(self.canvas.execution_requests.exists())
        approved = {**payload, "budget_approval": str(exceeded.exception.detail["budget_approval"])}
        with self.assertRaisesMessage(ValidationError, "请求已变化"):
            submit_node(self.user, self.node.pk, {**approved, "input_payload": {"instruction": "changed"}})
        old_config = self.node.config_data
        self.node.config_data = {**old_config, "text": "changed"}
        self.node.save(update_fields=["config_data"])
        with self.assertRaisesMessage(ValidationError, "执行参数已变化"):
            submit_node(self.user, self.node.pk, approved)
        self.node.config_data = old_config
        self.node.save(update_fields=["config_data"])
        with self.captureOnCommitCallbacks(execute=True):
            runs, replayed = submit_node(self.user, self.node.pk, approved)
            self.assertFalse(replayed)
            self.assertEqual(submit_node(self.user, self.node.pk, approved), (runs, True))
        self.assertEqual(self.canvas.execution_requests.count(), 1)
        self.assertEqual(self.publish.call_count, 1)

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="execution-owner")
        self.other = get_user_model().objects.create_user(username="execution-other")
        self.project = Project.objects.create(user=self.user, name="Execution")
        self.canvas = WorkflowCanvas.objects.create(
            project=self.project, created_by=self.user, name="Canvas"
        )
        self.node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="text",
            node_type="rewrite",
            config_data={"text": "original", "prompt": "rewrite"},
        )
        self.provider = ModelProvider.objects.create(
            name="LLM",
            provider_type="llm",
            model_name="test-llm",
            api_url="https://example.invalid",
            api_key="never-expose-this-key",
        )
        self.publish = patch(
            "apps.workflows.tasks.execute_workflow_node_task.apply_async"
        ).start()
        self.addCleanup(patch.stopall)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def submit(self, key="request-1", **kwargs):
        body = {
            "request_id": key,
            "input_payload": {"instruction": "shorten", "model": "test-llm"},
        }
        body.update(kwargs)
        with self.captureOnCommitCallbacks(execute=True):
            runs, replayed = submit_node(self.user, self.node.pk, body)
        return runs[0], replayed

    def test_compatibility_endpoints_cannot_mutate_managed_run(self):
        run, _ = self.submit()
        url = f'/api/v1/workflows/node-runs/{run.pk}/'
        for method in (self.client.patch, self.client.put):
            response = method(url, {'status': 'completed'}, format='json')
            self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.assertEqual(self.client.post(url + 'apply/', {}, format='json').status_code, 409)
        callback = self.client.post('/api/v1/workflows/callbacks/', {
            'canvas_id': str(self.canvas.pk), 'node_run_id': str(run.pk),
            'provider': 'linknow', 'event_type': 'task.completed',
            'idempotency_key': 'managed-run-callback', 'status': 'completed',
        }, format='json')
        self.assertEqual(callback.status_code, 409, callback.data)
        self.assertEqual(self.client.get(url).status_code, 200)
        replay, replayed = self.submit()
        self.assertTrue(replayed)
        self.assertEqual(replay.pk, run.pk)
        self.assertEqual(replay.status, 'queued')
        self.publish.assert_called_once()

    def test_same_request_reuses_run_and_dispatch(self):
        run, replayed = self.submit()
        self.assertFalse(replayed)
        again, replayed = self.submit()
        self.assertTrue(replayed)
        self.assertEqual(run.pk, again.pk)
        self.assertEqual(WorkflowExecutionRequest.objects.count(), 1)
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
        self.assertEqual(WorkflowNodeDispatch.objects.count(), 1)
        self.publish.assert_called_once_with(
            args=[str(run.pk)], task_id=str(run.pk), retry=False
        )

    def test_same_key_different_input_conflicts_without_dispatch(self):
        self.submit()
        with self.assertRaises(StateConflict):
            self.submit(input_payload={"instruction": "different", "model": "test-llm"})
        self.assertEqual(self.publish.call_count, 1)

    def test_legacy_key_and_request_id_are_same_identity(self):
        run, _ = self.submit(request_id=None, idempotency_key="legacy")
        again, replayed = self.submit(key="legacy")
        self.assertTrue(replayed)
        self.assertEqual(run.pk, again.pk)

    def test_active_node_rejects_new_request(self):
        self.submit()
        with self.assertRaises(StateConflict):
            self.submit(key="another")
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)

    def test_retry_ignores_new_config_and_disabled_model(self):
        run, _ = self.submit()
        self.node.config_data = {"text": "changed"}
        self.node.save()
        self.provider.is_active = False
        self.provider.save()
        again, replayed = self.submit()
        self.assertTrue(replayed)
        self.assertEqual(run.pk, again.pk)
        self.assertEqual(again.input_payload["original_text"], "original")

    def test_failed_run_is_not_reexecuted_by_same_request(self):
        run, _ = self.submit()
        WorkflowNodeRun.objects.filter(pk=run.pk).update(status="failed")
        self.assertTrue(self.submit()[1])
        self.assertEqual(self.publish.call_count, 1)
        next_run, _ = self.submit(key="explicit-new-request")
        self.assertEqual(next_run.sequence, 2)

    def test_transaction_rollback_publishes_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    submit_node(self.user, self.node.pk, {"request_id": "rollback"})
                    raise RuntimeError("abort")
        self.assertFalse(WorkflowExecutionRequest.objects.exists())
        self.assertFalse(WorkflowNodeDispatch.objects.exists())
        self.assertFalse(WorkflowNodeRunEvent.objects.exists())
        self.publish.assert_not_called()

    def test_committed_pending_intent_can_be_recovered(self):
        # TestCase's outer transaction keeps the original on_commit callback pending.
        runs, _ = submit_node(self.user, self.node.pk, {"request_id": "outbox"})
        self.publish.assert_not_called()
        self.assertEqual(dispatch_pending(), 1)
        self.assertEqual(dispatch_pending(), 0)
        self.assertEqual(runs[0].dispatch.status, "sent")

    def test_ambiguous_delivery_is_durable_and_not_republished(self):
        self.publish.side_effect = ConnectionError("could have reached broker")
        run, _ = self.submit()
        self.assertEqual(
            WorkflowNodeDispatch.objects.get(node_run=run).status, "unknown"
        )
        self.assertTrue(self.submit()[1])
        self.assertEqual(dispatch_pending(), 0)
        self.assertFalse(dispatch_node_run(str(run.pk)))
        self.assertEqual(self.publish.call_count, 1)

    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET='{"unit":"USD","limit":"1","daily_limit":"1","per_provider_type":{"llm":"0.60"}}')
    def test_owner_cancel_releases_unstarted_work_and_replays(self):
        from apps.workflows.image_derivation import workflow_execution_settlement

        run, _ = self.submit()
        endpoint = f'/api/v1/workflows/node-runs/{run.pk}/cancel-unstarted/'
        client = APIClient()
        client.force_authenticate(self.other)
        self.assertEqual(client.post(endpoint).status_code, 404)
        client.force_authenticate(self.user)
        for _ in range(2):
            result = client.post(endpoint)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data['status'], 'cancelled')
        self.assertIsNone(mark_run_running(str(run.pk), str(run.pk)))
        self.assertEqual(run.events.filter(event_type='run_cancelled').count(), 1)
        self.assertEqual(workflow_execution_settlement(self.canvas.execution_requests.get())['state'], 'released')
        second, _ = self.submit(key='after-cancel')
        self.assertIsNotNone(mark_run_running(str(second.pk), str(second.pk)))
        self.assertEqual(client.post(f'/api/v1/workflows/node-runs/{second.pk}/cancel-unstarted/').status_code, 409)

    def test_worker_claim_blocks_duplicate_delivery_and_terminal_replay(self):
        from apps.workflows.models import WorkflowCanvasEvent

        run, _ = self.submit()
        self.assertIsNotNone(mark_run_running(str(run.pk), str(run.pk)))
        self.assertIsNone(mark_run_running(str(run.pk), str(run.pk)))
        self.assertEqual(WorkflowCanvasEvent.objects.filter(
            canvas=self.canvas, kind='execution_result', change_id=run.pk,
        ).count(), 2)
        WorkflowNodeRun.objects.filter(pk=run.pk).update(status="completed")
        with patch("apps.workflows.tasks._dispatch_node_execution") as execute:
            result = execute_workflow_node_task.run(str(run.pk))
        self.assertTrue(result["skipped"])
        execute.assert_not_called()

    def test_authorization_and_disabled_nodes(self):
        from apps.workflows.serializers import WorkflowNodeExecuteSerializer

        adapter = WorkflowNodeExecuteSerializer(data={}, context={"node": self.node})
        adapter.is_valid(raise_exception=True)
        with self.assertRaises(PermissionDenied):
            adapter.save()
        with self.assertRaises(Http404):
            submit_node(self.other, self.node.pk, {"request_id": "foreign"})
        self.node.is_enabled = False
        self.node.save()
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertFalse(WorkflowExecutionRequest.objects.exists())

    def test_model_resolution_is_strict_and_pinned(self):
        with self.assertRaises(ValidationError):
            self.submit(input_payload={"model": "missing-model"})
        run, _ = self.submit()
        self.assertEqual(run.input_payload["model"], str(self.provider.pk))
        self.provider.name = "modified configuration"
        self.provider.save()
        with self.assertRaises(ValidationError):
            execution_provider(run)

    def test_reserved_inputs_unknown_fields_and_non_json_objects_rejected(self):
        for payload in (
            [],
            {"__node_schema": {}},
            {"status": "completed"},
            {"instruction": False},
            {"temperature": float("nan")},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                self.submit(input_payload=payload)
        self.assertFalse(WorkflowExecutionRequest.objects.exists())

    def test_base_revision_and_conflicting_aliases(self):
        with self.assertRaises(StateConflict):
            self.submit(base_revision=99)
        with self.assertRaises(ValidationError):
            self.submit(idempotency_key="different")

    def test_contracts_are_scoped_and_audio_is_truthful(self):
        WorkflowNodeSchema.objects.create(key="mine", name="mine", created_by=self.user)
        WorkflowNodeSchema.objects.create(
            key="private", name="private", created_by=self.other
        )
        catalog = read_capabilities(self.user, self.canvas.pk)
        self.assertEqual([s["key"] for s in catalog["node_schemas"]], ["mine"])
        audio = next(c for c in catalog["node_types"] if c["node_type"] == "audio")
        self.assertEqual(
            audio["execution"]["side_effect"], "existing_audio_passthrough"
        )
        self.assertNotIn("never-expose-this-key", str(catalog))
        with self.assertRaises(Http404):
            read_capabilities(self.other, self.canvas.pk)

    def test_structure_definition_and_upstream_are_frozen(self):
        schema = WorkflowNodeSchema.objects.create(
            key="structure",
            name="old",
            system_prompt="old prompt",
            schema_config={"output_schema": {"items_path": "items"}},
            created_by=self.user,
        )
        self.node.node_type = "dynamic_schema"
        self.node.config_data = {"node_schema_key": schema.key, "text": "local"}
        self.node.save()
        upstream = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="upstream",
            node_type="rewrite",
            latest_output={"text": "upstream original"},
        )
        edge = WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="edge",
            source_node=upstream,
            target_node=self.node,
        )
        run, _ = self.submit(input_payload={"model": "test-llm"})
        schema.system_prompt = "new prompt"
        schema.save()
        upstream.latest_output = {"text": "new output"}
        upstream.save()
        edge.delete()
        self.assertEqual(resolve_node_schema(run).system_prompt, "old prompt")
        self.assertEqual(
            prepare_node_run_input_payload(run)["raw_text"],
            "upstream original\n\nlocal",
        )

    def test_foreign_schema_is_not_executable(self):
        schema = WorkflowNodeSchema.objects.create(
            key="foreign", name="foreign", created_by=self.other
        )
        self.node.node_type = "dynamic_schema"
        self.node.save()
        with self.assertRaises(ValidationError):
            self.submit(input_payload={"node_schema_key": schema.key})
        self.assertFalse(WorkflowNodeRun.objects.exists())

    def test_api_and_service_share_receipts(self):
        run, _ = self.submit()
        response = self.client.post(
            reverse("workflow-node-execute", args=[self.node.pk]),
            {
                "request_id": "request-1",
                "input_payload": {"instruction": "shorten", "model": "test-llm"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], str(run.pk))
        self.assertEqual(response.data["request_id"], "request-1")
        self.assertTrue(response.data["replayed"])
        self.assertEqual(
            response.data["execution_contract"]["provider"]["id"], str(self.provider.pk)
        )
        self.assertEqual(
            response.data["execution_contract"]["contract_version"],
            run.execution_context["contract_version"],
        )

    def test_selection_is_atomic_idempotent_and_waits_for_dependencies(self):
        child = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="child",
            node_type="rewrite",
            config_data={"prompt": "continue"},
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="depends",
            source_node=self.node,
            target_node=child,
        )
        payload = {
            "request_id": "batch",
            "nodes": [{"node_id": str(child.pk)}, {"node_id": str(self.node.pk)}],
        }
        with self.captureOnCommitCallbacks(execute=True):
            runs, replayed = submit_selection(self.user, self.canvas.pk, payload)
        self.assertFalse(replayed)
        self.assertEqual([run.node_id for run in runs], [self.node.pk, child.pk])
        self.assertEqual([run.status for run in runs], ["queued", "pending"])
        again, replayed = submit_selection(self.user, self.canvas.pk, payload)
        self.assertTrue(replayed)
        self.assertEqual([r.pk for r in runs], [r.pk for r in again])
        self.assertEqual(WorkflowRun.objects.count(), 1)
        self.assertEqual(self.publish.call_count, 1)

    def test_selection_validation_rolls_back_everything(self):
        child = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="bad", node_type="custom"
        )
        with (
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaises(ValidationError),
        ):
            submit_selection(
                self.user,
                self.canvas.pk,
                {
                    "request_id": "batch",
                    "nodes": [
                        {"node_id": str(self.node.pk)},
                        {"node_id": str(child.pk)},
                    ],
                },
            )
        self.assertFalse(WorkflowNodeRun.objects.exists())
        self.assertFalse(WorkflowRun.objects.exists())
        self.assertFalse(WorkflowNodeDispatch.objects.exists())
        self.publish.assert_not_called()

    def test_contract_http_and_receipt_lookup_are_read_only_and_scoped(self):
        response = self.client.get(
            reverse("workflow-canvas-node-capabilities", args=[self.canvas.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("models", response.data)
        self.assertFalse(WorkflowNodeRun.objects.exists())
        run, _ = self.submit()
        url = reverse("workflow-canvas-execution-request", args=[self.canvas.pk])
        response = self.client.get(url, {"request_id": "request-1"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["records_complete"])
        self.assertEqual(response.data["runs"][0]["id"], str(run.pk))
        self.assertEqual(response.data["runs"][0]["dispatch_state"]["status"], "sent")
        self.client.force_authenticate(self.other)
        self.assertEqual(
            self.client.get(url, {"request_id": "request-1"}).status_code, 404
        )

    def test_all_supported_types_use_same_acceptance_service(self):
        WorkflowNodeSchema.objects.create(
            key="contract-schema", name="Contract", created_by=self.user
        )
        examples = {
            "text": {"instruction": "rewrite"},
            "image": {"prompt": "a scene"},
            "video": {
                "prompt": "move",
                "image_urls": ["https://example.invalid/frame.png"],
            },
            "dynamicSchema": {
                "raw_text": "a story",
                "node_schema_key": "contract-schema",
            },
            "storyboard": {"raw_text": "a story"},
            "assetExtraction": {"raw_text": "characters"},
            "audio": {"audio_url": "https://example.invalid/audio.wav"},
        }
        for kind, payload in examples.items():
            with self.subTest(kind=kind):
                node = WorkflowNode.objects.create(
                    canvas=self.canvas, node_key="kind-" + kind, node_type=kind
                )
                with self.captureOnCommitCallbacks(execute=True):
                    runs, _ = submit_node(
                        self.user,
                        node.pk,
                        {"request_id": kind, "input_payload": payload},
                    )
                self.assertEqual(runs[0].status, "queued")
                self.assertEqual(runs[0].execution_context["request_id"], kind)
                if kind == "storyboard":
                    from apps.projects.storyboard_state import snapshot

                    self.assertEqual(runs[0].execution_context["storyboard_base"], {
                        "project_id": str(self.project.pk),
                        "revision": snapshot(self.project)["revision"],
                    })
                if kind == "assetExtraction":
                    from apps.workflows.services import asset_extraction_revision

                    self.assertEqual(runs[0].execution_context["asset_extraction_base"], {
                        "project_id": str(self.project.pk),
                        "revision": asset_extraction_revision(self.project.pk),
                    })
        self.assertEqual(self.publish.call_count, len(examples))

    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET="invalid")
    def test_grid_split_needs_no_model_and_acceptance_never_downloads(self):
        self.node.node_type = "image_generation"
        self.node.config_data = {}
        self.node.save()
        with patch("requests.get") as download:
            run, _ = self.submit(
                input_payload={
                    "operation": "grid_split",
                    "source_image_url": "https://example.invalid/grid.png",
                    "grid_rows": 3,
                    "grid_cols": 3,
                }
            )
        self.assertIsNone(run.execution_context["provider"])
        download.assert_not_called()

    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET="invalid")
    def test_uploaded_audio_does_not_require_provider_budget(self):
        self.node.node_type = "audio"
        self.node.config_data = {}
        self.node.save()
        run, _ = self.submit(input_payload={"audio_url": "https://example.invalid/audio.wav"})
        self.assertIsNone(run.execution_context["provider"])
        self.assertNotIn("node_execution_budget", self.canvas.execution_requests.get().payload)

    def test_invalid_shapes_and_unsupported_audio_fail_before_enqueue(self):
        self.node.node_type = "video_generation"
        self.node.save()
        for payload in (
            {"image_urls": {}},
            {"duration_seconds": 1.5},
            {"generate_audio": "false"},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                self.submit(input_payload=payload)
        self.node.node_type = "audio"
        self.node.save()
        with self.assertRaises(ValidationError):
            self.submit(input_payload={"prompt": "sing"})
        self.publish.assert_not_called()

    def test_known_video_limits_are_checked_before_dispatch(self):
        provider = ModelProvider.objects.create(
            name="video",
            provider_type="image2video",
            model_name="metaso-test",
            executor_class="core.ai_client.metaso_h3_client.MetasoH3Client",
            api_url="https://example.invalid",
            api_key="test",
        )
        self.node.node_type = "video_generation"
        self.node.save()
        with self.assertRaises(ValidationError):
            self.submit(
                input_payload={
                    "model": str(provider.pk),
                    "prompt": "move",
                    "image_urls": ["https://example.invalid/frame.png"],
                    "duration_seconds": 5,
                    "resolution": "720p",
                }
            )
        self.publish.assert_not_called()

    def test_legacy_video_duration_and_uploaded_upstream_are_preserved(self):
        provider = ModelProvider.objects.create(
            name="video",
            provider_type="image2video",
            model_name="metaso-test",
            executor_class="core.ai_client.metaso_h3_client.MetasoH3Client",
            api_url="https://example.invalid",
            api_key="test",
        )
        self.node.node_type = "video_generation"
        self.node.config_data = {
            "duration": "10s",
            "aspectRatio": "9:16",
            "resolution": "768P",
            "model": str(provider.pk),
            "prompt": "move",
        }
        self.node.save()
        image = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="uploaded",
            node_type="image_generation",
            config_data={"imageUrl": "https://example.invalid/uploaded.png"},
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="upload-to-video",
            source_node=image,
            target_node=self.node,
        )
        run, _ = self.submit(input_payload={})
        prepared = prepare_node_run_input_payload(run)
        self.assertEqual(prepared["duration_seconds"], 10)
        self.assertEqual(prepared["aspect_ratio"], "9:16")
        self.assertEqual(
            prepared["image_urls"], ["https://example.invalid/uploaded.png"]
        )

    def test_model_call_is_not_repeated_after_task_redelivery(self):
        run, _ = self.submit()
        with patch(
            "apps.workflows.tasks._dispatch_node_execution",
            return_value={
                "output_payload": {},
                "normalized_output": {"text": "done", "rewritten_text": "done"},
            },
        ) as execute:
            execute_workflow_node_task.run(str(run.pk))
            result = execute_workflow_node_task.run(str(run.pk))
        self.assertTrue(result["skipped"])
        self.assertEqual(execute.call_count, 1)

    def test_changed_model_fails_worker_before_call(self):
        run, _ = self.submit()
        self.provider.is_active = False
        self.provider.save()
        with patch("apps.workflows.tasks._dispatch_node_execution") as execute:
            with self.assertRaises(ValidationError):
                execute_workflow_node_task.run(str(run.pk))
        execute.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "failed")

    def test_dependency_failure_uses_frozen_edges(self):
        child = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="dependent",
            node_type="rewrite",
            config_data={"prompt": "continue"},
        )
        edge = WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="frozen",
            source_node=self.node,
            target_node=child,
        )
        with self.captureOnCommitCallbacks(execute=True):
            runs, _ = submit_selection(
                self.user,
                self.canvas.pk,
                {
                    "request_id": "frozen-batch",
                    "nodes": [
                        {"node_id": str(self.node.pk)},
                        {"node_id": str(child.pk)},
                    ],
                },
            )
        edge.delete()
        finalize_failure(str(runs[0].pk), "upstream failed")
        runs[1].refresh_from_db()
        self.assertEqual(runs[1].status, "blocked")
        child.refresh_from_db()
        self.assertEqual(child.status, "blocked")
        from apps.workflows.models import WorkflowCanvasEvent

        self.assertCountEqual(WorkflowCanvasEvent.objects.filter(
            canvas=self.canvas, kind='execution_result',
            change_id__in=[run.pk for run in runs],
        ).values_list('change_id', flat=True), [runs[0].pk, runs[0].pk, runs[1].pk])

    def test_provider_scope_prevents_silent_fallback(self):
        from apps.ai_proxy.views import _pick_provider
        from core.ai_client.provider_scope import provider_scope

        run, _ = self.submit()
        pinned = execution_provider(run)
        with provider_scope(pinned):
            self.assertEqual(_pick_provider("llm", str(pinned.pk)).pk, pinned.pk)
            with self.assertRaises(ValueError):
                _pick_provider("llm", "another-model")
            with self.assertRaises(ValueError):
                _pick_provider("image2video", str(pinned.pk))

    def test_contract_and_schema_version_conflicts_do_not_accept(self):
        with self.assertRaises(StateConflict):
            self.submit(expected_contract_version="stale-contract")
        with self.assertRaises(StateConflict):
            self.submit(expected_schema_version="stale-schema")
        for version in (False, 2):
            with self.assertRaises(ValidationError):
                self.submit(schema_version=version)
        self.assertFalse(WorkflowExecutionRequest.objects.exists())

    def test_long_batch_request_id_has_bounded_child_keys(self):
        with self.captureOnCommitCallbacks(execute=True):
            runs, _ = submit_selection(
                self.user,
                self.canvas.pk,
                {"request_id": "x" * 255, "nodes": [{"node_id": str(self.node.pk)}]},
            )
        self.assertLessEqual(len(runs[0].idempotency_key), 255)

    def test_pending_dependency_cannot_be_claimed_early(self):
        child = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="waiting",
            node_type="rewrite",
            config_data={"prompt": "continue"},
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="waiting",
            source_node=self.node,
            target_node=child,
        )
        with self.captureOnCommitCallbacks(execute=True):
            runs, _ = submit_selection(
                self.user,
                self.canvas.pk,
                {
                    "request_id": "waiting",
                    "nodes": [
                        {"node_id": str(self.node.pk)},
                        {"node_id": str(child.pk)},
                    ],
                },
            )
        self.assertIsNone(mark_run_running(str(runs[1].pk)))

    def test_revoked_owner_cancels_unpublished_task(self):
        runs, _ = submit_node(self.user, self.node.pk, {"request_id": "revoked"})
        self.user.is_active = False
        self.user.save()
        self.assertEqual(dispatch_pending(), 0)
        runs[0].refresh_from_db()
        self.assertEqual(runs[0].status, "cancelled")
        self.assertEqual(runs[0].dispatch.status, "cancelled")
        self.publish.assert_not_called()

    def test_batch_video_uses_new_image_instead_of_old_ui_reference(self):
        source = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="source-image",
            node_type="image_generation",
            config_data={
                "prompt": "a frame",
                "imageUrl": "https://example.invalid/old.png",
            },
            latest_output={"image_url": "https://example.invalid/old.png"},
        )
        child = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="target-video", node_type="video_generation"
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="source-to-video",
            source_node=source,
            target_node=child,
        )
        with self.captureOnCommitCallbacks(execute=True):
            runs, _ = submit_selection(
                self.user,
                self.canvas.pk,
                {
                    "request_id": "new-frame",
                    "nodes": [
                        {"node_id": str(source.pk)},
                        {
                            "node_id": str(child.pk),
                            "input_payload": {
                                "prompt": "move",
                                "image_urls": ["https://example.invalid/old.png"],
                            },
                        },
                    ],
                },
            )
        WorkflowNodeRun.objects.filter(pk=runs[0].pk).update(
            status="completed",
            normalized_output={"image_url": "https://example.invalid/new.png"},
        )
        prepared = prepare_node_run_input_payload(runs[1])
        self.assertEqual(prepared["image_urls"], ["https://example.invalid/new.png"])

    def test_batch_structure_replaces_derived_text_but_keeps_local_instruction(self):
        WorkflowNodeSchema.objects.create(
            key="batch-structure", name="Structure", created_by=self.user
        )
        self.node.latest_output = {"text": "old source"}
        self.node.save()
        child = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="structure-child",
            node_type="dynamic_schema",
            config_data={"node_schema_key": "batch-structure"},
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="source-to-structure",
            source_node=self.node,
            target_node=child,
        )
        with self.captureOnCommitCallbacks(execute=True):
            runs, _ = submit_selection(
                self.user,
                self.canvas.pk,
                {
                    "request_id": "new-text",
                    "nodes": [
                        {"node_id": str(self.node.pk)},
                        {
                            "node_id": str(child.pk),
                            "input_payload": {
                                "raw_text": "old source\n\nlocal requirement",
                                "text": "old source\n\nlocal requirement",
                                "node_text": "local requirement",
                            },
                        },
                    ],
                },
            )
        WorkflowNodeRun.objects.filter(pk=runs[0].pk).update(
            status="completed", normalized_output={"text": "new source"}
        )
        self.assertEqual(
            prepare_node_run_input_payload(runs[1])["raw_text"],
            "new source\n\nlocal requirement",
        )
