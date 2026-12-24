"""Real shared-service writes under scoped grants, with all paid calls stubbed."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.workflows import state_auth
from apps.workflows.execution_service import execution_provider
from apps.workflows.models import (
    WorkflowNode,
    WorkflowNodeRun,
    WorkflowExecutionRequest,
)
from apps.workflows.tests import test_execution as fixtures


class NodeExecutionToolTests(TestCase):
    def setUp(self):
        fixtures.ExecutionTests.setUp(self)
        cache.clear()
        self.canvas.state_revision_enforced = True
        self.canvas.save()
        self.scope = "linknow:canvas:execution"
        self.grant = state_auth.prepare_execution_authorization(
            self.user, self.canvas.pk, {"node_ids": [str(self.node.pk)]}
        )
        self.token = self.issue(self.grant)

    def issue(self, grant=None, run_id="agent-run", batch=None):
        state_auth.activate(self.user.pk, self.scope, run_id)
        with patch(
            "apps.agent.services.session_manager.AgentSessionManager.get_stream_payload",
            return_value={
                "user_id": self.user.pk,
                "scope_key": self.scope,
                "ui_context": {"canvas_id": str(self.canvas.pk)},
                "node_execution_authorization": grant,
                "image_batch_authorization": batch,
            },
        ):
            return state_auth.issue_token(self.user, self.canvas.pk, self.scope, run_id)

    def payload(self, **updates):
        return {
            "state_token": self.token,
            "request_id": "command",
            "schema_version": 1,
            "base_revision": 0,
            "nodes": [{"node_id": str(self.node.pk)}],
            **updates,
        }

    def execute(self, **updates):
        with self.captureOnCommitCallbacks(execute=True):
            return call_tool("workflow.execute_nodes", self.payload(**updates))

    def test_reference_executes_under_original_grant_and_revocation_blocks_replay(self):
        self.token = state_auth.token_reference(self.token)
        self.execute()
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
        self.assertEqual(state_auth.execution_claims(self.token)[2]['run_id'], 'agent-run')
        state_auth.revoke(self.user.pk, self.scope, 'agent-run')
        with self.assertRaises(MCPToolError):
            self.execute()
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)

    def test_saved_model_selection_is_pinned_on_execution(self):
        from apps.models.models import ModelProvider

        selected = ModelProvider.objects.create(
            name='Selected model', model_name='chosen-llm', provider_type='llm',
            api_url='https://example.invalid', api_key='fixture',
        )
        graph = call_tool('workflow.read_canvas_graph', {'state_token': self.token})
        node = next(row for row in graph['document']['nodes'] if row['id'] == str(self.node.pk))
        node['config_data']['model'] = str(selected.pk)
        saved = call_tool('workflow.commit_canvas_graph', {
            'state_token': self.token, 'schema_version': 1, 'base_revision': graph['revision'],
            'request_id': 'choose-model', 'document': graph['document'],
        })
        self.publish.assert_not_called()
        self.execute(base_revision=saved['revision'])
        run = WorkflowNodeRun.objects.get()
        self.assertEqual(execution_provider(run), selected)
        self.publish.assert_called_once()

    def test_graph_only_grant_cannot_execute(self):
        self.token = self.issue()
        with self.assertRaises(MCPToolError):
            self.execute()
        self.assertFalse(WorkflowNodeRun.objects.exists())
        self.publish.assert_not_called()

    @override_settings(WORKFLOW_NODE_EXECUTION_BUDGET='{"unit":"USD","limit":"0.50","daily_limit":"1","per_provider_type":{"llm":"0.60"}}')
    def test_completed_run_can_hand_off_node_execution_to_owner(self):
        from apps.agent.models import CanvasAgentRun

        run = CanvasAgentRun.objects.create(
            pk='agent-run', user=self.user, scope_key=self.scope, status='running',
        )
        pending = self.execute(nodes=[{
            'node_id': str(self.node.pk),
            'input_payload': {'model': str(self.provider.pk)},
        }])
        self.assertEqual(pending['status'], 'pending_approval')
        self.assertNotIn('budget_approval', pending)
        self.assertFalse(WorkflowNodeRun.objects.exists())
        state_auth.revoke(self.user.pk, self.scope, run.pk)
        run.status = 'completed'
        run.save(update_fields=['status'])
        client = APIClient()
        client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/approve-agent-node-execution/'
        body = {'approval_id': pending['approval_id']}
        self.assertEqual(client.get(url).data['pending']['approval_id'], pending['approval_id'])
        with self.captureOnCommitCallbacks(execute=True):
            accepted = client.post(url, body)
            self.assertEqual(accepted.status_code, 200, accepted.data)
            self.assertEqual(client.post(url, body).data, accepted.data)
        self.assertIsNone(client.get(url).data['pending'])
        self.assertEqual(execution_provider(WorkflowNodeRun.objects.get()), self.provider)
        self.assertEqual(self.publish.call_count, 1)

    def prepare_batch(self):
        from apps.models.models import ModelProvider

        ModelProvider.objects.create(name='Image', provider_type='text2image',
                                     model_name='batch-model', api_url='https://example.invalid',
                                     api_key='test')
        source = self.canvas.nodes.create(
            node_key='image-source', node_type='image_generation',
            config_data={'prompt': 'Rain', 'model': 'batch-model'},
        )
        return state_auth.prepare_image_batch_authorization(
            self.user, self.canvas.pk, {'node_id': str(source.pk), 'count': 2},
        )

    def image_batch(self, token, **kwargs):
        return call_tool('workflow.execute_image_batch', {
            'state_token': token, 'request_id': 'image-command', **kwargs,
        })

    def test_batch_needs_dedicated_grant_and_cannot_change_quantity(self):
        batch = self.prepare_batch()
        with self.assertRaises(MCPToolError):
            self.image_batch(self.token)
        token = self.issue(batch=batch)
        with self.assertRaises(MCPToolError):
            self.image_batch(token, count=4)
        with self.assertRaises(MCPToolError):
            self.execute(state_token=token)
        self.assertFalse(WorkflowNodeRun.objects.exists())

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"1","per_image":"0.60"}')
    def test_over_budget_agent_batch_requires_owner_confirmation(self):
        from apps.agent.models import CanvasAgentRun

        run = CanvasAgentRun.objects.create(
            pk='agent-run', user=self.user, scope_key=self.scope, status='running',
        )
        pending = self.image_batch(self.issue(batch=self.prepare_batch()))
        self.assertEqual(pending['status'], 'pending_approval')
        self.assertFalse(WorkflowNodeRun.objects.exists())
        client = APIClient()
        client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/approve-agent-image-batch/'
        body = {'approval_id': pending['approval_id']}
        summary = client.get(url).data['pending']
        self.assertEqual(summary['approval_id'], pending['approval_id'])
        self.assertEqual(set(summary), {'approval_id', 'budget', 'node_id', 'count'})
        other = APIClient()
        other.force_authenticate(get_user_model().objects.create_user(username='other-approver'))
        self.assertEqual(other.post(url, body, format='json').status_code, 404)
        state_auth.revoke(self.user.pk, self.scope, run.pk)
        self.assertIsNone(client.get(url).data['pending'])
        self.assertEqual(client.post(url, body, format='json').status_code, 403)
        run.status = 'completed'
        run.save(update_fields=['status'])
        self.assertEqual(client.get(url).data['pending'], summary)
        with self.captureOnCommitCallbacks(execute=True):
            accepted = client.post(url, body, format='json')
            state_auth.activate(self.user.pk, self.scope, 'replacement')
            replay = client.post(url, body, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(replay.data, accepted.data)
        self.assertIsNone(client.get(url).data['pending'])
        self.assertEqual(WorkflowNodeRun.objects.count(), 2)
        self.assertEqual(self.publish.call_count, 2)
        for child in WorkflowNodeRun.objects.all():
            self.assertEqual(execution_provider(child).model_name, 'batch-model')
            self.assertEqual(child.execution_context['agent_run_id'], run.pk)
            self.assertNotIn('agent_grant', child.execution_context)
        cache.delete(f"image-batch-approval:{self.user.pk}:{self.canvas.pk}:{pending['approval_id']}")
        self.assertEqual(client.post(url, body, format='json').status_code, 404)

    @override_settings(WORKFLOW_IMAGE_BATCH_BUDGET='{"unit":"USD","limit":"1","per_image":"0.60"}')
    def test_new_run_invalidates_unconfirmed_batch(self):
        from apps.agent.models import CanvasAgentRun

        CanvasAgentRun.objects.create(
            pk='agent-run', user=self.user, scope_key=self.scope, status='running',
        )
        pending = self.image_batch(self.issue(batch=self.prepare_batch()))
        CanvasAgentRun.objects.filter(pk='agent-run').update(status='completed')
        self.issue(run_id='replacement')
        client = APIClient()
        client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/approve-agent-image-batch/'
        self.assertIsNone(client.get(url).data['pending'])
        self.assertEqual(client.post(url, {'approval_id': pending['approval_id']}).status_code, 403)
        self.assertFalse(WorkflowNodeRun.objects.exists())

    def test_batch_replay_and_revocation(self):
        token = self.issue(batch=self.prepare_batch())
        with self.captureOnCommitCallbacks(execute=True):
            result = self.image_batch(token)
            self.assertEqual(self.image_batch(token), result)
            with self.assertRaises(MCPToolError):
                self.image_batch(token, request_id='different')
        self.assertEqual(len(result['node_ids']), 2)
        self.assertEqual(WorkflowNodeRun.objects.count(), 2)
        self.assertEqual(self.publish.call_count, 2)
        state_auth.revoke(self.user.pk, self.scope, 'agent-run')
        with self.assertRaises(MCPToolError):
            self.image_batch(token)
        for run in WorkflowNodeRun.objects.all():
            with self.assertRaises(PermissionDenied):
                execution_provider(run)

    def test_batch_rejects_canvas_changes_after_approval(self):
        token = self.issue(batch=self.prepare_batch())
        self.canvas.edit_revision = 1
        self.canvas.save(update_fields=['edit_revision'])
        with self.assertRaises(MCPToolError):
            self.image_batch(token)
        self.assertFalse(WorkflowNodeRun.objects.exists())
        self.publish.assert_not_called()

    def test_message_issues_batch_grant_only_from_top_level_approval(self):
        from apps.models.models import ModelProvider

        batch = self.prepare_batch()
        approval = {key: batch[key] for key in ('node_id', 'count')}
        url = f'/api/v1/agent/session/{self.scope}/message/'
        body = {'text': '生成图片', 'ui_context': {
            'canvas_id': str(self.canvas.pk), 'image_batch_authorization': approval,
        }}
        response = self.client.post(url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        token = state_auth.issue_token(self.user, self.canvas.pk, self.scope, response.data['stream_token'])
        with self.assertRaises(MCPToolError):
            self.image_batch(token)
        response = self.client.post(url, {**body, 'image_batch_authorization': approval}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        token = state_auth.issue_token(self.user, self.canvas.pk, self.scope, response.data['stream_token'])
        provider = ModelProvider.objects.get(model_name='batch-model')
        provider.name = 'Updated'
        provider.save()
        with self.assertRaises(MCPToolError):
            self.image_batch(token)
        self.assertEqual(self.canvas.nodes.count(), 2)
        self.assertFalse(self.canvas.state_changes.exists())
        self.assertFalse(WorkflowNodeRun.objects.exists())
        refreshed = state_auth.prepare_image_batch_authorization(self.user, self.canvas.pk, approval)
        result = self.image_batch(self.issue(batch=refreshed))
        self.assertEqual(len(result['node_ids']), 2)

    def test_agent_receipt_matches_http_and_replay_has_one_dispatch(self):
        result = self.execute()
        again = self.execute()
        self.assertTrue(again["replayed"])
        self.assertEqual(result["runs"][0]["id"], again["runs"][0]["id"])
        queried = call_tool(
            "workflow.read_execution_request",
            {"state_token": self.token, "request_id": "command"},
        )
        http = self.client.get(
            f"/api/v1/workflows/canvases/{self.canvas.pk}/execution-request/?request_id=command"
        )
        self.assertEqual(queried["runs"], http.data["runs"])
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
        self.assertEqual(self.publish.call_count, 1)
        self.assertNotIn(self.provider.api_key, str(result))
        self.assertNotIn(self.token, str(result))
        self.assertNotIn("agent_grant", str(result))

    def test_same_key_different_parameters_rejected(self):
        self.execute()
        with self.assertRaises(MCPToolError):
            self.execute(
                nodes=[
                    {
                        "node_id": str(self.node.pk),
                        "input_payload": {"instruction": "different"},
                    }
                ]
            )
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)

    def test_no_second_execution_even_after_original_completed(self):
        self.execute()
        WorkflowNodeRun.objects.update(status="completed")
        with self.assertRaises(MCPToolError):
            self.execute(request_id="different")
        self.assertEqual(WorkflowExecutionRequest.objects.count(), 1)

    def test_revocation_blocks_tools_and_worker_model_access(self):
        from apps.workflows.models import WorkflowCanvasEvent

        self.execute()
        state_auth.revoke(self.user.pk, self.scope, "agent-run")
        with self.assertRaises(MCPToolError):
            self.execute()
        with self.assertRaises(MCPToolError):
            call_tool(
                "workflow.read_execution_request",
                {"state_token": self.token, "request_id": "command"},
            )
        with self.assertRaises(PermissionDenied):
            execution_provider(WorkflowNodeRun.objects.get())
        from apps.workflows.node_executors.lifecycle import mark_run_running

        run = WorkflowNodeRun.objects.get()
        self.assertIsNone(mark_run_running(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, 'cancelled')
        self.assertIsNone(run.started_at)
        self.assertIsNone(mark_run_running(run.pk))
        self.assertEqual(WorkflowCanvasEvent.objects.filter(
            canvas=self.canvas, kind='execution_result', change_id=run.pk,
        ).count(), 2)

    def test_owner_can_reconcile_started_task_after_agent_stop(self):
        from apps.models.audit import ModelCall
        from apps.workflows.tasks import execute_workflow_node_task

        self.execute(nodes=[{
            'node_id': str(self.node.pk),
            'input_payload': {'model': str(self.provider.pk)},
        }])
        run = WorkflowNodeRun.objects.get()
        client = APIClient()
        client.force_authenticate(self.user)
        url = f'/api/v1/workflows/canvases/{self.canvas.pk}/execution-request/'

        def finish_provider_call(node_run):
            audit = ModelCall(self.provider, {}).row
            context = audit.request_data['context']
            self.assertEqual(context['agent_run_id'], 'agent-run')
            self.assertEqual(context['request_id'], 'command')
            self.assertEqual(context['canvas_id'], str(self.canvas.pk))
            self.assertEqual(context['node_run_id'], str(node_run.pk))
            self.assertNotIn('agent_grant', context)
            state_auth.revoke(self.user.pk, self.scope, 'agent-run')
            receipt = client.get(url, {'request_id': 'command'})
            self.assertEqual(receipt.status_code, 200)
            self.assertEqual(receipt.data['runs'][0]['status'], 'running')
            return {'output_payload': {'text': 'result'}, 'normalized_output': {'text': 'result'}}

        with patch('apps.workflows.tasks._dispatch_node_execution', side_effect=finish_provider_call) as call:
            execute_workflow_node_task.run(str(run.pk))
        call.assert_called_once()
        receipt = client.get(url, {'request_id': 'command'})
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt.data['runs'][0]['id'], str(run.pk))
        self.assertEqual(receipt.data['runs'][0]['status'], 'completed')

    def test_new_run_does_not_inherit_previous_grant(self):
        self.token = self.issue(None, run_id="next-run")
        with self.assertRaises(MCPToolError):
            self.execute()

    def test_execution_requires_exact_current_revision(self):
        for revision in (None, "0", True, 2):
            with self.subTest(revision=revision), self.assertRaises(MCPToolError):
                self.execute(base_revision=revision)
        self.assertFalse(WorkflowNodeRun.objects.exists())

    def test_new_nodes_not_inherited_and_changed_types_rejected(self):
        new = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="new", node_type="rewrite"
        )
        with self.assertRaises(MCPToolError):
            self.execute(nodes=[{"node_id": str(new.pk)}])
        self.node.node_type = "image"
        self.node.save()
        with self.assertRaises(MCPToolError):
            self.execute()
        self.assertFalse(WorkflowNodeRun.objects.exists())

    def test_injected_upstream_facts_and_unknown_fields_rejected(self):
        for updates in (
            {
                "nodes": [
                    {
                        "node_id": str(self.node.pk),
                        "upstream_snapshot": {"text": "fake"},
                    }
                ]
            },
            {"force": True},
            {"schema_version": True},
            {"request_id": ""},
        ):
            with self.subTest(updates=updates), self.assertRaises(MCPToolError):
                self.execute(**updates)
        self.assertFalse(WorkflowNodeRun.objects.exists())

    def test_authorization_rejects_foreign_disabled_and_organization_nodes(self):
        cases = [[], ["bad"], [str(self.node.pk), str(self.node.pk)]]
        for ids in cases:
            with self.assertRaises(ValidationError):
                state_auth.prepare_execution_authorization(
                    self.user, self.canvas.pk, {"node_ids": ids}
                )
        for field, value in [("node_type", "group"), ("is_enabled", False)]:
            original = getattr(self.node, field)
            setattr(self.node, field, value)
            self.node.save()
            with self.assertRaises(ValidationError):
                state_auth.prepare_execution_authorization(
                    self.user, self.canvas.pk, {"node_ids": [str(self.node.pk)]}
                )
            setattr(self.node, field, original)
            self.node.save()

    def test_receipt_transaction_failure_does_not_consume_grant(self):
        with patch.object(
            WorkflowExecutionRequest, "save", side_effect=DatabaseError("receipt")
        ):
            with self.assertRaises(DatabaseError):
                self.execute()
        self.assertFalse(WorkflowNodeRun.objects.exists())
        self.publish.assert_not_called()
        self.assertFalse(self.execute()["replayed"])

    def test_request_from_previous_run_is_not_replayed_under_new_grant(self):
        self.execute()
        self.token = self.issue(self.grant, run_id="next-run")
        with self.assertRaises(MCPToolError):
            self.execute()
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)

    def test_revocation_before_commit_prevents_dispatch(self):
        with self.captureOnCommitCallbacks(execute=True):
            result = call_tool("workflow.execute_nodes", self.payload())
            state_auth.revoke(self.user.pk, self.scope, "agent-run")
        self.publish.assert_not_called()
        run = WorkflowNodeRun.objects.get(pk=result["runs"][0]["id"])
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(run.dispatch.status, "cancelled")

    def test_top_level_approval_is_validated_and_not_taken_from_ui_context(self):
        from apps.agent.services.session_manager import AgentSessionManager

        with (
            patch.object(AgentSessionManager, "init_session", return_value=({}, False)),
            patch.object(AgentSessionManager, "append_message"),
            patch.object(AgentSessionManager, "save_stream_payload") as saved,
        ):
            body = {
                "text": "execute",
                "ui_context": {
                    "canvas_id": str(self.canvas.pk),
                    "node_execution_authorization": {"node_ids": [str(self.node.pk)]},
                },
            }
            url = f"/api/v1/agent/session/{self.scope}/message/"
            response = self.client.post(url, body, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertIsNone(saved.call_args.args[1]["node_execution_authorization"])
            body["node_execution_authorization"] = {"node_ids": [str(self.node.pk)]}
            response = self.client.post(url, body, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(
                saved.call_args.args[1]["node_execution_authorization"], self.grant
            )

    def test_deleting_task_rows_does_not_restore_execution_quota(self):
        self.execute()
        WorkflowNodeRun.objects.all().delete()
        with self.assertRaises(MCPToolError):
            self.execute(request_id="new-key-after-deletion")
        self.assertEqual(WorkflowExecutionRequest.objects.count(), 1)

    def test_image_video_and_dynamic_structure_use_scoped_shared_service(self):
        from apps.workflows.models import WorkflowNodeSchema

        WorkflowNodeSchema.objects.create(
            key="tool-schema", name="Tool schema", created_by=self.user
        )
        examples = {
            "image": {"prompt": "a scene"},
            "video": {
                "prompt": "move",
                "image_urls": ["https://example.invalid/frame.png"],
            },
            "dynamicSchema": {"raw_text": "a story", "node_schema_key": "tool-schema"},
        }
        for kind, config in examples.items():
            with self.subTest(kind=kind):
                node = WorkflowNode.objects.create(
                    canvas=self.canvas,
                    node_key="tool-" + kind,
                    node_type=kind,
                    config_data=config,
                )
                grant = state_auth.prepare_execution_authorization(
                    self.user, self.canvas.pk, {"node_ids": [str(node.pk)]}
                )
                self.token = self.issue(grant, run_id="tool-" + kind)
                result = self.execute(
                    request_id="tool-" + kind, nodes=[{"node_id": str(node.pk)}]
                )
                run = WorkflowNodeRun.objects.get(pk=result["runs"][0]["id"])
                self.assertEqual(run.trigger_source, "agent")
                self.assertEqual(
                    run.execution_context["agent_grant"]["node_types"][str(node.pk)],
                    run.node_type,
                )
                self.assertEqual(run.status, "queued")

    def test_http_mcp_serializes_execution_uuid_receipt_and_query(self):
        import json
        from django.test import override_settings

        with override_settings(MCP_ACCESS_TOKEN="execution-http-test"):
            for name, args in [
                ("workflow.execute_nodes", self.payload()),
                (
                    "workflow.read_execution_request",
                    {"state_token": self.token, "request_id": "command"},
                ),
            ]:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        "/mcp/",
                        {
                            "jsonrpc": "2.0",
                            "id": "http-test",
                            "method": "tools/call",
                            "params": {"name": name, "arguments": args},
                        },
                        format="json",
                        HTTP_AUTHORIZATION="Bearer execution-http-test",
                    )
                self.assertEqual(response.status_code, 200)
                payload = response.json()["result"]
                self.assertFalse(payload["isError"])
                text = json.loads(payload["content"][0]["text"])
                self.assertEqual(text, payload["structuredContent"])
                self.assertIsInstance(text["runs"][0]["node"], str)
                self.assertEqual(text["runs"][0]["node"], str(self.node.pk))
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
