"""Runtime helpers for workflow node schema definitions."""

from copy import deepcopy
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional

from django.db import transaction
from jinja2 import Template, TemplateError

from .models import WorkflowEdge, WorkflowNode, WorkflowNodeRun, WorkflowNodeSchema
from .image_references import IMAGE_MENTION, compile_image_references


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    if value is None or value == '':
        return []
    if isinstance(value, list):
        return [item for item in value if item]
    return [value]


def _append_unique(items: List[Any], value: Any) -> None:
    if not value or value in items:
        return
    items.append(value)


def _is_online_url(value: str) -> bool:
    return value.startswith(('http://', 'https://'))


def _extract_image_urls(payload: Any, *, prefer_online_url: bool = False) -> List[str]:
    """Extract image URLs from a workflow image node output payload."""
    if not isinstance(payload, dict):
        return []

    preferred_urls: List[str] = []
    fallback_urls: List[str] = []
    if prefer_online_url:
        for key in ('original_url', 'source_url'):
            value = payload.get(key)
            if isinstance(value, str) and _is_online_url(value.strip()):
                _append_unique(preferred_urls, value.strip())

    for key in ('image_url', 'imageUrl', 'source_image_url', 'url'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            _append_unique(fallback_urls, value.strip())

    data = payload.get('data')
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                nested_values = _extract_image_urls(item, prefer_online_url=prefer_online_url)
                target_urls = preferred_urls if prefer_online_url and any(_is_online_url(value) for value in nested_values) else fallback_urls
                for value in nested_values:
                    _append_unique(target_urls, value)

    tiles = payload.get('tiles')
    if isinstance(tiles, list):
        for item in tiles:
            if isinstance(item, dict):
                nested_values = _extract_image_urls(item, prefer_online_url=prefer_online_url)
                target_urls = preferred_urls if prefer_online_url and any(_is_online_url(value) for value in nested_values) else fallback_urls
                for value in nested_values:
                    _append_unique(target_urls, value)

    storyboards = payload.get('storyboards')
    if isinstance(storyboards, list):
        for storyboard in storyboards:
            if not isinstance(storyboard, dict):
                continue
            images = storyboard.get('images')
            if isinstance(images, list):
                for image in images:
                    if isinstance(image, dict):
                        nested_values = _extract_image_urls(image, prefer_online_url=prefer_online_url)
                        target_urls = preferred_urls if prefer_online_url and any(_is_online_url(value) for value in nested_values) else fallback_urls
                        for value in nested_values:
                            _append_unique(target_urls, value)
    return preferred_urls if preferred_urls else fallback_urls


def _extract_text_prompt(payload: Any) -> str:
    """Extract the most useful text content from an upstream node payload."""
    if not isinstance(payload, dict):
        return ''

    for key in ('rewritten_text', 'source_text', 'raw_text', 'text', 'summary', 'prompt'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _payload_from_upstream_run(
    node_run: WorkflowNodeRun,
    upstream_node: WorkflowNode,
    *,
    prefer_output_payload: bool = False,
) -> Dict[str, Any]:
    if not node_run.workflow_run_id:
        return {}

    upstream_run = (
        WorkflowNodeRun.objects
        .filter(
            workflow_run_id=node_run.workflow_run_id,
            node_id=upstream_node.id,
            status='completed',
        )
        .order_by('-sequence', '-created_at')
        .first()
    )
    if not upstream_run:
        return {}
    normalized_output = _as_dict(upstream_run.normalized_output)
    output_payload = _as_dict(upstream_run.output_payload)
    if prefer_output_payload:
        return {**normalized_output, **output_payload}
    return {**output_payload, **normalized_output}


def _merge_upstream_image_inputs(
    node_run: WorkflowNodeRun, input_payload: Dict[str, Any]
) -> None:
    if node_run.node_type not in {"image_generation", "video_generation"}:
        return
    if not node_run.node_id or not node_run.canvas_id:
        return

    upstream_nodes = frozen_upstream_nodes(node_run, image=True)
    if upstream_nodes is None:
        upstream_nodes = list(
            WorkflowNode.objects.filter(
                outgoing_edges__canvas=node_run.canvas,
                outgoing_edges__target_node_id=node_run.node_id,
                outgoing_edges__is_enabled=True,
                node_type="image_generation",
                is_enabled=True,
            ).distinct()
        )
    if not upstream_nodes:
        return

    upstream_image_urls: List[str] = []
    prefer_online_url = node_run.node_type in {"image_generation", "video_generation"}
    for upstream_node in upstream_nodes:
        payload = _payload_from_upstream_run(
            node_run,
            upstream_node,
            prefer_output_payload=prefer_online_url,
        ) or _as_dict(upstream_node.latest_output)
        image_urls = _extract_image_urls(payload, prefer_online_url=prefer_online_url)
        if not image_urls and getattr(node_run, "execution_context", {}):
            # An uploaded image reference can live in editable config without a model run.
            image_urls = _extract_image_urls(
                upstream_node.config_data, prefer_online_url=prefer_online_url
            )
        for image_url in image_urls:
            _append_unique(upstream_image_urls, image_url)

    if not upstream_image_urls:
        return

    if node_run.node_type == "video_generation":
        image_urls = _as_list(
            input_payload.get("image_urls")
            or input_payload.get("images")
            or input_payload.get("source_images")
        )
        for image_url in upstream_image_urls:
            _append_unique(image_urls, image_url)
        if image_urls:
            input_payload["image_urls"] = image_urls
            input_payload.setdefault("source_images", image_urls)
            input_payload.setdefault("image_url", image_urls[0])
        return

    reference_images = _as_list(
        input_payload.get("source_images")
        or input_payload.get("images")
        or input_payload.get("image")
    )
    source_image_url = str(
        input_payload.get("source_image_url") or input_payload.get("image_url") or ""
    ).strip()
    if source_image_url:
        _append_unique(reference_images, source_image_url)
    for image_url in upstream_image_urls:
        _append_unique(reference_images, image_url)
    if reference_images:
        input_payload.setdefault("source_image_url", reference_images[0])
        input_payload["source_images"] = reference_images


def _merge_upstream_text_inputs(
    node_run: WorkflowNodeRun, input_payload: Dict[str, Any]
) -> None:
    if node_run.node_type != "video_generation":
        return
    if str(input_payload.get("prompt") or "").strip():
        return
    if not node_run.node_id or not node_run.canvas_id:
        return

    upstream_nodes = frozen_upstream_nodes(node_run, image=False)
    if upstream_nodes is None:
        upstream_nodes = list(
            WorkflowNode.objects.filter(
                outgoing_edges__canvas=node_run.canvas,
                outgoing_edges__target_node_id=node_run.node_id,
                outgoing_edges__is_enabled=True,
                is_enabled=True,
            )
            .exclude(node_type="image_generation")
            .distinct()
        )
    if not upstream_nodes:
        return

    upstream_texts: List[str] = []
    for upstream_node in upstream_nodes:
        payload = _payload_from_upstream_run(node_run, upstream_node) or _as_dict(
            upstream_node.latest_output
        )
        text_prompt = _extract_text_prompt(payload)
        if not text_prompt and getattr(node_run, "execution_context", {}):
            text_prompt = str(upstream_node.config_data.get("text") or "").strip()
        if text_prompt:
            _append_unique(upstream_texts, text_prompt)

    if not upstream_texts:
        return

    input_payload["prompt"] = "\n\n".join(upstream_texts)
    input_payload.setdefault("text", upstream_texts[0])


def _get_path(data: Any, path: str, default: Any = None) -> Any:
    """Resolve a simple dot path with numeric list indexes."""
    if not path:
        return data
    current = data
    for part in str(path).split('.'):
        if current is None:
            return default
        if isinstance(current, dict):
            current = current.get(part, default)
            continue
        if isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else default
            continue
        return default
    return current


def _render_string(value: str, context: Dict[str, Any]) -> str:
    try:
        return Template(value).render(**context)
    except TemplateError:
        return value


def _render_value(value: Any, context: Dict[str, Any]) -> Any:
    if isinstance(value, str):
        return _render_string(value, context)
    if isinstance(value, list):
        return [_render_value(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _render_value(item, context) for key, item in value.items()}
    return value


def _schema_key_from_run(node_run: WorkflowNodeRun) -> str:
    input_payload = _as_dict(node_run.input_payload)
    node_config = _as_dict(getattr(node_run.node, 'config_data', None)) if node_run.node_id else {}
    output_schema = _as_dict(getattr(node_run.node, 'output_schema', None)) if node_run.node_id else {}
    return str(
        input_payload.get('node_schema_key')
        or input_payload.get('schema_key')
        or node_config.get('node_schema_key')
        or node_config.get('schema_key')
        or output_schema.get('node_schema_key')
        or output_schema.get('schema_key')
        or ''
    ).strip()


def resolve_node_schema(node_run: WorkflowNodeRun) -> Optional[WorkflowNodeSchema]:
    context = getattr(node_run, "execution_context", {}) or {}
    if context:
        snapshot = context.get("node_schema")
        return SimpleNamespace(**deepcopy(snapshot)) if snapshot else None
    schema_key = _schema_key_from_run(node_run)
    if not schema_key:
        return None
    return WorkflowNodeSchema.objects.filter(key=schema_key, is_active=True).first()


def serialize_node_schema(schema: WorkflowNodeSchema) -> Dict[str, Any]:
    return {
        'key': schema.key,
        'name': schema.name,
        'description': schema.description,
        'system_prompt': schema.system_prompt,
        'schema_config': schema.schema_config or {},
        'ui_config': schema.ui_config or {},
    }


def prepare_node_run_input_payload(node_run: WorkflowNodeRun) -> Dict[str, Any]:
    input_payload = deepcopy(_as_dict(node_run.input_payload))
    context = getattr(node_run, "execution_context", {}) or {}
    if context:
        batch_ids = set(context.get("batch_node_ids", []))
        selected_images = [
            node
            for node in frozen_upstream_nodes(node_run, image=True)
            if node.id in batch_ids
        ]
        stale_urls = {
            url
            for node in selected_images
            for payload in (node.latest_output, node.config_data)
            for prefer_online in (False, True)
            for url in _extract_image_urls(payload, prefer_online_url=prefer_online)
        }
        # Legacy UI payloads can contain the selected parent's previous output.
        # Remove only references proven to belong to a regenerated batch parent.
        for key in (
            "image",
            "images",
            "source_images",
            "image_urls",
            "image_url",
            "source_image_url",
        ):
            value = input_payload.get(key)
            if isinstance(value, str) and value in stale_urls:
                input_payload.pop(key)
            elif isinstance(value, list):
                input_payload[key] = [item for item in value if item not in stale_urls]
        texts = []
        old_texts = []
        has_selected_text = False
        for node in frozen_upstream_nodes(node_run, image=False):
            output = _payload_from_upstream_run(node_run, node) or node.latest_output
            text = _extract_text_prompt(output) or str(
                node.config_data.get("text") or ""
            )
            if text:
                texts.append(text)
            old = _extract_text_prompt(node.latest_output) or str(
                node.config_data.get("text") or ""
            )
            if old:
                old_texts.append(old)
            has_selected_text = has_selected_text or node.id in batch_ids
        text = "\n\n".join(texts)
        if node_run.node_type == "rewrite":
            if has_selected_text:
                input_payload["upstream_text"] = text
            else:
                input_payload.setdefault("upstream_text", text)
        elif node_run.node_type == "image_generation":
            if has_selected_text:
                input_payload["text"] = text
                old_prefix = "剧本内容：\n" + "\n\n".join(old_texts)
                if old_texts and str(input_payload.get("prompt", "")).startswith(
                    old_prefix
                ):
                    input_payload["prompt"] = (
                        "剧本内容：\n"
                        + text
                        + input_payload["prompt"][len(old_prefix) :]
                    )
            else:
                input_payload.setdefault("text", text)
        elif node_run.node_type == "video_generation" and has_selected_text:
            input_payload["text"] = text
        elif node_run.node_type in {
            "dynamic_schema",
            "storyboard",
            "asset_extraction",
        } and not any(
            name in context.get("provided_fields", [])
            for name in ("raw_text", "text", "source_text", "original_text")
        ):
            input_payload["raw_text"] = "\n\n".join(
                part for part in (text, context["node_config"].get("text", "")) if part
            )
        if (
            node_run.node_type == "dynamic_schema"
            and has_selected_text
            and "node_text" in input_payload
        ):
            input_payload["raw_text"] = "\n\n".join(
                part for part in (text, input_payload["node_text"]) if part
            )
            input_payload["text"] = input_payload["raw_text"]
    _merge_upstream_image_inputs(node_run, input_payload)
    _merge_upstream_text_inputs(node_run, input_payload)
    if node_run.node_type in {"image_generation", "video_generation"} and any(
        IMAGE_MENTION.search(str(input_payload.get(key) or ""))
        for key in ("prompt", "text")
    ):
        upstream_images = frozen_upstream_nodes(node_run, image=True)
        if upstream_images is None:
            upstream_images = WorkflowNode.objects.filter(
                outgoing_edges__canvas_id=node_run.canvas_id,
                outgoing_edges__target_node_id=node_run.node_id,
                outgoing_edges__is_enabled=True,
                node_type="image_generation",
                is_enabled=True,
            ).distinct() if node_run.node_id and node_run.canvas_id else []
        compile_image_references(
            input_payload,
            upstream_images,
            lambda node: _payload_from_upstream_run(
                node_run, node, prefer_output_payload=True
            ),
            _extract_image_urls,
        )
    schema = resolve_node_schema(node_run)
    if schema:
        input_payload["__node_schema"] = serialize_node_schema(schema)
        input_payload.setdefault("node_schema_key", schema.key)
    return input_payload


def frozen_upstream_nodes(node_run, *, image):
    context = getattr(node_run, "execution_context", {}) or {}
    if not context:
        return None
    return [
        SimpleNamespace(**deepcopy(node))
        for node in context.get("upstream_nodes", [])
        if (node["node_type"] == "image_generation") == image
    ]


def render_schema_system_prompt(input_payload: Dict[str, Any], fallback: str) -> str:
    schema_payload = _as_dict(input_payload.get('__node_schema'))
    system_prompt = str(schema_payload.get('system_prompt') or '').strip()
    if not system_prompt:
        return fallback
    context = {
        **input_payload,
        'input': input_payload,
        'node_schema': schema_payload,
    }
    return _render_string(system_prompt, context).strip() or fallback


def apply_node_schema_output_normalization(
    node_run: WorkflowNodeRun,
    *,
    output_payload: Dict[str, Any],
    normalized_output: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach generic schema output metadata without breaking domain payloads."""
    schema = resolve_node_schema(node_run)
    if not schema:
        return normalized_output

    schema_config = _as_dict(schema.schema_config)
    output_schema = _as_dict(schema_config.get('output_schema'))
    normalized = deepcopy(_as_dict(normalized_output))
    raw_output = _as_dict(output_payload)

    def get_from_outputs(path: str) -> Any:
        value = _get_path(normalized, path)
        if value is None:
            value = _get_path(raw_output, path)
        return value

    items_path = str(output_schema.get('items_path') or '').strip()
    source_text_path = str(output_schema.get('source_text_path') or '').strip()
    summary_path = str(output_schema.get('summary_path') or '').strip()
    output_type = str(output_schema.get('output_type') or '').strip() or 'single'

    schema_output = {
        'output_type': output_type,
        'domain': output_schema.get('domain', ''),
        'items_path': items_path,
        'source_text_path': source_text_path,
        'summary_path': summary_path,
    }
    if items_path:
        items = get_from_outputs(items_path)
        schema_output['items'] = items if isinstance(items, list) else []
    if source_text_path:
        schema_output['source_text'] = get_from_outputs(source_text_path) or ''
    if summary_path:
        schema_output['summary'] = get_from_outputs(summary_path) or ''

    normalized['schema_output'] = schema_output
    normalized['node_schema'] = {
        'key': schema.key,
        'name': schema.name,
    }
    return normalized


def _iter_schema_items(schema: WorkflowNodeSchema, normalized_output: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    schema_output = _as_dict(normalized_output.get('schema_output'))
    items = schema_output.get('items')
    if items is None:
        output_schema = _as_dict(_as_dict(schema.schema_config).get('output_schema'))
        items = _get_path(normalized_output, str(output_schema.get('items_path') or '').strip())
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _template_ref(value: Any, context: Dict[str, Any]) -> str:
    return str(_render_value(value, context) if value is not None else '').strip()


def materialize_node_schema_subgraph(
    node_run: WorkflowNodeRun, normalized_output: Dict[str, Any]
) -> Dict[str, int]:
    """Compatibility entry for explicit internal callers; never auto-run on success.

    Only persisted completed results may be expanded. All candidate construction,
    protection, validation and writes delegate to the same UI/MCP services.
    """
    from rest_framework.exceptions import ValidationError
    from .node_capabilities import canonical_type
    from .expansion_service import preview_expansion
    from .graph_state import commit_graph
    from .state_service import fingerprint

    counts = {
        "nodes_created": 0,
        "nodes_updated": 0,
        "edges_created": 0,
        "edges_updated": 0,
    }
    run = WorkflowNodeRun.objects.select_related("canvas__created_by", "node").get(
        pk=node_run.pk
    )
    if not run.node_id or canonical_type(run.node.node_type) != "dynamic_schema":
        return counts
    if run.status != "completed" or normalized_output != run.normalized_output:
        raise ValidationError("展开必须使用数据库中已完成的结构结果；不能注入运行事实")
    user = run.canvas.created_by
    if not user or not user.is_active:
        raise ValidationError("展开用户授权无效")
    preview = preview_expansion(
        user,
        run.canvas_id,
        run.node_id,
        {
            "schema_version": 1,
            "base_revision": run.canvas.edit_revision,
            "run_id": str(run.pk),
        },
    )
    for kind in ("nodes", "edges"):
        counts[kind + "_created"] = len(preview["changes"][kind]["created"])
        counts[kind + "_updated"] = len(preview["changes"][kind]["updated"])
    if preview.get("requires_baseline") or any(
        preview["changes"][kind][action]
        for kind in ("nodes", "edges")
        for action in ("created", "updated", "removed")
    ):
        commit_graph(
            user,
            run.canvas_id,
            {
                "schema_version": 1,
                "base_revision": preview["base_revision"],
                "request_id": "expansion:" + fingerprint(preview["expansion"]),
                "document": preview["document"],
                "expansion": preview["expansion"],
            },
            source="system",
        )
    return counts
