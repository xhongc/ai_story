"""Actual candidates, provenance, protection and HTTP/MCP wire semantics."""

from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.http import Http404
from rest_framework.test import APIClient
from rest_framework.exceptions import ValidationError
from apps.projects.models import Project
from apps.workflows.models import (
    WorkflowCanvas,
    WorkflowNode,
    WorkflowNodeRun,
    WorkflowNodeSchema,
    WorkflowStateChange,
    WorkflowEdge,
)
from apps.workflows.expansion_service import preview_expansion
from apps.workflows.graph_state import commit_graph
from apps.workflows.node_capabilities import schema_snapshot
from apps.workflows.state_service import StateConflict
from apps.workflows.state_auth import activate, issue_token, revoke


class ExpansionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="expansion-owner")
        self.other = get_user_model().objects.create_user(username="expansion-other")
        project = Project.objects.create(user=self.user, name="Expand")
        self.canvas = WorkflowCanvas.objects.create(
            project=project,
            created_by=self.user,
            name="Canvas",
            state_revision_enforced=True,
        )
        self.schema = WorkflowNodeSchema.objects.create(
            key="expand",
            name="Expand",
            created_by=self.user,
            schema_config={
                "output_schema": {"items_path": "schema_output.items"},
                "materialization": {
                    "mode": "per_item_subgraph",
                    "item_key_path": "id",
                    "graph": {
                        "nodes": [
                            {
                                "template_node_id": "text",
                                "type": "text",
                                "position": {"x": 0, "y": 0},
                                "data_mapping": {
                                    "text": "{{ item.text }}",
                                    "label": "{{ item.title }}",
                                    "nested": {"value": "{{ item.id }}"},
                                },
                            },
                            {
                                "template_node_id": "image",
                                "type": "image",
                                "position": {"x": 480, "y": 0},
                                "data_mapping": {"prompt": "{{ item.text }}"},
                            },
                        ],
                        "edges": [
                            {"id": "parent", "source": "$parent", "target": "text"},
                            {"id": "child", "source": "text", "target": "image"},
                        ],
                    },
                },
            },
        )
        self.node = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="source",
            node_type="dynamic_schema",
            title="Structure",
            config_data={
                "type": "dynamicSchema",
                "schemaId": str(self.schema.pk),
                "node_schema_key": self.schema.key,
            },
        )
        self.keep = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="keep", node_type="text", title="Keep"
        )
        self.output = {
            "schema_output": {
                "items": [
                    {"id": "a", "title": "First", "text": "Rain"},
                    {"id": "b", "title": "Second", "text": "Sun"},
                ]
            }
        }
        self.run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_key="source",
            node_type="dynamic_schema",
            status="completed",
            sequence=1,
            normalized_output=self.output,
            execution_context={"node_schema": schema_snapshot(self.schema)},
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def preview(self, **updates):
        self.canvas.refresh_from_db()
        return preview_expansion(
            self.user,
            self.canvas.pk,
            self.node.pk,
            {
                "schema_version": 1,
                "base_revision": self.canvas.edit_revision,
                **updates,
            },
        )

    def commit(self, preview=None, key=None):
        p = preview or self.preview()
        return commit_graph(
            self.user,
            self.canvas.pk,
            {
                "schema_version": 1,
                "base_revision": p["base_revision"],
                "request_id": key or str(uuid4()),
                "document": p["document"],
                "expansion": p["expansion"],
            },
        )

    def update_output(self, items):
        self.output = {"schema_output": {"items": items}}
        self.run.normalized_output = self.output
        self.run.save(update_fields=["normalized_output"])

    def child(self, item="a", template="text"):
        return next(
            n
            for n in self.canvas.nodes.all()
            if n.config_data.get("schemaExpansionKey") == [item, template]
        )

    def test_preview_is_pure_repeatable_and_has_diff(self):
        first = self.preview()
        self.assertEqual(first, self.preview())
        self.assertEqual(len(first["changes"]["nodes"]["created"]), 4)
        self.assertEqual(len(first["changes"]["edges"]["created"]), 4)
        self.assertEqual(self.canvas.nodes.count(), 2)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_commit_records_provenance_and_replay_is_identical(self):
        p = self.preview()
        result = self.commit(p, key="same")
        self.assertEqual(self.commit(p, key="same"), result)
        self.assertEqual(self.canvas.nodes.count(), 6)
        self.assertEqual(self.canvas.edges.count(), 4)
        change = WorkflowStateChange.objects.get()
        self.assertEqual(change.source, "agent")
        self.assertEqual(
            change.result["expansion_state"]["schema_fingerprint"],
            p["expansion"]["schema_fingerprint"],
        )
        self.assertEqual(self.child().config_data["text"], "Rain")
        self.assertEqual(self.child().config_data["nested"], {"value": "a"})
        self.assertEqual(self.child().latest_output, {})
        self.assertNotEqual(self.child(template="image").status, "completed")

    def test_repeat_is_noop_without_duplicate_nodes_or_edges(self):
        self.commit()
        p = self.preview()
        for kind in ("nodes", "edges"):
            self.assertEqual(
                p["changes"][kind], {"created": [], "removed": [], "updated": []}
            )
        self.commit(p)
        self.assertEqual(self.canvas.nodes.count(), 6)
        self.assertEqual(self.canvas.edges.count(), 4)

    def test_reorder_retains_ids_and_manual_layout(self):
        self.commit()
        child = self.child()
        identity = child.pk
        child.position_y = 900
        child.save(update_fields=["position_y"])
        self.update_output(list(reversed(self.output["schema_output"]["items"])))
        self.commit()
        self.assertEqual(self.child().pk, identity)
        self.assertEqual(self.child().position_y, 900)

    def test_three_way_merge_preserves_manual_text_updates_untouched_prompt(self):
        self.commit()
        child = self.child()
        child.config_data["text"] = "manual"
        child.save(update_fields=["config_data"])
        self.update_output(
            [
                {"id": "a", "title": "Updated", "text": "New rain"},
                {"id": "b", "title": "Second", "text": "Sun"},
            ]
        )
        p = self.preview()
        self.assertTrue(p["protected_fields"])
        self.commit(p)
        self.assertEqual(self.child().config_data["text"], "manual")
        self.assertEqual(self.child().title, "Updated")
        self.assertEqual(self.child(template="image").config_data["prompt"], "New rain")

    def test_removed_items_delete_only_unmodified_unreferenced_children(self):
        self.commit()
        child = self.child("b")
        child.title = "Manual"
        child.save(update_fields=["title"])
        self.update_output([self.output["schema_output"]["items"][0]])
        self.commit()
        self.assertTrue(WorkflowNode.objects.filter(pk=child.pk).exists())
        self.assertFalse(
            any(
                n.config_data.get("schemaExpansionKey") == ["b", "image"]
                for n in self.canvas.nodes.all()
            )
        )

    def test_external_link_protects_removed_child(self):
        self.commit()
        child = self.child("b")
        edge = WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="manual",
            source_node=self.keep,
            target_node=child,
        )
        self.update_output([self.output["schema_output"]["items"][0]])
        self.commit()
        self.assertTrue(WorkflowNode.objects.filter(pk=child.pk).exists())
        self.assertTrue(WorkflowEdge.objects.filter(pk=edge.pk).exists())

    def test_manually_deleted_child_is_not_recreated(self):
        self.commit()
        child = self.child()
        identity = child.pk
        child.delete()
        self.commit()
        self.assertFalse(WorkflowNode.objects.filter(pk=identity).exists())
        self.assertEqual(self.canvas.nodes.count(), 5)

    def test_stale_or_tampered_candidates_rejected(self):
        p = self.preview()
        altered = deepcopy(p)
        altered["document"]["nodes"][0]["title"] = "tampered"
        with self.assertRaises(StateConflict):
            self.commit(altered)
        self.commit(p)
        with self.assertRaises(StateConflict):
            self.commit(p)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_output_changes_without_edit_revision_invalidate_preview(self):
        p = self.preview()
        self.update_output([{"id": "new", "title": "New", "text": "New"}])
        with self.assertRaises(StateConflict):
            self.commit(p)

    def test_new_completed_run_invalidates_preview(self):
        p = self.preview()
        WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_type="dynamic_schema",
            sequence=2,
            status="completed",
            normalized_output=self.output,
        )
        with self.assertRaises(StateConflict):
            self.commit(p)

    def test_managed_run_uses_original_template_snapshot(self):
        self.schema.schema_config["materialization"]["graph"]["nodes"][0][
            "data_mapping"
        ]["text"] = "changed"
        self.schema.save()
        self.commit()
        self.assertEqual(self.child().config_data["text"], "Rain")

    def test_revoked_schema_cannot_be_replaced(self):
        self.schema.is_active = False
        self.schema.save()
        with self.assertRaises(ValidationError):
            self.preview()

    def test_legacy_without_run_uses_actual_server_output(self):
        self.run.delete()
        self.node.latest_output = self.output
        self.node.save(update_fields=["latest_output"])
        p = self.preview()
        self.assertIsNone(p["expansion"]["run_id"])
        self.commit(p)
        self.assertEqual(self.canvas.nodes.count(), 6)

    def test_collection_mode_keeps_json_types(self):
        context = deepcopy(self.run.execution_context)
        m = context["node_schema"]["schema_config"]["materialization"]
        m["mode"] = "collection_subgraph"
        m["graph"]["nodes"][0]["data_mapping"] = {"items": "{{ items }}"}
        self.run.execution_context = context
        self.run.save(update_fields=["execution_context"])
        p = self.preview()
        self.assertEqual(len(p["changes"]["nodes"]["created"]), 2)
        self.commit(p)
        self.assertEqual(
            self.child("$collection").config_data["items"],
            self.output["schema_output"]["items"],
        )

    def test_invalid_templates_are_rejected_before_writes(self):
        changes = [
            lambda m: m["graph"]["edges"][0].update(target="missing"),
            lambda m: m["graph"]["nodes"][0].update(status="completed"),
            lambda m: m["graph"]["nodes"][0]["data_mapping"].update(
                text="{{ item.__class__ }}"
            ),
            lambda m: m["graph"]["nodes"][0]["data_mapping"].update(
                text="{{ item.text | safe }}"
            ),
            lambda m: m["graph"]["nodes"][0].update(style={"width": -1}),
            lambda m: m.update(mode="execute"),
        ]
        original = deepcopy(self.run.execution_context)
        for change in changes:
            c = deepcopy(original)
            change(c["node_schema"]["schema_config"]["materialization"])
            self.run.execution_context = c
            self.run.save(update_fields=["execution_context"])
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.preview()
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_cycle_is_rejected(self):
        c = deepcopy(self.run.execution_context)
        c["node_schema"]["schema_config"]["materialization"]["graph"]["edges"].append(
            {"source": "image", "target": "text"}
        )
        self.run.execution_context = c
        self.run.save(update_fields=["execution_context"])
        with self.assertRaises(ValidationError):
            self.preview()

    def test_duplicate_or_missing_item_keys_are_rejected(self):
        for items in ([{"id": "same"}, {"id": "same"}], [{"title": "No ID"}]):
            self.update_output(items)
            with self.assertRaises(ValidationError):
                self.preview()

    def test_active_task_blocks_expansion(self):
        WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.keep, node_type="text", status="queued"
        )
        with self.assertRaises(ValidationError):
            self.preview()

    def test_history_failure_rolls_back_graph(self):
        p = self.preview()
        with patch.object(
            WorkflowStateChange.objects, "create", side_effect=DatabaseError("history")
        ):
            with self.assertRaises(DatabaseError):
                self.commit(p)
        self.assertEqual(self.canvas.nodes.count(), 2)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_foreign_owner_and_foreign_run_cannot_be_read(self):
        with self.assertRaises(Http404):
            preview_expansion(
                self.other,
                self.canvas.pk,
                self.node.pk,
                {"schema_version": 1, "base_revision": 0},
            )
        other = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.keep, status="completed", node_type="text"
        )
        with self.assertRaises(Http404):
            self.preview(run_id=str(other.pk))

    def test_http_mcp_and_ui_share_preview_and_receipts(self):
        scope = "linknow:expansion"
        activate(self.user.pk, scope, "run")
        with patch(
            "apps.agent.services.session_manager.AgentSessionManager.get_stream_payload",
            return_value={
                "user_id": self.user.pk,
                "scope_key": scope,
                "ui_context": {"canvas_id": str(self.canvas.pk)},
            },
        ):
            token = issue_token(self.user, self.canvas.pk, scope, "run")

        def call(name, args):
            r = self.client.post(
                "/mcp/",
                {
                    "jsonrpc": "2.0",
                    "id": "expand",
                    "method": "tools/call",
                    "params": {
                        "name": "workflow." + name,
                        "arguments": {"state_token": token, **args},
                    },
                },
                format="json",
                HTTP_AUTHORIZATION="Bearer expansion-test",
            )
            self.assertEqual(r.status_code, 200)
            return r.json()

        with override_settings(MCP_ACCESS_TOKEN="expansion-test"):
            args = {
                "node_id": str(self.node.pk),
                "schema_version": 1,
                "base_revision": 0,
            }
            p = call("preview_node_expansion", args)["result"]["structuredContent"]
            r = self.client.post(
                f"/api/v1/workflows/canvases/{self.canvas.pk}/nodes/{self.node.pk}/expansion/preview/",
                {"schema_version": 1, "base_revision": 0},
                format="json",
            )
            self.assertEqual(r.status_code, 200, r.data)
            self.assertEqual(r.json(), p)
            body = {
                "schema_version": 1,
                "base_revision": 0,
                "request_id": "parity",
                "document": p["document"],
                "expansion": p["expansion"],
            }
            result = call("commit_canvas_graph", body)["result"]["structuredContent"]
            r = self.client.patch(
                f"/api/v1/workflows/canvases/{self.canvas.pk}/graph/",
                {k: v for k, v in body.items() if k != "document"} | p["document"],
                format="json",
            )
            self.assertEqual(r.status_code, 200, r.data)
            # MCP adds presentation guidance; the shared business receipt must match.
            self.assertEqual(r.json(), {k: v for k, v in result.items() if k != "guidance"})
            self.assertTrue(result["guidance"]["next_steps"])
            revoke(self.user.pk, scope, "run")
            self.assertTrue(call("preview_node_expansion", args)["result"]["isError"])
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_legacy_browser_nodes_and_edges_are_adopted_without_duplication(self):
        preview = self.preview()
        for row in preview["document"]["nodes"][2:]:
            data = deepcopy(row["config_data"])
            data.pop("schemaExpansionKey")
            data["text"] = "legacy manual"
            WorkflowNode.objects.create(
                canvas=self.canvas,
                **{k: v for k, v in row.items() if k != "config_data"},
                config_data=data,
            )
        for row in preview["document"]["edges"]:
            row = deepcopy(row)
            row["metadata"].pop("schemaExpansionKey")
            row["source_node_id"] = row.pop("source_node")
            row["target_node_id"] = row.pop("target_node")
            WorkflowEdge.objects.create(canvas=self.canvas, **row)
        p = self.preview()
        self.assertTrue(p["requires_baseline"])
        self.assertFalse(p["changes"]["nodes"]["created"])
        self.assertFalse(p["changes"]["edges"]["created"])
        from apps.workflows.node_schema_runtime import materialize_node_schema_subgraph

        counts = materialize_node_schema_subgraph(self.run, self.run.normalized_output)
        self.assertFalse(any(counts.values()))
        self.assertEqual(WorkflowStateChange.objects.count(), 1)
        self.assertEqual(self.canvas.nodes.count(), 6)
        self.assertEqual(self.canvas.edges.count(), 4)
        self.assertTrue(
            any(
                n.config_data.get("text") == "legacy manual"
                for n in self.canvas.nodes.all()
            )
        )

    def test_unknown_legacy_children_are_preserved_and_require_reconciliation(self):
        child = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="unknown",
            node_type="text",
            config_data={"schemaParentNodeId": str(self.node.pk)},
        )
        with self.assertRaises(StateConflict):
            self.preview()
        self.assertTrue(WorkflowNode.objects.filter(pk=child.pk).exists())

    def test_empty_new_result_safely_retires_untouched_children(self):
        self.commit()
        self.update_output([])
        p = self.preview()
        self.assertEqual(len(p["changes"]["nodes"]["removed"]), 4)
        self.commit(p)
        self.assertEqual(self.canvas.nodes.count(), 2)

    def test_empty_result_preserves_manual_children(self):
        self.commit()
        child = self.child()
        child.title = "Manual"
        child.save(update_fields=["title"])
        self.update_output([])
        self.commit()
        self.assertTrue(WorkflowNode.objects.filter(pk=child.pk).exists())

    def test_malformed_identifiers_are_validation_errors(self):
        for value in ("not-a-uuid", {}, True):
            with self.assertRaises(ValidationError):
                self.preview(run_id=value)

    def test_missing_mapping_is_visible_and_not_invented(self):
        self.update_output([{"id": "a", "title": "Missing"}])
        p = self.preview()
        self.assertIn("missing_path:item.text", p["warnings"])
        child = next(
            row
            for row in p["document"]["nodes"]
            if row["config_data"].get("schemaExpansionKey") == ["a", "text"]
        )
        self.assertEqual(child["config_data"]["text"], "")

    def test_index_identity_fallback_is_explicit(self):
        context = deepcopy(self.run.execution_context)
        context["node_schema"]["schema_config"]["materialization"].pop("item_key_path")
        self.run.execution_context = context
        self.run.save(update_fields=["execution_context"])
        self.update_output([{"title": "No ID", "text": "Text"}])
        p = self.preview()
        self.assertEqual(p["identity_strategy"], "index")
        self.assertTrue(any(w.startswith("index_identity:") for w in p["warnings"]))

    def test_non_dynamic_node_is_not_expanded(self):
        with self.assertRaises(ValidationError):
            preview_expansion(
                self.user,
                self.canvas.pk,
                self.keep.pk,
                {"schema_version": 1, "base_revision": 0},
            )

    def test_retiring_item_never_deletes_real_generated_results(self):
        self.commit()
        child = self.child("b", "image")
        child.latest_output = {"image_url": "https://example.invalid/actual.png"}
        child.save(update_fields=["latest_output"])
        self.update_output([self.output["schema_output"]["items"][0]])
        self.commit()
        child.refresh_from_db()
        self.assertEqual(
            child.latest_output["image_url"], "https://example.invalid/actual.png"
        )

    def test_execution_history_protects_child_even_with_empty_output(self):
        self.commit()
        child = self.child("b")
        WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=child, node_type="rewrite", status="failed"
        )
        self.update_output([self.output["schema_output"]["items"][0]])
        self.commit()
        self.assertTrue(WorkflowNode.objects.filter(pk=child.pk).exists())

    def test_oversized_sources_are_rejected_without_writes(self):
        self.update_output(
            [{"id": "a", "text": "x" * (2 * 1024 * 1024), "title": "Large"}]
        )
        with self.assertRaises(ValidationError):
            self.preview()
        self.assertEqual(self.canvas.nodes.count(), 2)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_new_children_do_not_inherit_parent_execution_authorization(self):
        from rest_framework.exceptions import PermissionDenied
        from apps.workflows.state_auth import prepare_execution_authorization
        from apps.workflows.execution_service import submit_execution

        activate(self.user.pk, "expansion-execution", "expand-run")
        grant = prepare_execution_authorization(
            self.user, self.canvas.pk, {"node_ids": [str(self.node.pk)]}
        )
        grant.update(scope_key="expansion-execution", run_id="expand-run")
        self.commit()
        self.canvas.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            submit_execution(
                self.user,
                self.canvas.pk,
                [{"node_id": str(self.child().pk)}],
                request_id="child-not-approved",
                kind="selection",
                base_revision=self.canvas.edit_revision,
                agent_grant=grant,
            )
        self.assertEqual(WorkflowNodeRun.objects.count(), 1)
