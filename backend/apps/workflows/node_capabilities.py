"""Versioned, credential-free node contracts shared by HTTP, tools and execution."""

from copy import deepcopy

from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from .models import WorkflowNode, WorkflowNodeSchema
from .state_service import fingerprint, owned_canvas

ALIASES = {
    "text": "rewrite",
    "image": "image_generation",
    "video": "video_generation",
    "dynamicSchema": "dynamic_schema",
    "assetExtraction": "asset_extraction",
}
EXECUTABLE_TYPES = {
    "rewrite",
    "image_generation",
    "video_generation",
    "dynamic_schema",
    "storyboard",
    "asset_extraction",
    "audio",
}
INPUT_FIELDS = {
    "rewrite": "original_text instruction upstream_text upstream_image_urls upstream_video_urls multiplier temperature",
    "image_generation": "prompt text negative_prompt operation source_image_url source_images image images image_url mask mask_image mode edit_mode force_edit provider_type aspectRatio aspect_ratio ratio resolution scale sample_count n width height size seed strength grid_rows grid_cols batch_parent_node_id batch_parent_node_key batch_index batch_total",
    "video_generation": "prompt text image image_url image_urls images source_images image_base64 image_base64s image_mime_type aspectRatio aspect_ratio ratio resolution duration duration_seconds sample_count n seed negative_prompt generate_audio camera_movement_description cameraMovementDescription content use_context_ir skill_id mute_audio aigc_watermark",
    "dynamic_schema": "raw_text text node_text upstream_text source_text original_text max_tokens temperature top_p",
    "storyboard": "raw_text text original_text max_tokens temperature top_p prompt_template_id",
    "asset_extraction": "raw_text text source_text original_text source_type max_tokens temperature top_p prompt_template_id",
    "audio": "audio_url audioUrl audio_duration audioDuration prompt source_text text",
}
COMMON_FIELDS = {"model", "node_schema_key", "schema_key"}
STRING_FIELDS = {
    "model",
    "prompt",
    "text",
    "raw_text",
    "original_text",
    "instruction",
    "source_text",
    "node_schema_key",
    "schema_key",
    "upstream_text",
    "node_text",
    "negative_prompt",
    "source_image_url",
    "image_url",
    "image_base64",
    "image_mime_type",
    "audio_url",
    "audioUrl",
    "aspectRatio",
    "aspect_ratio",
    "ratio",
    "resolution",
    "scale",
    "mode",
    "edit_mode",
    "provider_type",
    "operation",
    "cameraMovementDescription",
    "camera_movement_description",
    "prompt_template_id",
    "source_type",
}
NUMBER_FIELDS = {
    "temperature",
    "top_p",
    "strength",
    "duration_seconds",
    "sample_count",
    "n",
    "width",
    "height",
    "grid_rows",
    "grid_cols",
    "max_tokens",
}
INTEGER_FIELDS = {
    "duration_seconds",
    "sample_count",
    "n",
    "width",
    "height",
    "grid_rows",
    "grid_cols",
    "max_tokens",
}
BOOLEAN_FIELDS = {
    "force_edit",
    "generate_audio",
    "mute_audio",
    "aigc_watermark",
    "use_context_ir",
}
LIST_FIELDS = {
    "upstream_image_urls",
    "upstream_video_urls",
    "image_urls",
    "image_base64s",
}
MEDIA_FIELDS = {"image", "images", "source_images"}
STRING_FIELDS.update(
    {
        "multiplier",
        "size",
        "mask",
        "mask_image",
        "skill_id",
        "batch_parent_node_id",
        "batch_parent_node_key",
    }
)
INTEGER_FIELDS.update({"batch_index", "batch_total"})
NUMBER_FIELDS.update({"batch_index", "batch_total"})


def canonical_type(node_type):
    return ALIASES.get(node_type, node_type)


def visible_schemas(user):
    queryset = WorkflowNodeSchema.objects.filter(is_active=True)
    return queryset if user.is_staff else queryset.filter(created_by=user)


def schema_snapshot(schema):
    if schema is None:
        return None
    body = {
        key: deepcopy(getattr(schema, key))
        for key in (
            "key",
            "name",
            "description",
            "system_prompt",
            "schema_config",
            "ui_config",
        )
    }
    body["id"] = str(schema.pk)
    body["version"] = fingerprint(body)
    return body


def resolve_execution_schema(user, node, payload):
    config = node.config_data or {}
    output = node.output_schema or {}
    key = (
        payload.get("node_schema_key")
        or payload.get("schema_key")
        or config.get("node_schema_key")
        or config.get("nodeSchemaKey")
        or config.get("schema_key")
        or output.get("node_schema_key")
        or output.get("schema_key")
    )
    identity = config.get("schemaId") or config.get("schema_id")
    if not key and not identity:
        if canonical_type(node.node_type) == "dynamic_schema":
            raise ValidationError("动态结构节点需要可访问的结构定义")
        return None
    queryset = visible_schemas(user)
    try:
        schema = (
            queryset.filter(key=key).first()
            if key
            else queryset.filter(pk=identity).first()
        )
    except (ValueError, TypeError, DjangoValidationError) as exc:
        raise ValidationError("节点结构定义 ID 无效") from exc
    if schema is None:
        raise ValidationError("节点结构定义不可用或不在当前授权范围")
    return schema_snapshot(schema)


def validate_input(node_type, payload):
    if not isinstance(payload, dict):
        raise ValidationError({"input_payload": "必须是对象"})
    allowed = set(INPUT_FIELDS.get(node_type, "").split()) | COMMON_FIELDS
    if set(payload) - allowed:
        raise ValidationError(
            {
                "input_payload": "包含不支持的字段："
                + ", ".join(sorted(set(payload) - allowed))
            }
        )
    fingerprint(payload)  # Reject non-finite JSON before accepting a command.
    for key, value in payload.items():
        if key in STRING_FIELDS and not isinstance(value, str):
            raise ValidationError({key: "必须是字符串"})
        if key in INTEGER_FIELDS and type(value) is not int:
            raise ValidationError({key: "必须是整数"})
        if key in BOOLEAN_FIELDS and type(value) is not bool:
            raise ValidationError({key: "必须是布尔值"})
        if key in LIST_FIELDS and (
            not isinstance(value, list)
            or any(not isinstance(item, str) for item in value)
        ):
            raise ValidationError({key: "必须是字符串数组"})
        if key in MEDIA_FIELDS and not (
            isinstance(value, str)
            or isinstance(value, list)
            and all(isinstance(item, str) for item in value)
        ):
            raise ValidationError({key: "必须是媒体地址字符串或字符串数组"})
        if key == "seed" and type(value) is not int:
            raise ValidationError({key: "必须是整数"})
        if key in {"duration", "audio_duration", "audioDuration"} and not (
            isinstance(value, str) or type(value) in (int, float)
        ):
            raise ValidationError({key: "必须是秒数或旧格式时长字符串"})
        if key == "content" and not (
            isinstance(value, str)
            or isinstance(value, list)
            and all(isinstance(item, dict) for item in value)
        ):
            raise ValidationError({key: "必须是内容字符串或内容块数组"})
        if key in NUMBER_FIELDS and (type(value) not in (int, float) or value <= 0):
            # Temperature zero is a legitimate deterministic generation setting.
            if key != "temperature" or type(value) not in (int, float) or value < 0:
                raise ValidationError({key: "必须是有效的正数"})


def contract(node_type):
    from apps.models.capabilities import NODE_CAPABILITIES
    node_type = canonical_type(node_type)
    executable = node_type in EXECUTABLE_TYPES
    fields = (
        sorted(set(INPUT_FIELDS.get(node_type, "").split()) | COMMON_FIELDS)
        if executable
        else []
    )
    result = {
        "schema_version": 1,
        "node_type": node_type,
        "executable": executable,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                name: {"type": "string"} if name in STRING_FIELDS else {}
                for name in fields
            },
        },
        "editable_state": [
            "title",
            "position_x",
            "position_y",
            "width",
            "height",
            "config_data",
            "input_mapping",
            "output_schema",
            "is_enabled",
        ],
        "system_facts": [
            "status",
            "latest_output",
            "last_executed_at",
            "execution_context",
        ],
        "execution": {
            "request_id_required_for_safe_retry": True,
            "legacy_missing_key": "server_generated",
            "same_key_same_payload": "return_original_runs",
            "same_key_different_payload": "409",
            "retry_unknown_delivery": "query_original_run",
            "time_unit": "seconds",
            "side_effect": "model_call" if executable else "none",
        },
        "operations": ["execute"] if executable else [],
    }
    result["input_schema"]["properties"].update(
        {
            key: {"type": "number", "exclusiveMinimum": 0}
            for key in fields
            if key in NUMBER_FIELDS
        }
    )
    result["input_schema"]["properties"].update(
        {
            key: {"type": "integer", "minimum": 1}
            for key in fields
            if key in INTEGER_FIELDS
        }
    )
    result["input_schema"]["properties"].update(
        {key: {"type": "boolean"} for key in fields if key in BOOLEAN_FIELDS}
    )
    result["input_schema"]["properties"].update(
        {
            key: {"type": "array", "items": {"type": "string"}}
            for key in fields
            if key in LIST_FIELDS
        }
    )
    result["input_schema"]["properties"].update(
        {
            key: {
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ]
            }
            for key in fields
            if key in MEDIA_FIELDS
        }
    )
    if "temperature" in fields:
        result["input_schema"]["properties"]["temperature"] = {
            "type": "number",
            "minimum": 0,
        }
    for name in fields:
        if name == "seed":
            result["input_schema"]["properties"][name] = {"type": "integer"}
        elif name in {"duration", "audio_duration", "audioDuration"}:
            result["input_schema"]["properties"][name] = {
                "anyOf": [{"type": "number"}, {"type": "string"}],
                "description": "秒数；兼容旧格式如 10s",
            }
        elif name == "content":
            result["input_schema"]["properties"][name] = {
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "object"}},
                ],
                "description": "供应商内容块，执行器还会校验其结构",
            }
    if node_type == "image_generation":
        result["operations"].append("grid_split")
        result["execution"]["grid_split_side_effect"] = "local_image_processing"
    if node_type == "audio":
        result["execution"]["side_effect"] = "existing_audio_passthrough"
        result["limitations"] = ["不支持 TTS 或音乐生成，必须提供已有 audio_url"]
    result["normalized_output_fields"] = {
        "rewrite": ["text", "rewritten_text"],
        "image_generation": ["image_url", "imageUrl", "tiles"],
        "video_generation": ["video_url", "videoUrl"],
        "audio": ["audio_url", "audioUrl", "source"],
        "dynamic_schema": ["text", "parsed_output", "items", "schema_output"],
        "storyboard": ["storyboards", "schema_output"],
        "asset_extraction": ["items", "schema_output"],
    }.get(node_type, [])
    result["rules"] = [
        "执行输入先合并节点已保存配置；模型和结构在接受请求时固定。",
        "只读系统事实不能通过执行输入写入；媒体输出以真实任务回执为准。",
        "上游来自当前授权画布，批次内部使用同一批次已完成结果。",
        "请求接受不等于模型完成，queued 也不等于 broker 已确认接收。",
    ]
    if node_type == "dynamic_schema":
        result['expansion'] = {
            'schema_version': 1, 'preview_tool': 'workflow.preview_node_expansion',
            'commit_tool': 'workflow.commit_canvas_graph',
            'state_capability': 'graph', 'executes_models': False,
            'source': 'completed run snapshot; legacy fallback uses server output and current visible schema',
            'rules': ['Preview returns a full graph candidate and pinned expansion reference.',
                      'Preserve manual edits, stable IDs, external links, and nodes with execution results/history.',
                      'Commit the original candidate and reference with base_revision and a stable request_id.',
                      'No implicit expansion on execution completion; no fabricated generation facts.'],
        }
    result['required_model_capabilities'] = NODE_CAPABILITIES.get(node_type, [])
    result["contract_version"] = fingerprint(result)
    return result


def read_capabilities(user, canvas_id, node_id=None):
    canvas = owned_canvas(user, canvas_id)
    if node_id is None:
        from apps.models.model_catalog import active_model_providers
        from apps.models.capabilities import effective_capabilities
        from core.ai_client.video_capabilities import video_capabilities

        models = [
            {
                "id": str(provider.pk),
                "name": provider.name,
                "model_name": provider.model_name,
                "provider_type": provider.provider_type,
                "capabilities": effective_capabilities(provider),
                "video_limits": (
                    video_capabilities(
                        provider.executor_class or provider.get_default_executor(),
                        provider.model_name,
                    )
                    if provider.provider_type == "image2video"
                    else None
                ),
            }
            for provider in active_model_providers().order_by(
                "provider_type", "name", "pk"
            )
        ]
        return {
            "schema_version": 1,
            "canvas_id": str(canvas.pk),
            "revision": canvas.edit_revision,
            "node_types": [
                contract(kind)
                for kind in sorted(EXECUTABLE_TYPES | {"director", "group", "custom"})
            ],
            "aliases": ALIASES,
            "models": models,
            "node_schemas": [
                schema_snapshot(schema)
                for schema in visible_schemas(user).order_by("key")
            ],
        }
    node = get_object_or_404(WorkflowNode, pk=node_id, canvas=canvas)
    errors = []
    try:
        schema = resolve_execution_schema(user, node, {})
    except ValidationError as exc:
        schema = None
        errors = exc.detail
    return {
        "schema_version": 1,
        "canvas_id": str(canvas.pk),
        "revision": canvas.edit_revision,
        "node_id": str(node.pk),
        "contract": contract(node.node_type),
        "node_schema": schema,
        "configuration_errors": errors,
    }
