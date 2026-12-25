"""Real production transactions; mock only slow media checks and paid calls."""

from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError
from rest_framework.test import APITestCase

from apps.projects import production_service as service
from apps.projects.models import ProductionRecord
from apps.workflows.models import WorkflowComposition, CompositionRender
from apps.workflows.production_continuity import storyboard_version
from apps.workflows.state_service import StateConflict
from apps.workflows.tests import test_production_continuity as fixtures
from apps.agent.models import WorkspaceGeneration


class ProductionServiceTests(APITestCase):
    setUp = fixtures.ProductionContinuityTests.setUp

    def payload(self, **changes):
        return {
            "schema_version": 1,
            "base_revision": 0,
            "request_id": str(uuid4()),
            "document": {
                "description": "一分钟竖屏短片，完成后人工确认情绪表达",
                "required_storyboard_ids": [str(self.shot.pk)],
                "requirements": {
                    "duration_seconds": 60,
                    "width": 720,
                    "height": 1280,
                    "require_audio": True,
                },
                "require_approvals": True,
            },
            **changes,
        }

    def setup_delivery(self):
        self.brief_payload = self.payload()
        service.save_brief(self.user, self.canvas.pk, self.brief_payload)
        row = service.snapshot(self.project)["document"]["storyboards"][0]
        self.job = WorkspaceGeneration.objects.create(
            session=self.session,
            request_id="image",
            kind="image2video",
            run_id="run",
            status="succeeded",
            payload={
                "input_snapshot": {
                    "storyboard": {**row, "content_version": storyboard_version(row)}
                }
            },
            result={"version": "media-v1"},
        )
        self.document = {
            "name": "Cut",
            "portrait": True,
            "tracks": [{"id": "v", "type": "video", "name": "Video"}],
            "clips": [
                {
                    "id": "clip",
                    "assetId": "video",
                    "trackId": "v",
                    "storyboardId": str(self.shot.pk),
                    "kind": "video",
                    "start": 0,
                    "in": 0,
                    "out": 60,
                }
            ],
            "assets": [
                {
                    "id": "video",
                    "kind": "video",
                    "availability": "ready",
                    "source": {
                        "type": "workspace_file",
                        "version": "media-v1",
                        "generation_id": str(self.job.pk),
                        "storyboard_id": str(self.shot.pk),
                        "storyboard_version": storyboard_version(row),
                    },
                }
            ],
        }
        self.composition = WorkflowComposition.objects.create(
            canvas=self.canvas, revision=1, document=self.document
        )
        self.render = CompositionRender.objects.create(
            canvas=self.canvas,
            workspace=self.session,
            request_id=uuid4(),
            status="completed",
            intent={},
            snapshot={"composition_revision": 1, "document": self.document},
            result={"version": "render-v1"},
        )
        self.checked = {
            "render_status": "completed",
            "artifact_status": "verified",
            "media_specifications": {
                "status": "verified",
                "actual": {
                    "duration_seconds": 60,
                    "width": 720,
                    "height": 1280,
                    "has_audio": True,
                },
            },
            "playback": {"status": "verified"},
            "cost": {"status": "unavailable"},
        }
        self.checker = self.enterContext(
            patch(
                "apps.projects.production_service.check_render_artifact",
                return_value=self.checked,
            )
        )
        # Manifest remains a real business check; only verified media probing is stubbed.
        self.enterContext(
            patch("apps.workflows.media_facts.verified_asset_facts", return_value={})
        )
        for target in service.read_production(self.user, self.canvas.pk)["targets"]:
            if target["kind"] != "render":
                service.review(
                    self.user,
                    self.canvas.pk,
                    {
                        "request_id": str(uuid4()),
                        "action": "approve",
                        "base_review_id": None,
                        "target": {
                            key: target[key] for key in ("kind", "id", "version")
                        },
                    },
                )

    def assess(self, **changes):
        return service.assess(
            self.user,
            self.canvas.pk,
            {"request_id": str(uuid4()), "render_id": str(self.render.pk), **changes},
        )

    def accept(self, report, **changes):
        return service.accept_delivery(
            self.user,
            self.canvas.pk,
            {"request_id": str(uuid4()), "assessment_id": report["id"], **changes},
        )

    def test_brief_validate_has_no_write_commit_is_idempotent_and_conflicts(self):
        payload = self.payload()
        self.assertTrue(
            service.save_brief(self.user, self.canvas.pk, payload, validate=True)[
                "valid"
            ]
        )
        self.assertFalse(ProductionRecord.objects.exists())
        first = service.save_brief(self.user, self.canvas.pk, payload)
        self.assertEqual(service.save_brief(self.user, self.canvas.pk, payload), first)
        with self.assertRaises(StateConflict):
            service.save_brief(self.user, self.canvas.pk, self.payload())
        changed = deepcopy(payload)
        changed["document"]["description"] = "different"
        with self.assertRaises(StateConflict):
            service.save_brief(self.user, self.canvas.pk, changed)

    def test_invalid_brief_contract_and_foreign_shots_rejected(self):
        cases = [
            self.payload(schema_version=True),
            self.payload(base_revision=True),
            self.payload(document={}),
            self.payload(request_id=" "),
        ]
        for key, value in [
            ("duration_seconds", float("nan")),
            ("width", True),
            ("height", 0),
            ("require_audio", 1),
        ]:
            payload = self.payload()
            payload["document"]["requirements"][key] = value
            cases.append(payload)
        payload = self.payload()
        payload["document"]["required_storyboard_ids"] = [str(uuid4())]
        cases.append(payload)
        from rest_framework.exceptions import ValidationError

        for payload in cases:
            with (
                self.subTest(payload=payload),
                self.assertRaises((ValidationError, StateConflict)),
            ):
                service.save_brief(self.user, self.canvas.pk, payload)
        self.assertFalse(ProductionRecord.objects.exists())

    def test_review_precise_version_and_new_edit_does_not_inherit_approval(self):
        target = service.read_production(self.user, self.canvas.pk)["targets"][0]
        payload = {
            "request_id": str(uuid4()),
            "action": "approve",
            "base_review_id": None,
            "target": {k: target[k] for k in ("kind", "id", "version")},
        }
        first = service.review(self.user, self.canvas.pk, payload)
        self.assertEqual(service.review(self.user, self.canvas.pk, payload), first)
        self.assertTrue(
            service.read_production(self.user, self.canvas.pk)["targets"][0]["approved"]
        )
        self.shot.image_prompt = "red dress"
        self.shot.save()
        self.assertFalse(
            service.read_production(self.user, self.canvas.pk)["targets"][0]["approved"]
        )
        with self.assertRaises(StateConflict):
            service.review(
                self.user, self.canvas.pk, {**payload, "request_id": str(uuid4())}
            )
        self.assertEqual(ProductionRecord.objects.get().data["action"], "approve")

    def test_failed_write_rolls_back_and_original_request_can_retry(self):
        payload = self.payload()
        with patch.object(
            ProductionRecord.objects, "create", side_effect=DatabaseError("history")
        ):
            with self.assertRaises(DatabaseError):
                service.save_brief(self.user, self.canvas.pk, payload)
        self.assertFalse(ProductionRecord.objects.exists())
        self.assertEqual(
            service.save_brief(self.user, self.canvas.pk, payload)["data"]["revision"],
            1,
        )

    def test_unified_assessment_and_acceptance_receipts_replay(self):
        self.setup_delivery()
        request_id = str(uuid4())
        report = self.assess(request_id=request_id)
        self.assertEqual(report["data"]["status"], "ready_for_review", report)
        self.assertEqual(self.assess(request_id=request_id), report)
        self.assertEqual(self.checker.call_count, 1)
        request_id = str(uuid4())
        accepted = self.accept(report, request_id=request_id)
        self.assertEqual(accepted["data"]["status"], "accepted")
        self.assertEqual(self.accept(report, request_id=request_id), accepted)
        self.assertEqual(self.checker.call_count, 2)
        self.assertEqual(accepted["data"]["artifact_version"], "render-v1")
        self.assertEqual(report["data"]["cost_scope"], "not_assessed")

    def test_file_replaced_after_assessment_cannot_be_accepted(self):
        self.setup_delivery()
        report = self.assess()
        self.checked["artifact_status"] = "changed"
        with self.assertRaises(StateConflict):
            self.accept(report)
        self.assertFalse(ProductionRecord.objects.filter(kind="delivery").exists())

    def test_unavailable_probe_is_unknown_and_blocks_delivery(self):
        self.setup_delivery()
        self.checked["playback"]["status"] = "unavailable"
        report = self.assess()
        self.assertEqual(
            next(c for c in report["data"]["checks"] if c["code"] == "playback")[
                "status"
            ],
            "unknown",
        )
        with self.assertRaises(StateConflict):
            self.accept(report)

    def test_goal_mismatch_cannot_be_accepted(self):
        self.setup_delivery()
        self.checked["media_specifications"]["actual"]["duration_seconds"] = 48
        report = self.assess()
        self.assertEqual(report["data"]["status"], "blocked")
        with self.assertRaises(StateConflict):
            self.accept(report)

    def test_new_timeline_invalidates_old_report_but_keeps_history(self):
        self.setup_delivery()
        report = self.assess()
        self.composition.revision = 2
        self.composition.save()
        with self.assertRaises(StateConflict):
            self.accept(report)
        current = service.read_production(self.user, self.canvas.pk)["records"][0]
        self.assertFalse(current["current"])
        self.assertEqual(
            ProductionRecord.objects.get(pk=report["id"]).data["status"],
            "ready_for_review",
        )

    def test_goal_change_and_review_revoke_invalidate_report(self):
        self.setup_delivery()
        report = self.assess()
        payload = self.payload(base_revision=1)
        service.save_brief(self.user, self.canvas.pk, payload)
        with self.assertRaises(StateConflict):
            self.accept(report)
        target = service.read_production(self.user, self.canvas.pk)["targets"][0]
        service.review(
            self.user,
            self.canvas.pk,
            {
                "request_id": str(uuid4()),
                "action": "revoke",
                "base_review_id": target["review_id"],
                "target": {k: target[k] for k in ("kind", "id", "version")},
            },
        )
        self.assertEqual(self.assess()["data"]["status"], "blocked")

    def test_change_during_slow_check_rejects_assessment(self):
        self.setup_delivery()

        def changed(*args):
            self.composition.revision = 2
            self.composition.save()
            return self.checked

        self.checker.side_effect = changed
        with self.assertRaises(StateConflict):
            self.assess()
        self.assertFalse(ProductionRecord.objects.filter(kind="assessment").exists())

    def test_unknown_source_never_claims_complete(self):
        self.setup_delivery()
        self.render.snapshot["document"]["assets"][0]["source"].pop(
            "storyboard_version"
        )
        self.render.save()
        report = self.assess()
        self.assertEqual(report["data"]["status"], "blocked")
        self.assertTrue(any(c["status"] == "unknown" for c in report["data"]["checks"]))

    def test_http_auth_scope_validation_and_read_only_get(self):
        path = self.base + "production/"
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertFalse(ProductionRecord.objects.exists())
        self.assertEqual(
            self.client.put(path + "brief/", self.payload(), format="json").status_code,
            200,
        )
        for suffix, body in [
            ("reviews/", {}),
            ("assessments/", {"request_id": "x", "render_id": "bad"}),
            ("acceptances/", {"request_id": "y", "assessment_id": "bad"}),
        ]:
            self.assertIn(
                self.client.post(path + suffix, body, format="json").status_code,
                (400, 404),
            )
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(
            self.client.put(path + "brief/", self.payload(), format="json").status_code,
            404,
        )
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(path).status_code, (401, 403))

    def test_concurrent_review_change_rejects_stale_user_decision(self):
        target = service.read_production(self.user, self.canvas.pk)["targets"][0]
        payload = {
            "request_id": str(uuid4()),
            "action": "approve",
            "base_review_id": None,
            "target": {k: target[k] for k in ("kind", "id", "version")},
        }
        first = service.review(self.user, self.canvas.pk, payload)
        with self.assertRaises(StateConflict):
            service.review(
                self.user,
                self.canvas.pk,
                {**payload, "request_id": str(uuid4()), "action": "revoke"},
            )
        revoked = service.review(
            self.user,
            self.canvas.pk,
            {
                **payload,
                "request_id": str(uuid4()),
                "action": "revoke",
                "base_review_id": first["id"],
            },
        )
        self.assertEqual(revoked["data"]["action"], "revoke")

    def test_review_revoke_alone_invalidates_assessment(self):
        self.setup_delivery()
        report = self.assess()
        target = service.read_production(self.user, self.canvas.pk)["targets"][0]
        service.review(
            self.user,
            self.canvas.pk,
            {
                "request_id": str(uuid4()),
                "action": "revoke",
                "base_review_id": target["review_id"],
                "target": {k: target[k] for k in ("kind", "id", "version")},
            },
        )
        with self.assertRaises(StateConflict):
            self.accept(report)

    def test_reused_request_id_for_different_operation_or_render_conflicts(self):
        self.setup_delivery()
        request_id = str(uuid4())
        self.assess(request_id=request_id)
        with self.assertRaises(StateConflict):
            self.assess(request_id=request_id, render_id=str(uuid4()))
        with self.assertRaises(StateConflict):
            service.save_brief(
                self.user,
                self.canvas.pk,
                self.payload(base_revision=1, request_id=request_id),
            )

    def test_failed_acceptance_write_is_atomic_and_retryable(self):
        self.setup_delivery()
        report = self.assess()
        request_id = str(uuid4())
        with patch.object(
            ProductionRecord.objects,
            "create",
            side_effect=DatabaseError("receipt unavailable"),
        ):
            with self.assertRaises(DatabaseError):
                self.accept(report, request_id=request_id)
        self.assertFalse(ProductionRecord.objects.filter(kind="delivery").exists())
        self.assertEqual(
            self.accept(report, request_id=request_id)["data"]["status"], "accepted"
        )

    def test_foreign_render_and_foreign_canvas_report_are_rejected(self):
        from django.http import Http404
        from apps.workflows.models import WorkflowCanvas

        self.setup_delivery()
        report = self.assess()
        sibling = WorkflowCanvas.objects.create(
            project=self.project, created_by=self.user, name="Sibling"
        )
        with self.assertRaises(Http404):
            service.assess(
                self.user,
                sibling.pk,
                {"request_id": "foreign-render", "render_id": str(self.render.pk)},
            )
        with self.assertRaises(StateConflict):
            service.accept_delivery(
                self.user,
                sibling.pk,
                {"request_id": "foreign-report", "assessment_id": report["id"]},
            )
        with self.assertRaises(Http404):
            service.accept_delivery(
                self.other,
                self.canvas.pk,
                {"request_id": "foreign-owner", "assessment_id": report["id"]},
            )

    def test_mislabeled_clip_source_cannot_satisfy_delivery(self):
        self.setup_delivery()
        self.render.snapshot["document"]["clips"][0]["storyboardId"] = str(
            self.second.pk
        )
        self.render.save()
        report = self.assess()
        self.assertEqual(report["data"]["status"], "blocked")
        self.assertTrue(
            any(
                c["code"] == "clip_source.clip" and c["status"] == "failed"
                for c in report["data"]["checks"]
            )
        )

    def test_actual_file_replacement_blocks_acceptance_even_when_record_is_unchanged(
        self,
    ):
        from subprocess import CompletedProcess
        from django.test import override_settings
        from apps.agent.services import workspace

        self.setup_delivery()
        from apps.workflows.composition_render import (
            check_render_artifact as real_check,
        )

        self.checker.side_effect = real_check
        info = workspace.write_file(
            self.session, "render.webm", [b"local-render-fixture"], ""
        )
        self.render.result = {
            "version": info["version"],
            "size": info["size"],
            "path": info["path"],
        }
        self.render.intent = {"format": "webm"}
        self.render.save()

        def inspect(args, **kwargs):
            if "-show_entries" in args:
                return CompletedProcess(
                    args,
                    0,
                    stdout=b'{"format":{"duration":"60","format_name":"matroska,webm"},"streams":[{"codec_type":"video","width":720,"height":1280,"codec_name":"vp9"},{"codec_type":"audio"}]}',
                )
            return CompletedProcess(args, 0)

        with (
            override_settings(
                MEDIA_FFMPEG_EXECUTABLE="mock-decoder",
                MEDIA_FFPROBE_EXECUTABLE="mock-probe",
            ),
            patch(
                "apps.workflows.composition_render.subprocess.run", side_effect=inspect
            ),
        ):
            report = self.assess()
            self.assertEqual(report["data"]["status"], "ready_for_review", report)
            workspace.write_file(
                self.session, "render.webm", [b"changed-render-file"], info["version"]
            )
            with self.assertRaises(StateConflict):
                self.accept(report)

    def test_disabled_owner_cannot_read_or_write(self):
        from rest_framework.exceptions import PermissionDenied

        self.user.is_active = False
        self.user.save()
        with self.assertRaises(PermissionDenied):
            service.read_production(self.user, self.canvas.pk)
        with self.assertRaises(PermissionDenied):
            service.save_brief(self.user, self.canvas.pk, self.payload())

    def test_owner_disabled_during_media_check_prevents_assessment_commit(self):
        self.setup_delivery()

        def disable(*args):
            type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)
            return self.checked

        self.checker.side_effect = disable
        from rest_framework.exceptions import PermissionDenied

        with self.assertRaises(PermissionDenied):
            self.assess()
        self.assertFalse(ProductionRecord.objects.filter(kind="assessment").exists())

    def test_http_assessment_and_human_delivery_use_same_receipts(self):
        self.setup_delivery()
        path = self.base + "production/"
        body = {"request_id": "http-report", "render_id": str(self.render.pk)}
        report = self.client.post(path + "assessments/", body, format="json")
        self.assertEqual(report.status_code, 200, report.data)
        self.assertEqual(report.data["data"]["status"], "ready_for_review")
        decision = {"request_id": "http-accept", "assessment_id": report.data["id"]}
        accepted = self.client.post(path + "acceptances/", decision, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(
            self.client.post(path + "acceptances/", decision, format="json").data,
            accepted.data,
        )
        self.assertEqual(
            accepted.data, service.accept_delivery(self.user, self.canvas.pk, decision)
        )
        self.assertEqual(
            self.client.get(path).data["records"][0]["data"]["status"], "accepted"
        )
