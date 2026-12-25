from uuid import uuid4
from django.test import TestCase
from apps.mcp.tests import test_workspace_media as fixtures
from apps.agent.services import workspace
from apps.agent.services.generation import session_token, TEXT_TOKEN_SALT
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool


class WorkspacePatchTests(TestCase):
    setUp = fixtures.WorkspaceMediaTests.setUp

    def patch_arguments(self, content='第一场：雨夜\n第二场：清晨'):
        result = workspace.commit_text(self.session, 'story.txt', content, '', uuid4())
        return {'session_token': session_token(self.session, salt=TEXT_TOKEN_SALT), 'path': 'story.txt',
                'expected_version': result['version'], 'request_id': str(uuid4()),
                'edits': [{'old': '雨夜', 'new': '雪夜'}]}

    def text(self):
        handle, _ = workspace.open_file(self.session, 'story.txt')
        with handle:
            return handle.read().decode()

    def test_patch_preserves_unrelated_content_and_replays_original_receipt(self):
        args = self.patch_arguments()
        first = call_tool('workspace.patch_text', args)
        self.assertEqual(self.text(), '第一场：雪夜\n第二场：清晨')
        self.assertEqual(call_tool('workspace.patch_text', args), first)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.patch_text', {**args, 'edits': [{'old': '雨夜', 'new': '晴天'}]})

    def test_ambiguous_anchors_and_stale_versions_do_not_write(self):
        args = self.patch_arguments('雨夜和雨夜')
        with self.assertRaises(MCPToolError):
            call_tool('workspace.patch_text', args)
        self.assertEqual(self.text(), '雨夜和雨夜')
        with self.assertRaises(MCPToolError):
            call_tool('workspace.patch_text', {**args, 'request_id': str(uuid4()), 'expected_version': 'old'})
        self.assertEqual(self.text(), '雨夜和雨夜')

    def test_overlapping_occurrences_are_not_a_unique_anchor(self):
        args = self.patch_arguments('aaaa')
        args['edits'] = [{'old': 'aaa', 'new': 'b'}]
        with self.assertRaises(MCPToolError):
            call_tool('workspace.patch_text', args)
        self.assertEqual(self.text(), 'aaaa')
