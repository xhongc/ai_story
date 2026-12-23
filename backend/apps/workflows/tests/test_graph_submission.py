"""UI legacy writers and Agent candidates obey the same graph invariants."""

from copy import deepcopy
from uuid import uuid4
from unittest.mock import patch

from django.db import DatabaseError
from rest_framework.test import APITestCase

from apps.workflows.models import (
    WorkflowNode,
    WorkflowEdge,
    WorkflowNodeRun,
    WorkflowStateChange,
)
from apps.workflows.graph_state import read_graph
from apps.workflows.tests import test_state_views as fixtures


class GraphSubmissionTests(APITestCase):
    setUp = fixtures.StateViewsTests.setUp

    def candidate(self):
        state = read_graph(self.user, self.canvas.pk)
        return {
            "schema_version": 1,
            "base_revision": state["revision"],
            "request_id": str(uuid4()),
            "document": deepcopy(state["document"]),
        }

    def test_ui_state_rejects_system_facts_just_like_agent(self):
        payload = self.candidate()
        payload["document"]["nodes"][0]["latest_output"] = {"text": "invented"}
        response = self.client.put(
            f"/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/",
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_independent_edge_writes_cannot_bypass_cycle_validation(self):
        other = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="second", node_type="text"
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="forward",
            source_node=self.node,
            target_node=other,
        )
        response = self.client.post(
            "/api/v1/workflows/edges/",
            {
                "canvas": str(self.canvas.pk),
                "edge_key": "backward",
                "source_node": str(other.pk),
                "target_node": str(self.node.pk),
                "base_revision": 0,
                "request_id": "cycle",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.canvas.edges.count(), 1)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_active_task_blocks_independent_node_delete_atomically(self):
        run = WorkflowNodeRun.objects.create(
            canvas=self.canvas, node=self.node, node_type="director", status="queued"
        )
        response = self.client.delete(
            f"/api/v1/workflows/nodes/{self.node.pk}/",
            {"base_revision": 0, "request_id": "delete-active"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertTrue(self.canvas.nodes.filter(pk=self.node.pk).exists())
        run.refresh_from_db()
        self.assertEqual(run.node_id, self.node.pk)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_node_key_swap_is_atomic_and_preserves_ids(self):
        other = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="second", node_type="text"
        )
        payload = self.candidate()
        nodes = {n["id"]: n for n in payload["document"]["nodes"]}
        nodes[str(self.node.pk)]["node_key"], nodes[str(other.pk)]["node_key"] = (
            other.node_key,
            self.node.node_key,
        )
        response = self.client.put(
            f"/api/v1/workflows/canvases/{self.canvas.pk}/state/graph/",
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.node.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.node.node_key, "second")
        self.assertEqual(self.canvas.nodes.count(), 2)

    def test_legacy_graph_cannot_write_task_facts_even_before_version_enable(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        payload = fixtures.StateViewsTests.graph_payload(self)
        payload["nodes"][0].update(
            status="completed", latest_output={"text": "invented"}
        )
        response = self.client.patch(self.graph_url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.node.refresh_from_db()
        self.assertNotEqual(self.node.latest_output, {"text": "invented"})
        self.assertNotEqual(self.node.status, "completed")

    def test_shared_history_failure_rolls_back_legacy_graph(self):
        payload = fixtures.StateViewsTests.graph_payload(self)
        original = self.node.title
        payload["nodes"][0]["title"] = "rollback"
        with patch.object(
            WorkflowStateChange.objects, "create", side_effect=DatabaseError("history")
        ):
            with self.assertRaises(DatabaseError):
                self.client.patch(self.graph_url, payload, format="json")
        self.node.refresh_from_db()
        self.assertEqual(self.node.title, original)

    def test_deleted_node_request_can_be_replayed_after_lost_response(self):
        node = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="remove", node_type="text"
        )
        url = f"/api/v1/workflows/nodes/{node.pk}/"
        payload = {"base_revision": 0, "request_id": "delete"}
        first = self.client.delete(url, payload, format="json")
        second = self.client.delete(url, payload, format="json")
        self.assertEqual(first.status_code, 204)
        self.assertEqual(second.status_code, 204)
        self.assertEqual(WorkflowStateChange.objects.count(), 1)

    def test_independent_node_edit_invalidates_downstream_but_preserves_output(self):
        target = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="target",
            node_type="image",
            status="completed",
            latest_output={"image_url": "https://example.invalid/original.png"},
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="to-target",
            source_node=self.node,
            target_node=target,
        )
        response = self.client.patch(
            f"/api/v1/workflows/nodes/{self.node.pk}/",
            {"title": "new title", "base_revision": 0, "request_id": "edit-source"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        target.refresh_from_db()
        self.assertEqual(target.status, "stale")
        self.assertEqual(
            target.latest_output["image_url"], "https://example.invalid/original.png"
        )

    def test_removed_edge_invalidates_former_target_even_without_new_path(self):
        target = WorkflowNode.objects.create(
            canvas=self.canvas, node_key="target", node_type="image", status="completed"
        )
        edge = WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="unlink",
            source_node=self.node,
            target_node=target,
        )
        response = self.client.delete(
            f"/api/v1/workflows/edges/{edge.pk}/",
            {"base_revision": 0, "request_id": "unlink"},
            format="json",
        )
        self.assertEqual(response.status_code, 204)
        target.refresh_from_db()
        self.assertEqual(target.status, "stale")
