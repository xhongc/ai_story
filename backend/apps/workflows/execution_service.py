"""The single acceptance path for UI and Agent node execution commands."""

from copy import deepcopy
import json
import re
import uuid

from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.models.models import ModelProvider
from apps.models.model_catalog import active_model_providers
from .models import (
    WorkflowCanvas,
    WorkflowExecutionRequest,
    WorkflowNode,
    WorkflowNodeRun,
    WorkflowRun,
)
from .node_capabilities import (
    EXECUTABLE_TYPES,
    canonical_type,
    contract,
    resolve_execution_schema,
    validate_input,
)
from .state_service import StateConflict, check_revision, fingerprint, json_snapshot

ACTIVE = {"pending", "queued", "running", "waiting_callback"}


def _item(item):
    if not isinstance(item, dict):
        raise ValidationError("节点执行参数必须是对象")
    allowed = {
        "node_id",
        "input_payload",
        "upstream_snapshot",
        "trigger_source",
        "idempotency_key",
        "expected_contract_version",
        "expected_schema_version",
    }
    if set(item) - allowed:
        raise ValidationError("包含未知的节点执行字段")
    try:
        node_id = str(uuid.UUID(str(item["node_id"])))
    except (KeyError, ValueError, TypeError) as exc:
        raise ValidationError("需要有效的 node_id") from exc
    payload = item.get("input_payload", {})
    upstream = item.get("upstream_snapshot", {})
    if not isinstance(payload, dict) or not isinstance(upstream, dict):
        raise ValidationError("input_payload/upstream_snapshot 必须是对象")
    trigger = item.get("trigger_source") or "manual"
    if not isinstance(trigger, str) or len(trigger) > 50:
        raise ValidationError("trigger_source 格式无效")
    key = item.get("idempotency_key", "")
    if not isinstance(key, str) or len(key) > 255:
        raise ValidationError("幂等键长度不能超过 255")
    return {
        "node_id": node_id,
        "input_payload": deepcopy(payload),
        "upstream_snapshot": deepcopy(upstream),
        "trigger_source": trigger,
        "idempotency_key": key,
        "expected_contract_version": item.get("expected_contract_version"),
        "expected_schema_version": item.get("expected_schema_version"),
    }


def _provider_snapshot(kind, payload, context):
    if (
        kind == "audio"
        or kind == "image_generation"
        and payload.get("operation") == "grid_split"
    ):
        return None
    provider_type = "llm"
    if kind == "video_generation":
        provider_type = "image2video"
    elif kind == "image_generation":
        # Acceptance must not download references or invoke any executor.
        editing = str(
            payload.get("mode") or payload.get("edit_mode") or ""
        ).lower() in {"inpaint", "img2img", "image_edit", "edit"}
        editing = (
            editing
            or bool(payload.get("mask") or payload.get("mask_image"))
            or payload.get("provider_type") == "image_edit"
        )
        references = (
            payload.get("image")
            or payload.get("images")
            or payload.get("source_images")
            or payload.get("source_image_url")
        )
        references = references or any(
            node["node_type"] == "image_generation"
            for node in context["upstream_nodes"]
        )
        editing = editing or payload.get("force_edit") is True and bool(references)
        provider_type = "image_edit" if editing else "text2image"
    query = active_model_providers(provider_type)
    from apps.models.capabilities import filter_capabilities
    basic_capability = {'llm': 'text_generation', 'text2image': 'image_generation',
                        'image_edit': 'image_editing', 'image2video': 'video_generation'}[provider_type]
    query = filter_capabilities(query, {'capabilities': basic_capability})
    model = payload.get("model", "")
    if model:
        by_name = query.filter(model_name=model).first()
        if by_name is None:
            try:
                by_name = query.filter(pk=uuid.UUID(str(model))).first()
            except (ValueError, TypeError):
                pass
        provider = by_name
    else:
        provider = query.first()
    if provider is None:
        raise ValidationError({"model": "所选模型不可用；未自动切换到其他付费模型"})
    if kind in {"image_generation", "video_generation"}:
        from apps.models.reference_limits import reference_image_limit
        from .node_schema_runtime import _extract_image_urls
        limit = reference_image_limit(provider)
        urls = set()
        aliases = {}
        for node in context['upstream_nodes']:
            if node['node_type'] != 'image_generation':
                continue
            media = node['latest_output'] or node['config_data']
            canonical = _extract_image_urls(media, prefer_online_url=True)
            if len(canonical) == 1:
                for value in _extract_image_urls(media) + _extract_image_urls(node['config_data']):
                    aliases[value] = canonical[0]
        for field in ('source_images', 'image_urls', 'images', 'image', 'source_image_url', 'image_url'):
            value = payload.get(field) or []
            urls.update(aliases.get(item, item) for item in (value if isinstance(value, list) else [value]) if isinstance(item, str))
        for node in context['upstream_nodes']:
            if node['node_type'] == 'image_generation':
                urls.update(_extract_image_urls(node['latest_output'] or node['config_data'], prefer_online_url=True))
        if limit is not None and len(urls) > limit:
            raise ValidationError(f'所选模型最多支持 {limit} 张参考图，当前有 {len(urls)} 张，请减少图片后重试')
    payload["model"] = str(provider.pk)
    if kind == "video_generation":
        from core.ai_client.video_capabilities import (
            video_capabilities,
            validate_video_settings,
        )

        duration = payload.get("duration_seconds", payload.get("duration", 5))
        if isinstance(duration, str):
            matched = re.fullmatch(r"([1-9][0-9]*)(?:s)?", duration.strip())
            duration = int(matched.group(1)) if matched else None
        if type(duration) is not int or duration < 1:
            raise ValidationError("视频时长必须是正整数秒，旧格式如 5s 也可使用")
        payload["duration_seconds"] = duration
        if "duration" in payload:
            payload["duration"] = duration
        limits = video_capabilities(
            provider.executor_class or provider.get_default_executor(),
            provider.model_name,
        )
        if limits:
            try:
                payload["resolution"] = validate_video_settings(
                    limits,
                    payload.get("resolution") or limits["default_resolution"],
                    duration,
                )
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
    return {
        "id": str(provider.pk),
        "provider_type": provider.provider_type,
        "version": provider.updated_at.isoformat(),
    }


def _context(user, node, payload, request_id):
    upstream = list(
        WorkflowNode.objects.filter(
            outgoing_edges__canvas=node.canvas,
            outgoing_edges__target_node=node,
            outgoing_edges__is_enabled=True,
            is_enabled=True,
        )
        .order_by("position_y", "position_x", "id")
        .distinct()
    )
    context = {
        "schema_version": 1,
        "request_id": request_id,
        "contract_version": contract(node.node_type)["contract_version"],
        "node_config": deepcopy(node.config_data or {}),
        "node_schema": resolve_execution_schema(user, node, payload),
        "upstream_nodes": [
            {
                "id": str(n.pk),
                "node_type": canonical_type(n.node_type),
                "latest_output": deepcopy(n.latest_output or {}),
                "config_data": deepcopy(n.config_data or {}),
            }
            for n in upstream
        ],
    }
    if canonical_type(node.node_type) == 'rewrite' and node.canvas.project_id:
        from apps.content.rewrite_service import rewrite_revision

        context['rewrite_base'] = {
            'project_id': str(node.canvas.project_id),
            'revision': rewrite_revision(node.canvas.project),
        }
    if canonical_type(node.node_type) == 'asset_extraction' and node.canvas.project_id:
        from .services import asset_extraction_revision

        context['asset_extraction_base'] = {
            'project_id': str(node.canvas.project_id),
            'revision': asset_extraction_revision(node.canvas.project_id),
        }
    if canonical_type(node.node_type) == 'storyboard' and node.canvas.project_id:
        from apps.projects.storyboard_state import snapshot

        context['storyboard_base'] = {
            'project_id': str(node.canvas.project_id),
            'revision': snapshot(node.canvas.project)['revision'],
        }
    if canonical_type(node.node_type) in ('image_generation', 'video_generation') and node.canvas.project_id:
        from .services import media_storyboard_targets

        context['media_storyboard_targets'] = media_storyboard_targets(node.canvas.project_id)
    return context


def _defaults(node, payload):
    config = node.config_data or {}
    from .node_capabilities import INPUT_FIELDS, COMMON_FIELDS

    for key in (
        set(INPUT_FIELDS.get(canonical_type(node.node_type), "").split())
        | COMMON_FIELDS
    ):
        if key not in payload and key in config:
            payload[key] = deepcopy(config[key])
    if canonical_type(node.node_type) == "rewrite":
        if "text" in config:
            payload.setdefault("original_text", config["text"])
        if "prompt" in config:
            payload.setdefault("instruction", config["prompt"])
    if canonical_type(node.node_type) == "dynamic_schema" and "text" in config:
        payload.setdefault("raw_text", config["text"])
    if "aspectRatio" in payload:
        payload.setdefault("aspect_ratio", payload["aspectRatio"])
    return payload


def _validate_execution_input(kind, payload, context):
    """Validate required intent without downloading or guessing missing media facts."""
    upstream = context["upstream_nodes"]
    if kind == "rewrite" and not str(payload.get("instruction") or "").strip():
        raise ValidationError("文本执行缺少 instruction")
    if (
        kind in {"dynamic_schema", "storyboard", "asset_extraction"}
        and not upstream
        and not any(
            str(payload.get(key) or "").strip()
            for key in ("raw_text", "text", "source_text", "original_text")
        )
    ):
        raise ValidationError("结构执行缺少输入文本或上游节点")
    if kind == "image_generation":
        if payload.get("operation") == "grid_split":
            if not payload.get("source_image_url") or not all(
                type(payload.get(k)) is int and 1 <= payload[k] <= 16
                for k in ("grid_rows", "grid_cols")
            ):
                raise ValidationError(
                    "拆图需要 source_image_url 和 1 到 16 的整数行列数"
                )
        elif payload.get("operation"):
            raise ValidationError("不支持的图片操作")
        elif (
            not upstream
            and not str(payload.get("prompt") or payload.get("text") or "").strip()
        ):
            raise ValidationError("图片生成缺少提示词或上游节点")
    if (
        kind == "audio"
        and not str(payload.get("audio_url") or payload.get("audioUrl") or "").strip()
    ):
        raise ValidationError("当前音频节点仅支持已有 audio_url，不支持 TTS/音乐生成")
    if kind == "video_generation":
        if not upstream and not any(
            payload.get(key) for key in ("prompt", "text", "content")
        ):
            raise ValidationError("视频执行缺少提示词或上游节点")


def submit_execution(
    user,
    canvas_id,
    items,
    *,
    request_id=None,
    kind="single",
    base_revision=None,
    agent_grant=None,
    origin_agent_run_id=None,
    image_batch_budget=None,
    budget_approval=None,
):
    """Lock the aggregate before deduplication, validation, sequence and outbox writes.

    Original client intent is fingerprinted before reading mutable node state.
    Replays return original run IDs even if nodes/configuration have since changed.
    """
    from .services import (
        create_node_run_event,
        enqueue_node_run,
        topologically_sort_selected_nodes,
        launch_ready_node_runs,
    )

    if user is None or not user.is_authenticated or not user.is_active:
        raise PermissionDenied("执行需要有效用户授权")
    if (
        kind not in {"single", "selection"}
        or not isinstance(items, list)
        or not 1 <= len(items) <= 200
    ):
        raise ValidationError("一次执行需要 1 到 200 个节点")
    normalized = [_item(item) for item in items]
    ids = [item["node_id"] for item in normalized]
    if len(ids) != len(set(ids)) or kind == "single" and len(ids) != 1:
        raise ValidationError("节点列表重复或执行范围无效")
    payload = {
        "schema_version": 1,
        "kind": kind,
        "nodes": normalized,
        "base_revision": base_revision,
    }
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError("执行请求必须是有效 JSON") from exc
    if len(encoded.encode()) > 2 * 1024 * 1024:
        raise ValidationError("执行请求不能超过 2 MB")
    digest = fingerprint(
        {
            **payload,
            "nodes": [
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"idempotency_key", "trigger_source"}
                }
                for item in normalized
            ],
        }
    )
    if request_id is not None and not isinstance(request_id, str):
        raise ValidationError("request_id 必须是字符串")
    if not request_id:
        if kind == "single" and normalized[0]["idempotency_key"]:
            request_id = normalized[0]["idempotency_key"]
        elif all(item["idempotency_key"] for item in normalized):
            request_id = "selection:" + fingerprint(
                [item["idempotency_key"] for item in normalized]
            )
        else:
            request_id = (
                uuid.uuid4().hex
            )  # Compatibility only; returned for safe retries.
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 255
    ):
        raise ValidationError("request_id 长度必须为 1 到 255")
    request_id = request_id.strip()
    with transaction.atomic():
        canvas = get_object_or_404(
            WorkflowCanvas.objects.select_for_update(),
            pk=canvas_id,
            project__user=user,
            created_by=user,
        )
        previous = WorkflowExecutionRequest.objects.filter(
            canvas=canvas, actor=user, request_id=request_id
        ).first()
        binding = [str(canvas.pk), str(user.pk), request_id, fingerprint(payload),
                   agent_grant['run_id'] if agent_grant else None]
        approval, expired = None, False
        if budget_approval is not None:
            from .image_derivation import read_node_execution_approval

            if image_batch_budget or not isinstance(budget_approval, str) or not budget_approval or len(budget_approval) > 8192:
                raise ValidationError("节点执行确认格式无效")
            approval, expired = read_node_execution_approval(budget_approval, binding)
        if previous:
            if agent_grant:
                from .state_auth import execution_grant_live

                if not approval and not execution_grant_live(user.pk, agent_grant):
                    raise PermissionDenied("节点执行授权已结束")
                if previous.payload.get("agent_run_id") != agent_grant["run_id"]:
                    raise PermissionDenied("请求不属于本轮执行授权")
            if previous.fingerprint != digest:
                raise StateConflict("request_id 已用于不同的执行参数")
            existing = {
                str(run.pk): run
                for run in WorkflowNodeRun.objects.filter(pk__in=previous.run_ids)
            }
            if set(existing) != set(previous.run_ids):
                raise StateConflict("原任务记录不完整，请核对历史；未重新执行")
            return [existing[identity] for identity in previous.run_ids], True
        if expired:
            raise ValidationError("节点执行报价已过期，请重新提交。")
        if agent_grant:
            from .state_auth import execution_grant_live
            from .image_derivation import agent_batch_approval_available

            authorized = (agent_batch_approval_available(user.pk, agent_grant) if approval
                          else execution_grant_live(user.pk, agent_grant))
            if (
                not authorized
                or not canvas.state_revision_enforced
            ):
                raise PermissionDenied("节点执行授权已结束或画布版本保护失效")
            check_revision(canvas, base_revision)
            if not set(ids).issubset(agent_grant["node_types"]):
                raise PermissionDenied("节点超出本轮执行授权")
            # Count durable command intent, not deletable task rows.
            accepted_payloads = WorkflowExecutionRequest.objects.filter(
                canvas=canvas, actor=user, payload__agent_run_id=agent_grant["run_id"]
            ).values_list("payload", flat=True)
            consumed = [
                item["node_id"]
                for accepted in accepted_payloads
                for item in accepted["nodes"]
            ]
            if len(consumed) + len(ids) > agent_grant["max_runs"] or set(
                consumed
            ).intersection(ids):
                raise PermissionDenied("本轮授权每个节点最多执行一次；请由用户重新授权")
        if base_revision is not None:
            check_revision(canvas, base_revision)
        if canvas.status == "archived":
            raise ValidationError("已归档画布不能执行")
        nodes = list(
            WorkflowNode.objects.select_for_update().filter(canvas=canvas, pk__in=ids)
        )
        by_id = {str(node.pk): node for node in nodes}
        if set(by_id) != set(ids):
            raise ValidationError("存在无效节点或节点不属于当前画布")
        if WorkflowNodeRun.objects.filter(
            canvas=canvas, node_id__in=ids, status__in=ACTIVE
        ).exists():
            raise StateConflict("所选节点已有活动任务，请查询原任务")
        try:
            ordered = topologically_sort_selected_nodes(canvas, ids)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        command = WorkflowExecutionRequest.objects.create(
            canvas=canvas,
            actor=user,
            request_id=request_id,
            fingerprint=digest,
            kind=kind,
            payload=json_snapshot(
                {
                    **payload,
                    **({"agent_run_id": agent_grant["run_id"]} if agent_grant else {}),
                }
            ),
        )
        workflow_run = (
            WorkflowRun.objects.create(
                project=canvas.project,
                series=canvas.series,
                definition=canvas.definition,
                created_by=user,
                status="pending",
                trigger_mode="manual",
            )
            if kind == "selection"
            else None
        )
        specs = {item["node_id"]: item for item in normalized}
        runs = []
        for identity in ordered:
            node = by_id[identity]
            node_type = canonical_type(node.node_type)
            if node_type not in EXECUTABLE_TYPES or not node.is_enabled:
                raise ValidationError("节点类型不支持执行或已停用")
            data = _defaults(node, deepcopy(specs[identity]["input_payload"]))
            validate_input(node_type, data)
            context = _context(user, node, data, request_id)
            context["provided_fields"] = sorted(specs[identity]["input_payload"])
            context["actor_id"] = user.pk
            if origin_agent_run_id:
                context["agent_run_id"] = origin_agent_run_id
            if agent_grant:
                if agent_grant["node_types"][identity] != node_type:
                    raise PermissionDenied("节点类型已变化，请由用户重新授权")
                context["agent_run_id"] = agent_grant["run_id"]
                if not approval:
                    context["agent_grant"] = deepcopy(agent_grant)
            context["batch_node_ids"] = ids if workflow_run else []
            if (
                specs[identity]["expected_contract_version"] is not None
                and specs[identity]["expected_contract_version"]
                != context["contract_version"]
            ):
                raise StateConflict("节点执行契约已变化，请重新读取")
            if specs[identity]["expected_schema_version"] is not None and specs[
                identity
            ]["expected_schema_version"] != (context["node_schema"] or {}).get(
                "version"
            ):
                raise StateConflict("节点结构定义已变化，请重新读取")
            _validate_execution_input(node_type, data, context)
            if context["node_schema"]:
                data["node_schema_key"] = context["node_schema"]["key"]
            context["provider"] = _provider_snapshot(node_type, data, context)
            sequence = (node.runs.aggregate(value=Max("sequence"))["value"] or 0) + 1
            run = WorkflowNodeRun.objects.create(
                canvas=canvas,
                node=node,
                workflow_run=workflow_run,
                node_key=node.node_key,
                node_type=node_type,
                status="pending",
                sequence=sequence,
                trigger_source=specs[identity]["trigger_source"],
                input_payload=data,
                upstream_snapshot=specs[identity]["upstream_snapshot"],
                execution_context=context,
                idempotency_key=(
                    request_id
                    if kind == "single"
                    else (
                        specs[identity]["idempotency_key"]
                        or "node:" + fingerprint([request_id, identity])
                    )
                ),
            )
            create_node_run_event(
                run,
                "run_created",
                {
                    "trigger_source": run.trigger_source,
                    "sequence": sequence,
                    "request_id": request_id,
                },
            )
            runs.append(run)
        command.run_ids = [str(run.pk) for run in runs]
        if image_batch_budget:
            command.payload["image_batch_budget"] = image_batch_budget
        else:
            from .image_derivation import reserve_node_execution_budget

            budget = reserve_node_execution_budget(
                canvas, runs, approval=approval,
                binding=binding,
            )
            if budget:
                command.payload["node_execution_budget"] = budget
        command.save(update_fields=["run_ids", "payload"])
        if workflow_run:
            launch_ready_node_runs(str(workflow_run.pk))
        else:
            enqueue_node_run(runs[0])
    for run in runs:
        run.refresh_from_db()
    return runs, False


def submit_node(user, node_id, payload):
    if user is None or not user.is_authenticated or not user.is_active:
        raise PermissionDenied("执行需要有效用户授权")
    if not isinstance(payload, dict) or set(payload) - {
        "input_payload",
        "upstream_snapshot",
        "trigger_source",
        "idempotency_key",
        "request_id",
        "base_revision",
        "schema_version",
        "expected_contract_version",
        "expected_schema_version",
        "budget_approval",
    }:
        raise ValidationError("执行请求字段无效")
    if (
        type(payload.get("schema_version", 1)) is not int
        or payload.get("schema_version", 1) != 1
    ):
        raise ValidationError("不支持的执行请求版本")
    node = get_object_or_404(
        WorkflowNode, pk=node_id, canvas__project__user=user, canvas__created_by=user
    )
    if (
        "request_id" in payload
        and payload["request_id"] is not None
        and not isinstance(payload["request_id"], str)
    ):
        raise ValidationError("request_id 必须是字符串")
    key = payload.get("request_id") or payload.get("idempotency_key")
    if (
        payload.get("request_id")
        and payload.get("idempotency_key")
        and payload["request_id"] != payload["idempotency_key"]
    ):
        raise ValidationError("request_id 与 idempotency_key 必须相同")
    spec = {
        k: v
        for k, v in payload.items()
        if k not in {"request_id", "base_revision", "schema_version", "budget_approval"}
    }
    spec["node_id"] = str(node.pk)
    return submit_execution(
        user,
        node.canvas_id,
        [spec],
        request_id=key,
        base_revision=payload.get("base_revision"),
        budget_approval=payload.get("budget_approval"),
    )


def submit_selection(user, canvas_id, payload, *, image_batch_budget=None):
    if not isinstance(payload, dict) or set(payload) - {
        "nodes",
        "request_id",
        "base_revision",
        "schema_version",
        "budget_approval",
    }:
        raise ValidationError("批次执行请求字段无效")
    if (
        type(payload.get("schema_version", 1)) is not int
        or payload.get("schema_version", 1) != 1
    ):
        raise ValidationError("不支持的执行请求版本")
    return submit_execution(
        user,
        canvas_id,
        payload.get("nodes"),
        kind="selection",
        request_id=payload.get("request_id"),
        base_revision=payload.get("base_revision"),
        image_batch_budget=image_batch_budget,
        budget_approval=payload.get("budget_approval"),
    )


def read_execution_request(user, canvas_id, request_id):
    from .state_service import owned_canvas

    canvas = owned_canvas(user, canvas_id)
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 255
    ):
        raise ValidationError("需要有效的 request_id")
    command = get_object_or_404(
        WorkflowExecutionRequest,
        canvas=canvas,
        actor=user,
        request_id=request_id.strip(),
    )
    runs = {
        str(run.pk): run
        for run in WorkflowNodeRun.objects.filter(pk__in=command.run_ids)
    }
    return command, [runs[identity] for identity in command.run_ids if identity in runs]


def execution_provider(node_run):
    """Recheck mutable authorization/configuration before any model call."""
    context = node_run.execution_context or {}
    if not context:
        return None  # Legacy rows retain their old execution behavior.
    canvas = node_run.canvas
    from .state_auth import execution_grant_live

    if not execution_grant_live(context.get("actor_id"), context.get("agent_grant")):
        raise PermissionDenied("Agent 执行授权已结束，尚未调用模型")
    if (
        not canvas.created_by_id
        or not canvas.created_by.is_active
        or canvas.project.user_id != context.get("actor_id")
        or canvas.created_by_id != context.get("actor_id")
        or not node_run.node_id
        or not node_run.node.is_enabled
    ):
        raise ValidationError("执行授权或节点可用性已变化，尚未调用模型")
    expected = context.get("provider")
    if expected is None:
        return None
    provider = ModelProvider.objects.filter(pk=expected["id"], is_active=True).first()
    if provider is None or expected != {
        "id": str(provider.pk),
        "provider_type": provider.provider_type,
        "version": provider.updated_at.isoformat(),
    }:
        raise ValidationError("模型配置已变化，尚未调用供应商；请核对原任务")
    return provider
