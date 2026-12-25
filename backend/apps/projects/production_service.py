"""Version-bound production reviews and delivery; UI and Agent reads share facts."""

import math
from uuid import UUID

from django.db import transaction
from django.contrib.auth import get_user_model
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError, PermissionDenied

from apps.projects.models import ProductionRecord
from apps.projects.storyboard_state import owned_project, snapshot
from apps.workflows.models import WorkflowCanvas, WorkflowComposition, CompositionRender
from apps.workflows.production_continuity import storyboard_version, delivery_manifest
from apps.workflows.state_service import owned_canvas, StateConflict, fingerprint
from apps.workflows.composition_render import check_render_artifact, owned_render


def present(row):
    return {
        "id": str(row.pk),
        "kind": row.kind,
        "data": row.data,
        "created_at": row.created_at.isoformat(),
        "actor_id": str(row.actor_id),
    }


def scope(user, canvas_id):
    if not get_user_model().objects.filter(pk=user.pk, is_active=True).exists():
        raise PermissionDenied("账号不可用。")
    owned_canvas(user, canvas_id)
    canvas = get_object_or_404(
        WorkflowCanvas.objects.select_for_update(),
        pk=canvas_id,
        created_by=user,
        project__user=user,
    )
    canvas.project = owned_project(user, canvas.project_id)
    return canvas


def replay(canvas, user, kind, payload):
    request_id = payload.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 100
    ):
        raise ValidationError("需要长度为 1～100 的 request_id。")
    digest = fingerprint(
        {"kind": kind, "canvas_id": str(canvas.pk), "payload": payload}
    )
    previous = ProductionRecord.objects.filter(
        project=canvas.project, actor=user, request_id=request_id
    ).first()
    if previous and previous.fingerprint != digest:
        raise StateConflict("request_id 已用于不同请求。")
    return previous, digest


def create(canvas, user, kind, payload, data, digest):
    return ProductionRecord.objects.create(
        project=canvas.project,
        actor=user,
        kind=kind,
        request_id=payload["request_id"],
        fingerprint=digest,
        data=data,
    )


def brief(canvas):
    row = (
        ProductionRecord.objects.filter(project=canvas.project, kind="brief")
        .order_by("-created_at", "-id")
        .first()
    )
    return (
        {"revision": row.data["revision"], "document": row.data["document"]}
        if row
        else {
            "revision": 0,
            "document": {
                "description": "",
                "required_storyboard_ids": [],
                "requirements": {},
                "require_approvals": True,
            },
        }
    )


def validate_brief(canvas, payload):
    if (
        set(payload) != {"schema_version", "base_revision", "request_id", "document"}
        or payload["schema_version"] != 1
        or type(payload["schema_version"]) is not int
    ):
        raise ValidationError("目标状态字段或 schema_version 无效。")
    current = brief(canvas)
    if (
        type(payload["base_revision"]) is not int
        or payload["base_revision"] != current["revision"]
    ):
        raise StateConflict("创作目标已变化，请重新读取。")
    doc = payload["document"]
    if not isinstance(doc, dict) or set(doc) != {
        "description",
        "required_storyboard_ids",
        "requirements",
        "require_approvals",
    }:
        raise ValidationError("请提交完整目标：说明、必需分镜、规格及定稿要求。")
    if (
        not isinstance(doc["description"], str)
        or not doc["description"].strip()
        or len(doc["description"]) > 10000
        or type(doc["require_approvals"]) is not bool
    ):
        raise ValidationError("目标说明或定稿要求无效。")
    ids = doc["required_storyboard_ids"]
    owned_ids = {
        str(pk) for pk in canvas.project.storyboards.values_list("pk", flat=True)
    }
    if (
        not isinstance(ids, list)
        or any(not isinstance(pk, str) for pk in ids)
        or len(set(ids)) != len(ids)
        or set(ids) - owned_ids
    ):
        raise ValidationError("必需分镜必须属于当前项目且不能重复。")
    specs = doc["requirements"]
    if not isinstance(specs, dict) or set(specs) - {
        "duration_seconds",
        "width",
        "height",
        "require_audio",
    }:
        raise ValidationError("交付规格字段无效。")
    for key, value in specs.items():
        if key == "require_audio":
            valid = type(value) is bool
        elif key == "duration_seconds":
            valid = (
                type(value) in (int, float)
                and math.isfinite(value)
                and 0 < value <= 600
            )
        else:
            valid = type(value) is int and 1 <= value <= 8192
        if not valid:
            raise ValidationError({key: "交付规格值无效。"})
    return current


@transaction.atomic
def save_brief(user, canvas_id, payload, *, validate=False):
    canvas = scope(user, canvas_id)
    previous, digest = replay(canvas, user, "brief", payload)
    if previous and not validate:
        return present(previous)
    current = validate_brief(canvas, payload)
    if validate:
        return {"valid": True, "revision": current["revision"]}
    return present(
        create(
            canvas,
            user,
            "brief",
            payload,
            {"revision": current["revision"] + 1, "document": payload["document"]},
            digest,
        )
    )


def targets(canvas):
    from .production_catalog import build_shot_catalog

    rows = snapshot(canvas.project)["document"]["storyboards"]
    catalog = build_shot_catalog(canvas, rows)
    result = []
    for row in catalog["storyboards"]:
        result.append(
            {
                "kind": "storyboard",
                "id": row["storyboard_id"],
                "version": row["content_version"],
                "label": f"分镜 {row['sequence_number']}",
            }
        )
        for media in row["media"]:
            if (
                media["status"] in ("succeeded", "completed")
                and media["record_version"]
            ):
                result.append(
                    {
                        "kind": media["type"],
                        "id": media["id"],
                        "version": media["record_version"],
                        "label": f"分镜 {row['sequence_number']} · {media['kind']}",
                    }
                )
    composition = WorkflowComposition.objects.filter(canvas=canvas).first()
    if composition:
        result.append(
            {
                "kind": "composition",
                "id": str(canvas.pk),
                "version": str(composition.revision),
                "label": "当前剪辑",
            }
        )
    for job in CompositionRender.objects.filter(
        canvas=canvas,
        workspace__user=canvas.created_by,
        workspace__project=canvas.project,
        status="completed",
    ):
        if job.result.get("version"):
            result.append(
                {
                    "kind": "render",
                    "id": str(job.pk),
                    "version": job.result["version"],
                    "label": "成片 " + str(job.pk)[:8],
                }
            )
    return result


def approval_map(canvas):
    records = ProductionRecord.objects.filter(
        project=canvas.project, kind="review"
    ).order_by("created_at", "id")
    return {
        (
            row.data["target"]["kind"],
            row.data["target"]["id"],
            row.data["target"]["version"],
        ): row
        for row in records
    }


@transaction.atomic
def review(user, canvas_id, payload):
    canvas = scope(user, canvas_id)
    previous, digest = replay(canvas, user, "review", payload)
    if previous:
        return present(previous)
    if set(payload) != {"request_id", "target", "action", "base_review_id"} or payload[
        "action"
    ] not in ("approve", "revoke"):
        raise ValidationError("定稿操作字段无效。")
    target = payload["target"]
    if not isinstance(target, dict) or set(target) != {"kind", "id", "version"}:
        raise ValidationError("必须提供成果类型、ID 和精确版本。")
    if target not in [
        {k: row[k] for k in ("kind", "id", "version")} for row in targets(canvas)
    ]:
        raise StateConflict("成果版本已变化或不属于当前范围，请重新读取。")
    latest = approval_map(canvas).get((target["kind"], target["id"], target["version"]))
    if payload["base_review_id"] != (str(latest.pk) if latest else None):
        raise StateConflict("定稿决定已变化，请重新读取。")
    return present(create(canvas, user, "review", payload, payload, digest))


def baseline(canvas, render_id):
    job = get_object_or_404(
        CompositionRender,
        pk=render_id,
        canvas=canvas,
        workspace__user=canvas.created_by,
        workspace__project=canvas.project,
    )
    composition = WorkflowComposition.objects.filter(canvas=canvas).first()
    state = snapshot(canvas.project)
    return {
        "brief": brief(canvas),
        "storyboards_revision": state["revision"],
        "storyboards": state["document"]["storyboards"],
        "composition_revision": composition.revision if composition else 0,
        "render_id": str(job.pk),
        "artifact_version": job.result.get("version"),
        "render_revision": job.snapshot.get("composition_revision"),
        "render_status": job.status,
        "render_snapshot": fingerprint(job.snapshot),
        "reviews": sorted(str(row.pk) for row in approval_map(canvas).values()),
    }


def check_item(code, status, detail):
    return {"code": code, "status": status, "detail": detail}


def assessment_checks(canvas, base, checked, job):
    checks = []

    def add(code, passed, detail):
        checks.append(check_item(code, "passed" if passed else "failed", detail))

    goal = base["brief"]
    add("brief", goal["revision"] > 0, "需要保存并确认创作目标")
    add(
        "composition",
        base["composition_revision"] > 0
        and base["composition_revision"] == base["render_revision"],
        "成片必须来自当前已保存剪辑版本",
    )
    add(
        "artifact",
        checked["artifact_status"] == "verified",
        "成片文件必须存在且版本匹配",
    )
    for code, field in [
        ("specifications", "media_specifications"),
        ("playback", "playback"),
    ]:
        status = checked[field]["status"]
        checks.append(
            check_item(
                code,
                (
                    "passed"
                    if status == "verified"
                    else "unknown" if status in ("pending", "unavailable") else "failed"
                ),
                "成片规格检查" if code == "specifications" else "成片解码检查",
            )
        )
    actual = checked["media_specifications"].get("actual", {})
    for key, expected in goal["document"]["requirements"].items():
        value = actual.get("has_audio" if key == "require_audio" else key)
        passed = (
            (not expected or value is True)
            if key == "require_audio"
            else (
                abs(value - expected) <= 0.25
                if key == "duration_seconds" and isinstance(value, (int, float))
                else value == expected
            )
        )
        checks.append(
            check_item(
                "goal." + key,
                "unknown" if value is None else "passed" if passed else "failed",
                f"目标 {key}: {expected}",
            )
        )
    from .production_catalog import linked_clips

    document = job.snapshot.get("document", {})
    approvals = approval_map(canvas)
    for identity in goal["document"]["required_storyboard_ids"]:
        row = next((r for r in base["storyboards"] if r["id"] == identity), None)
        add(
            "coverage." + identity,
            row is not None
            and any(
                clip["kind"] in ("image", "video")
                for clip in linked_clips(document, identity)
            ),
            "必需分镜须出现在成片中",
        )
        if row and goal["document"]["require_approvals"]:
            record = approvals.get(("storyboard", identity, storyboard_version(row)))
            add(
                "approval." + identity,
                record is not None and record.data["action"] == "approve",
                "当前分镜版本需要定稿",
            )
    if goal["document"]["require_approvals"]:
        record = approvals.get(
            ("composition", str(canvas.pk), str(base["composition_revision"]))
        )
        add(
            "composition_approval",
            record is not None and record.data["action"] == "approve",
            "当前剪辑版本需要定稿",
        )
    if base["composition_revision"]:
        manifest = delivery_manifest(
            canvas.created_by, canvas.pk, base["composition_revision"]
        )
        add("manifest", not manifest["blockers"], "时间线不能有缺失素材或未确定片段")
        for warning in manifest["warnings"]:
            checks.append(
                check_item(
                    warning["code"] + "." + warning["asset_id"],
                    (
                        "unknown"
                        if warning["code"] == "source_input_version_unknown"
                        else "failed"
                    ),
                    "素材来源需重新核对",
                )
            )
    assets = {asset["id"]: asset for asset in document.get("assets", [])}
    for clip in document.get("clips", []):
        source_shot = (
            assets.get(clip.get("assetId"), {}).get("source", {}).get("storyboard_id")
        )
        if clip.get("storyboardId") and source_shot:
            add(
                "clip_source." + clip["id"],
                clip["storyboardId"] == source_shot,
                "片段分镜与素材生成分镜必须一致",
            )
    for asset in document.get("assets", []):
        source = asset.get("source", {})
        if goal["document"]["require_approvals"]:
            generation_id = source.get("generation_id")
            record = approvals.get(
                ("workspace_generation", generation_id, source.get("version"))
            )
            add(
                "asset_approval." + asset["id"],
                record is not None and record.data["action"] == "approve",
                "成片使用的素材版本需要定稿；无生成来源的素材暂不支持版本定稿",
            )
        if not source.get("storyboard_version"):
            checks.append(
                check_item(
                    "source." + asset["id"],
                    "unknown",
                    "素材生成输入版本未记录，无法证明与当前分镜一致",
                )
            )
    return checks


def parse_id(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError("ID 必须是 UUID。") from exc


def assess(user, canvas_id, payload):
    if set(payload) != {"request_id", "render_id"}:
        raise ValidationError("验收请求字段无效。")
    render_id = parse_id(payload["render_id"])
    with transaction.atomic():
        canvas = scope(user, canvas_id)
        previous, digest = replay(canvas, user, "assessment", payload)
        if previous:
            return present(previous)
        base = baseline(canvas, render_id)
    # Slow local media inspection is deliberately outside database locks.
    checked = check_render_artifact(user, canvas_id, render_id)
    with transaction.atomic():
        canvas = scope(user, canvas_id)
        previous, digest = replay(canvas, user, "assessment", payload)
        if previous:
            return present(previous)
        if baseline(canvas, render_id) != base:
            raise StateConflict("检查期间作品版本已变化，请重新验收。")
        job = owned_render(user, canvas_id, render_id)
        checks = assessment_checks(canvas, base, checked, job)
        return present(
            create(
                canvas,
                user,
                "assessment",
                payload,
                {
                    "canvas_id": str(canvas.pk),
                    "baseline": base,
                    "checks": checks,
                    "status": (
                        "ready_for_review"
                        if all(c["status"] == "passed" for c in checks)
                        else "blocked"
                    ),
                    "checker_version": 1,
                    "cost_scope": "not_assessed",
                    "content_review": "user_required",
                    "evidence": {
                        key: checked[key]
                        for key in (
                            "artifact_status",
                            "media_specifications",
                            "playback",
                        )
                    },
                },
                digest,
            )
        )


def accept_delivery(user, canvas_id, payload):
    if set(payload) != {"request_id", "assessment_id"}:
        raise ValidationError("交付确认字段无效。")
    with transaction.atomic():
        canvas = scope(user, canvas_id)
        previous, digest = replay(canvas, user, "delivery", payload)
        if previous:
            return present(previous)
        report = get_object_or_404(
            ProductionRecord,
            pk=parse_id(payload["assessment_id"]),
            project=canvas.project,
            kind="assessment",
        )
        if (
            report.data["canvas_id"] != str(canvas.pk)
            or report.data["status"] != "ready_for_review"
        ):
            raise StateConflict("验收尚未通过，不能确认交付。")
        base = report.data["baseline"]
        if baseline(canvas, base["render_id"]) != base:
            raise StateConflict("验收依据已变化，请重新检查。")
    checked = check_render_artifact(user, canvas_id, base["render_id"])
    with transaction.atomic():
        canvas = scope(user, canvas_id)
        previous, digest = replay(canvas, user, "delivery", payload)
        if previous:
            return present(previous)
        if baseline(canvas, base["render_id"]) != base:
            raise StateConflict("作品已变化，请重新检查。")
        checks = assessment_checks(
            canvas, base, checked, owned_render(user, canvas_id, base["render_id"])
        )
        if any(c["status"] != "passed" for c in checks):
            raise StateConflict("文件或检查结果已变化，请重新验收。")
        return present(
            create(
                canvas,
                user,
                "delivery",
                payload,
                {
                    "canvas_id": str(canvas.pk),
                    "assessment_id": str(report.pk),
                    "artifact_version": base["artifact_version"],
                    "render_id": base["render_id"],
                    "status": "accepted",
                    "content_review": "confirmed_by_user",
                },
                digest,
            )
        )


@transaction.atomic
def read_production(user, canvas_id):
    canvas = scope(user, canvas_id)
    approvals = approval_map(canvas)
    items = targets(canvas)
    for target in items:
        record = approvals.get((target["kind"], target["id"], target["version"]))
        target["approved"] = bool(record and record.data["action"] == "approve")
        target["review_id"] = str(record.pk) if record else None
    visible = ProductionRecord.objects.filter(
        project=canvas.project,
        kind__in=["assessment", "delivery"],
        data__canvas_id=str(canvas.pk),
    ).order_by("-created_at", "-id")[:20]
    results = []
    current_baselines = {}
    for row in visible:
        result = present(row)
        report = (
            row
            if row.kind == "assessment"
            else ProductionRecord.objects.get(pk=row.data["assessment_id"])
        )
        try:
            render_id = report.data["baseline"]["render_id"]
            if render_id not in current_baselines:
                current_baselines[render_id] = baseline(canvas, render_id)
            result["current"] = current_baselines[render_id] == report.data["baseline"]
        except Http404:
            result["current"] = False
        results.append(result)
    return {
        "schema_version": 1,
        "brief": brief(canvas),
        "targets": items,
        "records": results,
        "rules": [
            "历史定稿不自动继承到新版本",
            "交付不包含费用核算，主观质量由用户确认",
            "当前状态只比较业务版本；确认交付前会重新检查实际文件",
        ],
    }
