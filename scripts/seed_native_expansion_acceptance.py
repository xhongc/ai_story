import os
import json
import pathlib
import uuid

if os.environ.get("ACCEPTANCE_ALLOW_WRITES") != "1":
    raise SystemExit("Requires ACCEPTANCE_ALLOW_WRITES=1 and an isolated database")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "acceptance_settings")
import django

django.setup()
from django.contrib.auth import get_user_model
from apps.workflows.models import (
    WorkflowCanvas,
    WorkflowNode,
    WorkflowNodeSchema,
    WorkflowNodeRun,
)
from apps.workflows.node_capabilities import schema_snapshot

root = pathlib.Path(os.environ["ACCEPTANCE_ROOT"])
from django.conf import settings

if settings.DATABASES["default"][
    "ENGINE"
] != "django.db.backends.sqlite3" or not pathlib.Path(
    settings.DATABASES["default"]["NAME"]
).resolve().is_relative_to(
    root.resolve()
):
    raise SystemExit(
        "Seed is restricted to an isolated SQLite database inside ACCEPTANCE_ROOT"
    )
original = json.loads((root / "private/fixture.json").read_text())
user = get_user_model().objects.get(pk=original["user_id"])
schema = WorkflowNodeSchema.objects.create(
    key="shared-expansion-" + uuid.uuid4().hex[:8],
    name="共享展开验收模板",
    created_by=user,
    schema_config={
        "output_schema": {"items_path": "items"},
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
                        },
                    },
                    {
                        "template_node_id": "image",
                        "type": "image",
                        "position": {"x": 480, "y": 0},
                        "data_mapping": {
                            "prompt": "{{ item.text }}",
                            "label": "图片提示词 {{ item.id }}",
                        },
                    },
                ],
                "edges": [
                    {"id": "parent", "source": "$parent", "target": "text"},
                    {"id": "image", "source": "text", "target": "image"},
                ],
            },
        },
    },
)
canvas = WorkflowCanvas.objects.create(
    project_id=original["project_id"],
    created_by=user,
    name="动态结构共享展开验收",
    state_revision_enforced=True,
)
output = {
    "items": [
        {"id": "shot-a", "title": "分镜甲", "text": "雨中小猫"},
        {"id": "shot-b", "title": "分镜乙", "text": "阳光门廊"},
    ],
    "schema_output": {
        "items": [
            {"id": "shot-a", "title": "分镜甲", "text": "雨中小猫"},
            {"id": "shot-b", "title": "分镜乙", "text": "阳光门廊"},
        ]
    },
    "node_schema_key": schema.key,
}
node = WorkflowNode.objects.create(
    canvas=canvas,
    node_key="structure",
    node_type="dynamic_schema",
    title="结构结果",
    width=420,
    height=280,
    position_x=0,
    position_y=0,
    status="completed",
    latest_output=output,
    config_data={
        "type": "dynamicSchema",
        "schemaId": str(schema.pk),
        "nodeSchemaKey": schema.key,
        "node_schema_key": schema.key,
        "schemaName": schema.name,
        "model": original["provider_id"],
        "text": "合成验收结构结果，不调用模型",
    },
)
WorkflowNodeRun.objects.create(
    canvas=canvas,
    node=node,
    node_key="structure",
    node_type="dynamic_schema",
    status="completed",
    sequence=1,
    normalized_output=output,
    execution_context={
        "schema_version": 1,
        "contract_version": "synthetic-acceptance",
        "node_schema": schema_snapshot(schema),
        "provider": None,
    },
)
f = {
    **original,
    "canvas_id": str(canvas.pk),
    "node_id": str(node.pk),
    "schema_id": str(schema.pk),
}
(root / "private/expansion-fixture.json").write_text(json.dumps(f))
(root / "private/expansion-fixture.json").chmod(0o600)
print(
    "Created isolated synthetic completed structure result and template; no model called"
)
