from unittest.mock import patch

from django.core import signing
from rest_framework.test import APITestCase

from apps.mcp.registry import call_tool, list_tools
from apps.mcp.errors import MCPToolError
from apps.workflows import state_auth
from apps.workflows.tests import test_director_state as fixtures


class ProductionStatusTests(APITestCase):
    setUp = fixtures.DirectorStateTests.setUp

    def token(self):
        state_auth.activate(self.user.pk, "production", "run")
        with patch(
            "apps.agent.services.session_manager.AgentSessionManager.get_stream_payload",
            return_value={
                "user_id": self.user.pk,
                "scope_key": "production",
                "ui_context": {"canvas_id": str(self.canvas.pk)},
            },
        ):
            return state_auth.issue_token(
                self.user, self.canvas.pk, "production", "run"
            )

    def test_public_tool_reads_shared_service_and_cannot_choose_another_canvas(self):
        token = self.token()
        result = call_tool("workflow.read_production_status", {"state_token": token})
        self.assertEqual(result["brief"]["revision"], 0)
        with self.assertRaises(MCPToolError):
            call_tool(
                "workflow.read_production_status",
                {"state_token": token, "canvas_id": "other"},
            )
        names = {row["name"] for row in list_tools()}
        self.assertIn("workflow.read_production_status", names)
        self.assertNotIn("workflow.approve_production", names)
        self.assertNotIn("workflow.accept_delivery", names)

    def test_old_tokens_do_not_gain_new_read_capability_and_revoked_tokens_fail(self):
        token = self.token()
        claims = signing.loads(token, salt=state_auth.SALT)
        claims["capabilities"].remove("production_read")
        old = signing.dumps(claims, salt=state_auth.SALT)
        with self.assertRaises(MCPToolError):
            call_tool("workflow.read_production_status", {"state_token": old})
        state_auth.revoke(self.user.pk, "production", "run")
        with self.assertRaises(MCPToolError):
            call_tool("workflow.read_production_status", {"state_token": token})
