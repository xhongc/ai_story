"""Real MCP -> DB -> Redis broker -> real Celery -> saved result, no model mock."""

import pathlib
import json
import os
import uuid
import time
import wave
import struct
import math

import requests

if os.environ.get("ACCEPTANCE_ALLOW_WRITES") != "1":
    raise SystemExit("Requires ACCEPTANCE_ALLOW_WRITES=1 and an isolated test stack")
root = pathlib.Path(os.environ["ACCEPTANCE_ROOT"])
f = json.loads((root / "private/fixture.json").read_text())
s = requests.Session()
s.headers["Authorization"] = "Bearer " + f["tokens"]["access"]
base = "http://127.0.0.1:8010"
checks = []
# Separate canvas keeps browser draft/conflict acceptance independent.
r = s.post(
    base + "/api/v1/workflows/canvases/",
    json={"project": f["project_id"], "name": "真实队列音频验收"},
)
r.raise_for_status()
audio_canvas = r.json()["id"]
s.post(
    base + f"/api/v1/workflows/canvases/{audio_canvas}/state/prepare/",
    json={"base_revision": 0},
).raise_for_status()
media = root / "media"
media.mkdir(exist_ok=True)
with wave.open(str(media / "acceptance.wav"), "w") as out:
    out.setparams((1, 2, 8000, 8000, "NONE", "not compressed"))
    out.writeframes(
        b"".join(
            struct.pack("<h", round(math.sin(i * 2 * math.pi * 440 / 8000) * 2000))
            for i in range(8000)
        )
    )
url = base + "/media/acceptance.wav"
assert s.get(url).status_code == 200
node_id = str(uuid.uuid4())
state = s.get(base + f"/api/v1/workflows/canvases/{audio_canvas}/state/graph/").json()
state["document"]["nodes"] = [
    {
        "id": node_id,
        "node_key": "existing-audio",
        "node_type": "audio",
        "title": "真实已有音频",
        "position_x": 0,
        "position_y": 0,
        "width": 320,
        "height": 240,
        "config_data": {"type": "audio", "audio_url": url, "audio_duration": "1s"},
        "input_mapping": {},
        "output_schema": {},
        "is_enabled": True,
    }
]
r = s.put(
    base + f"/api/v1/workflows/canvases/{audio_canvas}/state/graph/",
    json={
        "schema_version": 1,
        "base_revision": 0,
        "request_id": "audio-fixture",
        "document": state["document"],
    },
)
r.raise_for_status()
revision = r.json()["revision"]
# Issue a message-scoped authorization using the real HTTP message endpoint.
scope = "linknow:acceptance:audio"
ui = {
    "app": "linknow",
    "scene": "canvas_creation",
    "canvas_id": audio_canvas,
    "project_id": f["project_id"],
}
s.post(
    base + "/api/v1/agent/session/init/",
    json={
        "scope_key": scope,
        "route_name": "LinknowAgent",
        "ui_context": ui,
        "selected_model_provider_id": f["provider_id"],
    },
).raise_for_status()
r = s.post(
    base + f"/api/v1/agent/session/{scope}/message/",
    json={
        "text": "验收已有音频直通，不调用生成模型",
        "ui_context": ui,
        "selected_model_provider_id": f["provider_id"],
        "node_execution_authorization": {"node_ids": [node_id]},
    },
)
r.raise_for_status()
run_id = r.json()["stream_token"]
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "acceptance_settings")
django.setup()
from django.contrib.auth import get_user_model
from apps.workflows.state_auth import issue_token, revoke
from apps.workflows.models import (
    WorkflowExecutionRequest,
    WorkflowNodeDispatch,
    WorkflowNodeRun,
)

user = get_user_model().objects.get(pk=f["user_id"])
token = issue_token(user, audio_canvas, scope, run_id)
secret = json.loads((root / "private/secrets.json").read_text())
mcp = requests.Session()
mcp.headers["Authorization"] = "Bearer " + secret["mcp"]


def call(name, **args):
    r = mcp.post(
        base + "/mcp/",
        json={
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {
                "name": "workflow." + name,
                "arguments": {"state_token": token, **args},
            },
        },
    )
    r.raise_for_status()
    d = r.json()
    if "error" in d:
        return d
    text = "".join(c.get("text", "") for c in d["result"]["content"])
    return json.loads(text)


request_id = "real-audio-" + uuid.uuid4().hex
args = {
    "schema_version": 1,
    "base_revision": revision,
    "request_id": request_id,
    "nodes": [{"node_id": node_id}],
}
accepted = call("execute_nodes", **args)
assert accepted.get("status") == "accepted", accepted
checks.append("Real HTTP MCP accepts explicitly authorized node")
receipt = call("execute_nodes", **args)
assert receipt["replayed"] and receipt["runs"][0]["id"] == accepted["runs"][0]["id"]
checks.append("Duplicate MCP request returns original run")
t0 = time.monotonic()
run = None
while time.monotonic() - t0 < 25:
    result = call("read_execution_request", request_id=request_id)
    run = result["runs"][0]
    if run["status"] in ["completed", "failed", "cancelled", "blocked"]:
        break
    time.sleep(0.25)
assert run["status"] == "completed", {
    "status": run["status"],
    "error": run.get("error_message"),
}
assert run["normalized_output"]["source"] == "uploaded-audio"
assert run["normalized_output"]["audio_url"] == url
checks.append(
    "Actual Celery worker consumes Redis task and saves completed uploaded-audio result"
)
assert WorkflowExecutionRequest.objects.filter(canvas_id=audio_canvas).count() == 1
assert WorkflowNodeRun.objects.filter(canvas_id=audio_canvas).count() == 1
assert WorkflowNodeDispatch.objects.get(node_run_id=run["id"]).status == "sent"
checks.append("One durable request, one task, sent dispatch")
denied = call("execute_nodes", **{**args, "request_id": "second-" + request_id})
assert "error" in denied
checks.append("New key cannot exceed one execution per node")
revoke(user.pk, scope, run_id)
assert "error" in call("execute_nodes", **args)
checks.append("Revoked authorization cannot replay execution")
(root / "private/audio-fixture.json").write_text(
    json.dumps(
        {
            "canvas_id": audio_canvas,
            "node_id": node_id,
            "request_id": request_id,
            "run_id": run["id"],
        }
    )
)
(root / "private/audio-fixture.json").chmod(0o600)
(root / "artifacts/real-queue-checks.json").write_text(
    json.dumps(
        {
            "passed": True,
            "checks": checks,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
            "status": run["status"],
            "source": run["normalized_output"]["source"],
            "model_calls": 0,
            "autonomous_model": False,
        },
        indent=2,
    )
)
print(
    json.dumps({"passed": True, "checks": checks, "model_calls": 0}, ensure_ascii=False)
)
