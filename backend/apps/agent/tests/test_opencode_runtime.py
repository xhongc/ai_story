from unittest.mock import Mock

import requests
from django.test import SimpleTestCase

from apps.agent.services.gateway import AgentGateway
from apps.agent.services.opencode_runtime import AgentRuntimeError, OpenCodeRuntime


class RuntimeProtocolDetectionTests(SimpleTestCase):
    def runtime(self, status, content_type='application/json'):
        response = requests.Response()
        response.status_code = status
        response.headers['Content-Type'] = content_type
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.get.return_value = response
        return OpenCodeRuntime('http://agent', lambda: client), client

    def test_authentication_failure_never_creates_legacy_session(self):
        for status in (401, 403):
            with self.subTest(status=status):
                runtime, client = self.runtime(status)
                gateway = AgentGateway()
                gateway._http_runtime = runtime
                with self.assertRaisesMessage(AgentRuntimeError, '认证失败'):
                    gateway.ensure_remote_session(session={})
                client.post.assert_not_called()
                self.assertIsNone(gateway._v2)

    def test_server_failures_do_not_select_legacy_protocol(self):
        for status in (429, 500, 502, 503):
            with self.subTest(status=status):
                runtime, _ = self.runtime(status)
                with self.assertRaises(requests.HTTPError):
                    runtime.supports_v2()

    def test_missing_endpoint_preserves_legacy_compatibility(self):
        for status in (404, 405):
            with self.subTest(status=status):
                runtime, _ = self.runtime(status)
                self.assertFalse(runtime.supports_v2())

    def test_json_info_selects_v2_and_legacy_html_does_not(self):
        runtime, _ = self.runtime(200)
        self.assertTrue(runtime.supports_v2())
        runtime, _ = self.runtime(200, 'text/html')
        self.assertFalse(runtime.supports_v2())
