"""Deterministic schema expansion candidates, committed through ordinary graph state.

No model execution, arbitrary template code, or Agent-specific business data.
History stores the last generated baseline; the live graph remains authoritative.
"""

from copy import deepcopy
import json
import math
import re
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from .graph_state import document_for, prepare_graph
from .models import WorkflowCanvas, WorkflowNodeRun, WorkflowStateChange
from .node_capabilities import canonical_type, resolve_execution_schema
from .state_service import StateConflict, check_revision, fingerprint, owned_canvas

NAMESPACE = uuid.UUID("348013b8-847b-4cb5-9165-ea4ecdfd2411")
FLOW = {
    "rewrite": "text",
    "image_generation": "image",
    "video_generation": "video",
    "dynamic_schema": "dynamicSchema",
    "asset_extraction": "dynamicSchema",
    "storyboard": "dynamicSchema",
}
SIZES = {
    "text": (400, 250),
    "image": (400, 250),
    "video": (400, 250),
    "audio": (400, 250),
    "dynamicSchema": (420, 280),
    "custom": (240, 140),
    "director": (320, 250),
    "group": (480, 320),
}
PATH = re.compile(r"^[\w$]+(?:\.[\w$]+)*$")
EXPR = re.compile(r"{{\s*([^{}]+?)\s*}}")
MISSING = object()
FACTS = {
    "status",
    "latest_output",
    "latestOutput",
    "workflowStatus",
    "isGenerating",
    "last_executed_at",
    "activeNodeRunId",
    "latestRun",
    "execution_context",
}


def path_value(value, path, default=MISSING):
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return default
    return value


def render(value, context, warnings):
    if isinstance(value, dict):
        return {key: render(item, context, warnings) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, context, warnings) for item in value]
    if not isinstance(value, str):
        return deepcopy(value)
    if len(value) > 200000:
        raise ValidationError("模板字段过长")

    def resolve(match):
        path = match.group(1).strip()
        if not PATH.fullmatch(path) or any(
            part.startswith("__") for part in path.split(".")
        ):
            raise ValidationError("模板只支持点路径，不支持表达式或代码执行")
        result = path_value(context, path)
        if result is MISSING:
            warnings.add("missing_path:" + path)
            return ""
        return deepcopy(result)

    exact = EXPR.fullmatch(value.strip())
    if exact:
        return resolve(exact)

    def interpolate(match):
        result = resolve(match)
        if isinstance(result, (dict, list, bool)) or result is None:
            return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return str(result)

    remaining = EXPR.sub("", value)
    if "{{" in remaining or "{%" in remaining:
        raise ValidationError("模板语法无效；仅支持 {{ item.field }} 等点路径")
    return EXPR.sub(interpolate, value)


def json_size(value):
    try:
        return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())
    except (ValueError, TypeError) as exc:
        raise ValidationError("展开源和模板必须是有效 JSON") from exc


def number(value, default):
    if value is None:
        return default
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValidationError("模板坐标和尺寸必须是有限数值")
    return value


def _source(user, canvas, node_id, run_id):
    try:
        uuid.UUID(str(node_id))
        if run_id is not None:
            uuid.UUID(str(run_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError("节点或执行 ID 无效") from exc
    node = get_object_or_404(canvas.nodes, pk=node_id)
    if canonical_type(node.node_type) != "dynamic_schema":
        raise ValidationError("共享展开仅适用于动态结构节点")
    runs = WorkflowNodeRun.objects.filter(
        canvas=canvas, node=node, status="completed"
    ).order_by("-sequence", "-created_at", "-id")
    latest = runs.first()
    run = get_object_or_404(runs, pk=run_id) if run_id else latest
    if run:
        schema = (run.execution_context or {}).get("node_schema")
        output = deepcopy(run.normalized_output or {})
        if not schema:
            schema = resolve_execution_schema(user, node, run.input_payload or {})
    else:
        schema = resolve_execution_schema(user, node, {})
        output = deepcopy(node.latest_output or {})
    # Recheck access even when using the immutable definition from a managed run.
    from .node_capabilities import visible_schemas

    if not schema or not visible_schemas(user).filter(pk=schema["id"]).exists():
        raise ValidationError("原结构定义不可访问；未使用其他定义替代")
    live = fingerprint(
        {
            "latest_output": node.latest_output,
            "latest_completed_run": str(latest.pk) if latest else None,
        }
    )
    return node, run, schema, output, live


def _items(schema, output):
    config = schema.get("schema_config") or {}
    output_schema = config.get("output_schema") or {}
    if not isinstance(output_schema, dict):
        raise ValidationError("输出结构配置必须是对象")
    path = output_schema.get("items_path") or output_schema.get("itemsPath")
    if path and (not isinstance(path, str) or not PATH.fullmatch(path)):
        raise ValidationError("items_path 必须是点路径")
    candidates = ([path_value(output, path)] if path else []) + [
        output.get("items"),
        path_value(output, "schema_output.items"),
        output.get("storyboards"),
    ]
    for value in candidates:
        if isinstance(value, list):
            if len(value) > 500 or any(not isinstance(item, dict) for item in value):
                raise ValidationError("展开最多支持 500 个对象数据项")
            return value
    return []


def _template(schema):
    config = schema.get("schema_config") or {}
    if not isinstance(config, dict):
        raise ValidationError("结构配置必须是对象")
    materialization = config.get("materialization") or {}
    if not isinstance(materialization, dict):
        raise ValidationError("展开配置必须是对象")
    mode = materialization.get("mode", "per_item_subgraph")
    if mode not in ("per_item_subgraph", "collection_subgraph"):
        raise ValidationError("不支持的展开模式")
    graph = materialization.get("graph") or {}
    if not isinstance(graph, dict):
        raise ValidationError("子图模板必须是对象")
    nodes, edges = graph.get("nodes"), graph.get("edges", [])
    if (
        not isinstance(nodes, list)
        or not nodes
        or len(nodes) > 100
        or not isinstance(edges, list)
        or len(edges) > 300
    ):
        raise ValidationError("结构定义需要 1 到 100 个节点模板和最多 300 个连线模板")
    if any(not isinstance(row, dict) for row in nodes + edges):
        raise ValidationError("模板节点和连线必须是对象")
    return materialization, mode, nodes, edges


def _merge(old, current, desired, path, protected):
    # Missing live objects/fields are intentional deletions, not absent defaults.
    if current == old or current == desired:
        return MISSING if desired is MISSING else deepcopy(desired)
    if (
        isinstance(old, dict)
        and isinstance(current, dict)
        and isinstance(desired, dict)
    ):
        result = deepcopy(current)
        for key in old.keys() | desired.keys():
            value = _merge(
                old.get(key, MISSING),
                current.get(key, MISSING),
                desired.get(key, MISSING),
                path + "/" + key,
                protected,
            )
            if value is MISSING:
                result.pop(key, None)
            else:
                result[key] = value
        return result
    if current is not MISSING:
        protected.add(path)
    return MISSING if current is MISSING else deepcopy(current)


def _build(user, canvas, node_id, run_id=None):
    node, run, schema, output, live = _source(user, canvas, node_id, run_id)
    materialization, mode, templates, edge_templates = _template(schema)
    if json_size([schema.get("schema_config"), output]) > 2 * 1024 * 1024:
        raise ValidationError("展开源和模板超过 2 MB，请减少单次数据量")
    items = _items(schema, output)
    if len(templates) * (1 if mode == "collection_subgraph" else len(items)) > 1500:
        raise ValidationError("展开节点数量超过单次限制")
    warnings, protected = set(), set()
    item_path = materialization.get("item_key_path") or (
        "id" if items and all("id" in i for i in items) else None
    )
    if item_path and (not isinstance(item_path, str) or not PATH.fullmatch(item_path)):
        raise ValidationError("item_key_path 必须是相对数据项的点路径")
    keys = [
        path_value(item, item_path) if item_path else i for i, item in enumerate(items)
    ]
    if any(type(key) not in (str, int) or key == "" for key in keys) or len(
        {str(key) for key in keys}
    ) != len(keys):
        raise ValidationError("数据项稳定键必须存在、非空且唯一")
    if not item_path and mode != "collection_subgraph":
        warnings.add(
            "index_identity:数据项没有稳定键，按索引识别；重排可能改变对应关系"
        )
    document = document_for(canvas)
    original = deepcopy(document)
    previous = (
        WorkflowStateChange.objects.filter(
            canvas=canvas, kind="graph", result__expansion_state__node_id=str(node.pk)
        )
        .order_by("-revision")
        .first()
    )
    baseline = (
        (previous.result.get("expansion_state") or {}).get(
            "generated_document", {"nodes": [], "edges": []}
        )
        if previous
        else {"nodes": [], "edges": []}
    )
    if mode == "per_item_subgraph" and not items and not previous:
        raise ValidationError("该结构执行结果没有可展开数据项；未从浏览器缓存编造结果")
    instances_count = 1 if mode == "collection_subgraph" else len(items)
    if len(edge_templates) * instances_count > 2000:
        raise ValidationError("展开连线数超过单次限制")
    generated_bytes = 0
    desired = {"nodes": [], "edges": []}
    aliases = set()
    entries = []
    for index, template in enumerate(templates):
        if set(template) & FACTS:
            raise ValidationError("模板不能声明运行状态或生成事实")
        key = str(
            template.get("template_node_id")
            or template.get("id")
            or template.get("node_key")
            or template.get("key")
            or f"template_{index}"
        )
        refs = [
            str(template[field])
            for field in ("template_node_id", "id", "node_key", "key")
            if template.get(field)
        ] + [f"template_{index}"]
        if set(refs) & aliases or set(refs).intersection(("parent", "$parent")):
            raise ValidationError("模板节点引用重复或使用保留名称")
        aliases.update(refs)
        kind = FLOW.get(
            canonical_type(
                template.get("type") or template.get("node_type") or "custom"
            ),
            template.get("type") or template.get("node_type") or "custom",
        )
        if kind not in SIZES:
            raise ValidationError("模板节点类型不受支持")
        if (
            template.get("type")
            and template.get("node_type")
            and canonical_type(template["type"])
            != canonical_type(template["node_type"])
        ):
            raise ValidationError("模板 type 与 node_type 不一致")
        default_w, default_h = SIZES[kind]
        style = template.get("style") or {}
        pos = template.get("position") or {}
        if not isinstance(style, dict) or not isinstance(pos, dict):
            raise ValidationError("模板 position/style 必须是对象")
        x = number(
            pos.get("x", template.get("x", template.get("position_x"))),
            (index % 2) * (default_w + 72),
        )
        y = number(
            pos.get("y", template.get("y", template.get("position_y"))),
            (index // 2) * (default_h + 80),
        )
        w = number(style.get("width", template.get("width")), default_w)
        h = number(style.get("height", template.get("height")), default_h)
        entries.append((key, refs, kind, x, y, w, h, template))
    min_x, min_y = min(e[3] for e in entries), min(e[4] for e in entries)
    height = max(e[4] + e[6] for e in entries) - min_y
    instances = (
        [(0, "$collection", None)]
        if mode == "collection_subgraph"
        else [(i, str(keys[i]), item) for i, item in enumerate(items)]
    )
    legacy_ids = set()
    for i, item_key, item in instances:
        context = {
            "item": item or {},
            "items": items,
            "parent": {
                "id": str(node.pk),
                "title": node.title,
                "node_key": node.node_key,
                **output,
            },
            "output": output,
            "index": i + 1,
            "zero_index": i,
            "schema": schema,
            "node_run": {"id": str(run.pk) if run else None},
            "node": {"id": str(node.pk), "label": node.title, "type": "dynamicSchema"},
        }
        refs = {"parent": str(node.pk), "$parent": str(node.pk)}
        for key, template_refs, kind, x, y, w, h, template in entries:
            identity = str(
                uuid.uuid5(
                    NAMESPACE,
                    json.dumps(
                        [str(canvas.pk), str(node.pk), schema["id"], item_key, key]
                    ),
                )
            )
            # Adopt recognizable old browser children without deleting or overwriting them.
            legacy = [
                row
                for row in document["nodes"]
                if (
                    row["config_data"].get("schemaParentNodeId") == str(node.pk)
                    and row["config_data"].get("schemaTemplateNodeId") == key
                    and row["config_data"].get("schemaInstanceIndex") == i
                    and str(row["config_data"].get("schemaId")) == schema["id"]
                )
            ]
            if not previous and legacy:
                if len(legacy) != 1:
                    raise StateConflict(
                        "旧子节点对应关系不唯一，请先核对；没有删除旧内容"
                    )
                identity = legacy[0]["id"]
                legacy_ids.add(identity)
                warnings.add(
                    "legacy_children_adopted:旧子节点按元数据识别，保留全部当前内容"
                )
            if previous:
                old = next(
                    (
                        row
                        for row in baseline["nodes"]
                        if row["config_data"].get("schemaExpansionKey")
                        == [item_key, key]
                    ),
                    None,
                )
                if old:
                    identity = old["id"]
            mapping = template.get(
                "data_mapping",
                template.get(
                    "dataMapping", template.get("data", template.get("config_data", {}))
                ),
            )
            if not isinstance(mapping, dict) or set(mapping) & FACTS:
                raise ValidationError(
                    "data_mapping 必须是可编辑字段对象，不能写运行事实"
                )
            data = render(mapping, context, warnings)
            label = data.get("label") or render(
                template.get(
                    "label", template.get("title", f"{node.title} {i+1}-{key}")
                ),
                context,
                warnings,
            )
            data.update(
                type=kind,
                label=label,
                nodeKey="expanded:" + identity,
                isGenerating=False,
                schemaParentNodeId=str(node.pk),
                schemaId=schema["id"],
                schemaName=schema["name"],
                schemaTemplateNodeId=key,
                schemaInstanceIndex=i,
                schemaExpansionKey=[item_key, key],
                itemPayload=item,
                parentId="",
                extent="",
                style={"width": w, "height": h},
            )
            row = {
                "id": identity,
                "node_key": "expanded:" + identity,
                "node_type": canonical_type(
                    template.get("node_type") or template.get("type") or "custom"
                ),
                "title": label,
                "position_x": node.position_x + node.width + 48 + x - min_x,
                "position_y": node.position_y + i * (height + 96) + y - min_y,
                "width": w,
                "height": h,
                "config_data": data,
                "input_mapping": render(
                    template.get("input_mapping", {}), context, warnings
                ),
                "output_schema": render(
                    template.get("output_schema", {}), context, warnings
                ),
                "is_enabled": template.get("is_enabled", True),
            }
            generated_bytes += json_size(row)
            if generated_bytes > 2 * 1024 * 1024:
                raise ValidationError("展开候选超过 2 MB，请减少单次数据量")
            desired["nodes"].append(row)
            for ref in template_refs:
                refs[ref] = identity
                refs[str(render(ref, context, warnings))] = identity
        edge_keys = set()
        for index, template in enumerate(edge_templates):
            source = template.get(
                "source_node",
                template.get("source", template.get("source_template_node_id", "")),
            )
            target = template.get(
                "target_node",
                template.get("target", template.get("target_template_node_id", "")),
            )
            source, target = str(render(source, context, warnings)), str(
                render(target, context, warnings)
            )
            if source not in refs or target not in refs:
                raise ValidationError("模板连线引用不存在的节点；没有静默忽略")
            key = str(
                template.get("id")
                or template.get("edge_key")
                or template.get("key")
                or f"edge_{index}"
            )
            if key in edge_keys:
                raise ValidationError("模板连线标识重复")
            edge_keys.add(key)
            identity = str(
                uuid.uuid5(
                    NAMESPACE,
                    json.dumps(
                        [
                            str(canvas.pk),
                            str(node.pk),
                            schema["id"],
                            item_key,
                            "edge",
                            key,
                        ]
                    ),
                )
            )
            source_handle = (
                template.get("sourceHandle", template.get("source_handle", "")) or ""
            )
            target_handle = (
                template.get("targetHandle", template.get("target_handle", "")) or ""
            )
            if previous:
                old_edge = next(
                    (
                        row
                        for row in baseline["edges"]
                        if row["metadata"].get("schemaExpansionKey") == [item_key, key]
                    ),
                    None,
                )
                if old_edge:
                    identity = old_edge["id"]
            else:
                legacy_edges = [
                    row
                    for row in document["edges"]
                    if row["source_node"] == refs[source]
                    and row["target_node"] == refs[target]
                    and row["source_handle"] == source_handle
                    and row["target_handle"] == target_handle
                    and row["metadata"].get("relationType") == "schema_materialized"
                    and str(row["metadata"].get("schemaId")) == schema["id"]
                ]
                if len(legacy_edges) > 1:
                    raise StateConflict("旧展开连线对应不唯一，请先核对")
                if legacy_edges:
                    identity = legacy_edges[0]["id"]
                    legacy_ids.add(identity)
            edge_row = {
                "id": identity,
                "edge_key": "expanded:" + identity,
                "source_node": refs[source],
                "target_node": refs[target],
                "source_handle": template.get(
                    "sourceHandle", template.get("source_handle", "")
                )
                or "",
                "target_handle": template.get(
                    "targetHandle", template.get("target_handle", "")
                )
                or "",
                "metadata": {
                    **render(template.get("metadata", {}), context, warnings),
                    "relationType": "schema_materialized",
                    "schemaId": schema["id"],
                    "schemaExpansionKey": [item_key, key],
                },
                "is_enabled": template.get("is_enabled", True),
            }
            generated_bytes += json_size(edge_row)
            if generated_bytes > 2 * 1024 * 1024:
                raise ValidationError("展开候选超过 2 MB，请减少单次数据量")
            desired["edges"].append(edge_row)
    if not previous:
        unrecognized = [
            r
            for r in document["nodes"]
            if r["config_data"].get("schemaParentNodeId") == str(node.pk)
            and r["id"] not in legacy_ids
        ]
        if unrecognized:
            raise StateConflict(
                "存在无法可靠对应的旧展开节点，请先核对；没有删除或重复创建"
            )
    baseline_ids = {r["id"] for r in baseline["nodes"]}
    desired_ids = {r["id"] for r in desired["nodes"]}
    owned_edge_ids = {r["id"] for r in baseline["edges"]}
    # A node with real output/history is a retained result, even if its editable
    # fields still equal the template. Expansion must not erase generated work.
    externally_referenced = set(
        str(value)
        for value in WorkflowNodeRun.objects.filter(
            canvas=canvas, node_id__in=baseline_ids
        ).values_list("node_id", flat=True)
    )
    externally_referenced.update(
        str(row.pk)
        for row in canvas.nodes.filter(pk__in=baseline_ids)
        if row.latest_output
    )

    for edge in document["edges"]:
        if edge["id"] not in owned_edge_ids:
            externally_referenced.update((edge["source_node"], edge["target_node"]))
    for row in document["nodes"]:
        if row["id"] not in baseline_ids:
            externally_referenced.update(
                str(row["config_data"].get(k, ""))
                for k in ("parentId", "schemaParentNodeId")
            )
    for kind in ("nodes", "edges"):
        old = {r["id"]: r for r in baseline[kind]}
        current = {r["id"]: r for r in document[kind]}
        wanted = {r["id"]: r for r in desired[kind]}
        for identity, row in wanted.items():
            if identity in legacy_ids:
                protected.add(kind + "/" + identity + "/legacy")
                continue
            if identity in old:
                value = _merge(
                    old[identity],
                    current.get(identity, MISSING),
                    row,
                    kind + "/" + identity,
                    protected,
                )
                if value is not MISSING:
                    current[identity] = value
                else:
                    protected.add(kind + "/" + identity + "/deleted")
            elif identity in current:
                raise StateConflict("展开稳定 ID 与非托管对象冲突；未覆盖")
            else:
                current[identity] = row
        for identity in old.keys() - wanted.keys():
            if identity in current:
                if current[identity] == old[identity] and (
                    kind != "nodes" or identity not in externally_referenced
                ):
                    del current[identity]
                else:
                    protected.add(kind + "/" + identity + "/retained")
        document[kind] = list(current.values())
    # A manually deleted child also suppresses generated edges touching it.
    live_ids = {r["id"] for r in document["nodes"]}
    document["edges"] = [
        r
        for r in document["edges"]
        if r["source_node"] in live_ids and r["target_node"] in live_ids
    ]
    prepare_graph(canvas, {"schema_version": 1, "document": document})
    changes = {}
    for kind in ("nodes", "edges"):
        before, after = ({r["id"]: r for r in d[kind]} for d in (original, document))
        changes[kind] = {
            "created": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "updated": sorted(
                k for k in before.keys() & after.keys() if before[k] != after[k]
            ),
        }
    before_nodes = {row["id"]: row for row in original["nodes"]}
    after_nodes = {row["id"]: row for row in document["nodes"]}
    node_changes = []
    for operation in ("created", "updated", "removed"):
        for identity in changes["nodes"][operation]:
            row = after_nodes.get(identity, before_nodes.get(identity))
            config = row["config_data"]
            text = config.get("text") or config.get("prompt") or ""
            node_changes.append(
                {
                    "id": identity,
                    "operation": operation,
                    "title": row["title"],
                    "summary": text[:160] if isinstance(text, str) else "",
                }
            )
    ref = {
        "node_id": str(node.pk),
        "run_id": str(run.pk) if run else None,
        "schema_fingerprint": schema["version"],
        "output_fingerprint": fingerprint(output),
    }
    ref["plan_fingerprint"] = fingerprint(
        {
            "reference": ref,
            "document": document,
            "base_revision": canvas.edit_revision,
            "source_live": live,
        }
    )
    return {
        "source": {
            "schema_name": schema["name"],
            "frozen_definition": bool(
                run and (run.execution_context or {}).get("node_schema")
            ),
        },
        "canvas_id": str(canvas.pk),
        "schema_version": 1,
        "base_revision": canvas.edit_revision,
        "document": document,
        "expansion": ref,
        "changes": changes,
        "node_changes": node_changes,
        "protected_fields": sorted(protected),
        "warnings": sorted(warnings),
        "identity_strategy": (
            "collection" if mode == "collection_subgraph" else item_path or "index"
        ),
        "requires_baseline": bool(legacy_ids and not previous),
        "generated_document": desired,
    }


def preview_expansion(user, canvas_id, node_id, payload):
    if not isinstance(payload, dict) or set(payload) - {
        "schema_version",
        "base_revision",
        "run_id",
    }:
        raise ValidationError("展开预览只接受 schema_version/base_revision/run_id")
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValidationError("不支持的展开契约版本")
    owned_canvas(user, canvas_id)
    with transaction.atomic():
        canvas = get_object_or_404(
            WorkflowCanvas.objects.select_for_update(),
            pk=canvas_id,
            project__user=user,
            created_by=user,
        )
        check_revision(canvas, payload.get("base_revision"))
        if not canvas.state_revision_enforced:
            raise ValidationError("请先准备画布版本保护")
        result = _build(user, canvas, node_id, payload.get("run_id"))
        result.pop("generated_document")
        return result


def validate_expansion_commit(user, canvas, payload):
    reference = payload.get("expansion")
    if not isinstance(reference, dict) or set(reference) != {
        "node_id",
        "run_id",
        "schema_fingerprint",
        "output_fingerprint",
        "plan_fingerprint",
    }:
        raise ValidationError("展开提交需要完整预览引用")
    result = _build(user, canvas, reference["node_id"], reference["run_id"])
    if (
        reference != result["expansion"]
        or payload.get("document") != result["document"]
    ):
        raise StateConflict("展开来源、模板或候选已变化，请重新预览；未覆盖")
    return {
        "node_id": reference["node_id"],
        "run_id": reference["run_id"],
        "schema_fingerprint": reference["schema_fingerprint"],
        "output_fingerprint": reference["output_fingerprint"],
        "generated_document": result["generated_document"],
        "protected_fields": result["protected_fields"],
    }
