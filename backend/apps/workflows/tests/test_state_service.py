"""Failure recovery and historical consistency of versioned state commits."""

from copy import deepcopy
from unittest.mock import patch

from django.db import DatabaseError
from django.http import Http404
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.workflows.models import (
    WorkflowCanvas,
    WorkflowNode,
    WorkflowStateChange,
    WorkflowEdge,
)
from apps.workflows.state_service import (
    edit_transaction,
    commit_scene,
    StateConflict,
    fingerprint,
)
from . import test_director_state as fixtures

SCENE = fixtures.SCENE


class StateServiceTests(APITestCase):
    # Reuse only the fixture; do not rerun the parent test suite under a new class.
    setUp = fixtures.DirectorStateTests.setUp
    payload = fixtures.DirectorStateTests.payload

    def test_history_write_failure_rolls_back_scene_and_revision(self):
        with patch.object(
            WorkflowStateChange.objects,
            "create",
            side_effect=DatabaseError("history unavailable"),
        ):
            with self.assertRaises(DatabaseError):
                commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        self.node.refresh_from_db()
        self.canvas.refresh_from_db()
        self.assertEqual(self.node.config_data["directorScene"], SCENE)
        self.assertEqual(self.canvas.edit_revision, 0)
        self.assertFalse(WorkflowStateChange.objects.exists())
        # The context-local transaction marker must also be reset on failure.
        self.assertEqual(
            commit_scene(self.user, self.canvas.id, self.node.id, self.payload())[
                "revision"
            ],
            1,
        )

    def test_failure_inside_transaction_rolls_back_structure(self):
        with self.assertRaisesMessage(RuntimeError, "cancel edit"):
            with edit_transaction(
                self.canvas.id, actor=self.user, base_revision=0, request_id="failed"
            ):
                self.node.delete()
                raise RuntimeError("cancel edit")
        self.assertTrue(WorkflowNode.objects.filter(canvas=self.canvas).exists())
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_nested_same_canvas_transaction_is_rejected_and_recovers(self):
        with self.assertRaisesMessage(RuntimeError, "Nested state commits"):
            with edit_transaction(self.canvas.id, source="system"):
                with edit_transaction(self.canvas.id, source="system"):
                    pass
        self.assertEqual(
            commit_scene(self.user, self.canvas.id, self.node.id, self.payload())[
                "revision"
            ],
            1,
        )

    def test_version_types_and_request_id_limits(self):
        for revision in (True, "0", -1, 0.0, None, 1):
            with self.subTest(revision=revision), self.assertRaises(StateConflict):
                commit_scene(
                    self.user, self.canvas.id, self.node.id, self.payload(revision)
                )
        for request_id in (" ", "x" * 101, 42, ["id"]):
            with (
                self.subTest(request_id=request_id),
                self.assertRaises(ValidationError),
            ):
                commit_scene(
                    self.user,
                    self.canvas.id,
                    self.node.id,
                    self.payload(request_id=request_id),
                )
        self.assertEqual(
            commit_scene(
                self.user,
                self.canvas.id,
                self.node.id,
                self.payload(request_id="x" * 100),
            )["revision"],
            1,
        )

    def test_successful_old_request_can_be_retrieved_after_new_edit(self):
        first = commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        second_payload = self.payload(1, "second")
        second_payload["scene"]["exposure"] = 1.8
        second = commit_scene(self.user, self.canvas.id, self.node.id, second_payload)
        self.assertEqual(
            commit_scene(self.user, self.canvas.id, self.node.id, self.payload()), first
        )
        self.node.refresh_from_db()
        self.assertEqual(self.node.config_data["directorScene"]["exposure"], 1.8)
        self.assertEqual(second["revision"], 2)
        self.assertEqual(WorkflowStateChange.objects.count(), 2)

    def test_replay_rechecks_ownership(self):
        commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        with self.assertRaises(Http404):
            commit_scene(self.other, self.canvas.id, self.node.id, self.payload())

    def test_agent_can_edit_protected_scene_without_permission_switch(self):
        self.assertEqual(
            commit_scene(
                self.user, self.canvas.id, self.node.id, self.payload(), source="agent"
            )["revision"],
            1,
        )

    def test_unprotected_canvas_cannot_receive_director_commit(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        with self.assertRaises(ValidationError):
            commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        self.assertFalse(WorkflowStateChange.objects.exists())

    def test_non_director_target_does_not_change_version(self):
        self.node.node_type = "text"
        self.node.config_data = {"type": "text"}
        self.node.save()
        with self.assertRaises(ValidationError):
            commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)

    def test_identical_request_ids_on_different_canvases_are_independent(self):
        canvas = WorkflowCanvas.objects.create(
            project=self.project,
            created_by=self.user,
            name="Second",
            state_revision_enforced=True,
        )
        node = WorkflowNode.objects.create(
            canvas=canvas,
            node_type="director",
            node_key="d",
            config_data={"directorScene": deepcopy(SCENE)},
        )
        first = commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        second = commit_scene(self.user, canvas.id, node.id, self.payload())
        self.assertNotEqual(first["change_id"], second["change_id"])
        self.assertEqual(WorkflowStateChange.objects.count(), 2)

    def test_scene_edit_marks_downstream_stale_without_changing_result(self):
        downstream = WorkflowNode.objects.create(
            canvas=self.canvas,
            node_key="output",
            node_type="image",
            status="completed",
            latest_output={"image_url": "existing"},
        )
        WorkflowEdge.objects.create(
            canvas=self.canvas,
            edge_key="edge",
            source_node=self.node,
            target_node=downstream,
        )
        commit_scene(self.user, self.canvas.id, self.node.id, self.payload())
        downstream.refresh_from_db()
        self.assertEqual(downstream.status, "stale")
        self.assertEqual(downstream.latest_output, {"image_url": "existing"})

    def test_fingerprint_is_key_order_independent_and_rejects_non_json(self):
        self.assertEqual(fingerprint({"a": 1, "b": 2}), fingerprint({"b": 2, "a": 1}))
        self.assertNotEqual(fingerprint({"a": 1}), fingerprint({"a": 2}))
        for value in ({"x": object()}, {"x": float("nan")}):
            with self.subTest(value=repr(value)), self.assertRaises(ValidationError):
                fingerprint(value)

    def materialization_fixture(self):
        from apps.workflows.models import WorkflowNodeSchema, WorkflowNodeRun

        schema = WorkflowNodeSchema.objects.create(
            key="state-materialization",
            name="Materialize",
            created_by=self.user,
            schema_config={
                "output_schema": {"items_path": "items"},
                "materialization": {
                    "mode": "per_item_subgraph",
                    "graph": {
                        "nodes": [
                            {
                                "node_key": "child-{{ index }}",
                                "node_type": "text",
                                "title": "{{ item.title }}",
                            }
                        ],
                        "edges": [{"source": "$parent", "target": "child-{{ index }}"}],
                    },
                },
            },
        )
        self.node.node_type = "dynamic_schema"
        self.node.config_data["type"] = "dynamicSchema"
        self.node.config_data["node_schema_key"] = schema.key
        self.node.save()
        run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_key=self.node.node_key,
            node_type="dynamicSchema",
            status="completed",
        )
        return schema, run

    def test_materialization_creates_nodes_edges_and_system_history(self):
        from apps.workflows.node_schema_runtime import materialize_node_schema_subgraph

        _, run = self.materialization_fixture()
        run.normalized_output = {"items": [{"title": "Child"}]}
        run.save(update_fields=["normalized_output"])
        counts = materialize_node_schema_subgraph(run, {"items": [{"title": "Child"}]})
        self.assertEqual(
            counts,
            {
                "nodes_created": 1,
                "nodes_updated": 0,
                "edges_created": 1,
                "edges_updated": 0,
            },
        )
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 1)
        change = self.canvas.state_changes.get()
        self.assertEqual(change.source, "system")
        self.assertEqual(len(change.before["nodes"]), 1)
        self.assertEqual(len(change.after["nodes"]), 2)
        self.assertEqual(len(change.after["edges"]), 1)
        self.assertEqual(
            self.canvas.nodes.exclude(pk=self.node.pk).get().title, "Child"
        )

    def test_materialization_refreshes_stale_parent_before_planning(self):
        from apps.workflows.node_schema_runtime import materialize_node_schema_subgraph

        schema, run = self.materialization_fixture()
        schema.schema_config["materialization"]["graph"]["nodes"][0][
            "title"
        ] = "{{ parent.title }}"
        schema.save()
        WorkflowNode.objects.filter(pk=self.node.pk).update(title="New parent title")
        run.normalized_output = {"items": [{}]}
        run.save(update_fields=["normalized_output"])
        materialize_node_schema_subgraph(run, {"items": [{}]})
        self.assertEqual(
            self.canvas.nodes.exclude(pk=self.node.pk).get().title, "New parent title"
        )

    def test_materialization_updates_existing_child_without_duplication(self):
        from apps.workflows.node_schema_runtime import materialize_node_schema_subgraph

        _, run = self.materialization_fixture()
        run.normalized_output = {"items": [{"title": "First"}]}
        run.save(update_fields=["normalized_output"])
        materialize_node_schema_subgraph(run, {"items": [{"title": "First"}]})
        run.normalized_output = {"items": [{"title": "Second"}]}
        run.save(update_fields=["normalized_output"])
        counts = materialize_node_schema_subgraph(run, {"items": [{"title": "Second"}]})
        self.assertEqual(counts["nodes_updated"], 1)
        self.assertEqual(counts["edges_updated"], 0)
        self.assertEqual(self.canvas.nodes.count(), 2)
        self.assertEqual(
            self.canvas.nodes.exclude(pk=self.node.pk).get().title, "Second"
        )
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 2)

    def test_materialization_without_schema_does_not_advance_revision(self):
        from apps.workflows.models import WorkflowNodeRun
        from apps.workflows.node_schema_runtime import materialize_node_schema_subgraph

        run = WorkflowNodeRun.objects.create(
            canvas=self.canvas,
            node=self.node,
            node_key=self.node.node_key,
            node_type="text",
        )
        run.normalized_output = {"items": [{}]}
        run.save(update_fields=["normalized_output"])
        counts = materialize_node_schema_subgraph(run, {"items": [{}]})
        self.assertFalse(any(counts.values()))
        self.assertFalse(WorkflowStateChange.objects.exists())
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)

    def test_invalid_materialized_director_rolls_back_prior_children(self):
        from apps.workflows.node_schema_runtime import materialize_node_schema_subgraph

        schema, run = self.materialization_fixture()
        schema.schema_config["materialization"]["graph"]["nodes"].append(
            {
                "node_key": "invalid-director",
                "node_type": "director",
                "config_data": {"directorScene": {"version": 2}},
            }
        )
        schema.save()
        run.normalized_output = {"items": [{"title": "Child"}]}
        run.save(update_fields=["normalized_output"])
        with self.assertRaises(ValidationError):
            materialize_node_schema_subgraph(run, {"items": [{"title": "Child"}]})
        self.assertEqual(self.canvas.nodes.count(), 1)
        self.assertFalse(self.canvas.edges.exists())
        self.assertFalse(WorkflowStateChange.objects.exists())
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)
