"""Acceptance driver: real HTTP MCP, not an autonomous model replacement."""

import os
import json
import sys
import pathlib
import requests

if os.environ.get("ACCEPTANCE_ALLOW_WRITES") != "1":
    raise SystemExit("Requires ACCEPTANCE_ALLOW_WRITES=1 and an isolated test stack")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "acceptance_settings")
import django

django.setup()
from django.contrib.auth import get_user_model
from apps.workflows.state_auth import issue_token, revoke

root = pathlib.Path(os.environ["ACCEPTANCE_ROOT"])
f = json.loads((root / "private/fixture.json").read_text())
secret = json.loads((root / "private/secrets.json").read_text())
command = json.load(sys.stdin)
action = command.pop("action")
user = get_user_model().objects.get(pk=f["user_id"])
state_file = root / "private/mcp-grant.json"
if action == "start":
    scope = "linknow:acceptance:browser"
    s = requests.Session()
    s.headers["Authorization"] = "Bearer " + f["tokens"]["access"]
    ui = {
        "app": "linknow",
        "scene": "canvas_creation",
        "canvas_id": f["canvas_id"],
        "project_id": f["project_id"],
    }
    s.post(
        "http://127.0.0.1:8010/api/v1/agent/session/init/",
        json={
            "scope_key": scope,
            "route_name": "LinknowAgent",
            "ui_context": ui,
            "selected_model_provider_id": f["provider_id"],
        },
    ).raise_for_status()
    body = {
        "text": "验收驱动的受控 MCP 调用，不启动模型推理。",
        "route_name": "LinknowAgent",
        "ui_context": ui,
        "selected_model_provider_id": f["provider_id"],
    }
    if command.get("node_ids"):
        body["node_execution_authorization"] = {"node_ids": command["node_ids"]}
    r = s.post(
        "http://127.0.0.1:8010/api/v1/agent/session/" + scope + "/message/", json=body
    )
    r.raise_for_status()
    run = r.json()["stream_token"]
    token = issue_token(user, f["canvas_id"], scope, run)
    assert token
    state_file.write_text(json.dumps({"token": token, "scope": scope, "run": run}))
    state_file.chmod(0o600)
    print(json.dumps({"issued": True, "execution": bool(command.get("node_ids"))}))
elif action == "call":
    token = json.loads(state_file.read_text())["token"]
    r = requests.post(
        "http://127.0.0.1:8010/mcp/",
        headers={"Authorization": "Bearer " + secret["mcp"]},
        json={
            "jsonrpc": "2.0",
            "id": "acceptance",
            "method": "tools/call",
            "params": {
                "name": command["name"],
                "arguments": {"state_token": token, **command.get("arguments", {})},
            },
        },
        timeout=30,
    )
    r.raise_for_status()
    d = r.json()
    if "error" in d:
        print(json.dumps({"error": d["error"]}, ensure_ascii=False))
    else:
        result = d["result"]
        content = result.get("content", [])
        text = "".join(x.get("text", "") for x in content)
        try:
            result = json.loads(text)
        except ValueError:
            result = {"raw": text}
        print(json.dumps(result, ensure_ascii=False))
elif action == "revoke":
    state = json.loads(state_file.read_text())
    revoke(user.pk, state["scope"], state["run"])
    print('{"revoked":true}')
