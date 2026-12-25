from django.core import signing
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.mcp.tests import test_production_status as fixtures
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.workflows import state_auth
from apps.workflows.models import WorkflowComposition, WorkflowCompositionChange, WorkflowStateChange


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class StateHistoryTests(APITestCase):
    setUp = fixtures.ProductionStatusTests.setUp
    token = fixtures.ProductionStatusTests.token

    def call(self, **arguments):
        return call_tool('workflow.read_state_history', {'state_token': self.token(), 'surface': 'graph', **arguments})

    def change(self, **extra):
        return WorkflowStateChange.objects.create(canvas=self.canvas, actor=self.user, request_id='request',
            fingerprint='fingerprint', base_revision=0, revision=1, kind='graph',
            before={'nodes': []}, after={'nodes': [{'id': 'stable'}]}, **extra)

    def test_pagination_and_detail_preserve_original_records(self):
        for index in range(21):
            WorkflowStateChange.objects.create(canvas=self.canvas, actor=self.user, request_id=str(index),
                fingerprint='fingerprint', base_revision=index, revision=index + 1, kind='graph', before={}, after={})
        first = self.call()
        self.assertEqual(len(first['items']), 20)
        second = self.call(before=first['next_before'])
        self.assertEqual(len(second['items']), 1)
        self.assertFalse(second['has_more'])
        self.assertNotIn('after', first['items'][0])
        row = first['items'][0]
        self.assertEqual(self.call(change_id=row['change_id'])['revision'], row['revision'])
        self.assertEqual(self.canvas.state_changes.count(), 21)

    def test_scope_and_old_token_rejection(self):
        row = self.change()
        token = self.token()
        claims = signing.loads(token, salt=state_auth.SALT)
        claims['capabilities'].remove('state_history')
        with self.assertRaises(MCPToolError):
            self.call(state_token=signing.dumps(claims, salt=state_auth.SALT))
        with self.assertRaises(MCPToolError):
            self.call(surface='composition', change_id=str(row.pk))
        self.assertEqual(self.call(change_id=str(row.pk))['after'], row.after)
        with self.assertRaises(MCPToolError):
            self.call(before=str(row.pk), change_id=str(row.pk))

    def test_composition_uses_its_own_revision_and_snapshot(self):
        composition = WorkflowComposition.objects.create(canvas=self.canvas, revision=8, document={})
        row = WorkflowCompositionChange.objects.create(composition=composition, actor=self.user,
            request_id='timeline', fingerprint='fingerprint', base_revision=7, revision=8, document={'tracks': []})
        result = self.call(surface='composition', change_id=str(row.pk))
        self.assertEqual(result['revision'], 8)
        self.assertEqual(result['document'], row.document)
