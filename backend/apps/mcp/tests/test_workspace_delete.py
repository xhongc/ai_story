from unittest.mock import patch
from uuid import uuid4

from django.core import signing
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.agent.models import WorkspaceFileEvent, WorkspaceSession
from apps.agent.services import workspace
from apps.agent.services.generation import TEXT_TOKEN_SALT, authorized_session, session_token
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool, list_tools
from apps.mcp.tests import test_workspace_media as fixtures


class WorkspaceDeleteTests(TestCase):
    setUp = fixtures.WorkspaceMediaTests.setUp

    def delete_arguments(self, path='story.txt', content='保留版本检查'):
        entry = workspace.commit_text(self.session, path, content, '', uuid4())
        return {'session_token': session_token(self.session, salt=TEXT_TOKEN_SALT),
                'path': path, 'expected_version': entry['version'], 'request_id': str(uuid4())}

    def exists(self, path='story.txt'):
        return (workspace.workspace_root(self.session) / path).exists()

    def test_discovery_exposes_contract_and_invoke_deletes_once(self):
        tool = next(tool for tool in list_tools() if tool['name'] == 'workspace.delete_file')
        self.assertFalse(tool['inputSchema']['additionalProperties'])
        self.assertEqual(set(tool['inputSchema']['required']),
                         {'session_token', 'path', 'expected_version', 'request_id'})
        page = call_tool('tools.discover', {'group': 'workspace_text'})
        self.assertIn('workspace.delete_file', {tool['name'] for tool in page['tools']})
        args = self.delete_arguments()
        first = call_tool('tools.invoke', {'name': 'workspace.delete_file', 'arguments': args})
        self.assertTrue(first['deleted'])
        self.assertFalse(self.exists())
        self.assertEqual(call_tool('workspace.delete_file', args), first)
        self.assertEqual(WorkspaceFileEvent.objects.filter(commit__receipt__operation='delete').count(), 1)

    def test_replay_preserves_a_recreated_file_and_rejects_changed_request(self):
        args = self.delete_arguments()
        first = call_tool('workspace.delete_file', args)
        workspace.commit_text(self.session, 'story.txt', '重新创建的内容', '', uuid4())
        self.assertEqual(call_tool('workspace.delete_file', args), first)
        self.assertTrue(self.exists())
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', {**args, 'expected_version': 'different'})
        self.assertTrue(self.exists())

    def test_stale_version_and_invalid_requests_never_delete(self):
        args = self.delete_arguments()
        for change in [{'expected_version': 'stale'}, {'expected_version': ''},
                       {'request_id': 'invalid'}, {'request_id': None}, {'force': True},
                       {'path': '../story.txt'}, {'path': '/story.txt'}, {'path': '.private'}]:
            with self.subTest(change=change), self.assertRaises(MCPToolError):
                call_tool('workspace.delete_file', {**args, **change})
            self.assertTrue(self.exists())

    def test_directory_and_symlink_are_not_deleted(self):
        workspace.create_directory(self.session, 'shots')
        args = self.delete_arguments('shots/story.txt')
        directory = next(item for item in workspace.list_entries(self.session) if item['path'] == 'shots')
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', {**args, 'path': 'shots', 'expected_version': directory['version']})
        self.assertTrue(self.exists('shots/story.txt'))
        root = workspace.workspace_root(self.session)
        (root / 'link.txt').symlink_to(root / 'shots/story.txt')
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', {**args, 'path': 'link.txt'})
        self.assertTrue(self.exists('shots/story.txt'))
        self.assertTrue((root / 'link.txt').is_symlink())

    def test_old_wrong_and_ended_grants_cannot_delete(self):
        args = self.delete_arguments()
        legacy = signing.dumps({'session_id': str(self.session.pk), 'user_id': self.user.pk,
                                'run_id': 'run-1'}, salt=TEXT_TOKEN_SALT)
        for token in [legacy, session_token(self.session), 'invalid']:
            with self.subTest(token_type='invalid_or_legacy'), self.assertRaises(MCPToolError):
                call_tool('workspace.delete_file', {**args, 'session_token': token})
        for change in [{'running': False}, {'run_id': 'new-run'}, {'run': {'status': 'stopping'}}]:
            self.session.payload = {'running': True, 'run_id': 'run-1', **change}
            self.session.save(update_fields=['payload'])
            with self.subTest(change=change), self.assertRaises(MCPToolError):
                call_tool('workspace.delete_file', args)
        self.assertTrue(self.exists())

    def test_foreign_file_and_expired_or_disabled_grant_are_rejected(self):
        args = self.delete_arguments()
        foreign = workspace.workspace_root(self.session).parent / 'outside.txt'
        foreign.write_text('outside')
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', {**args, 'path': '../outside.txt'})
        self.assertEqual(foreign.read_text(), 'outside')
        with patch('django.core.signing.time.time', return_value=1):
            expired = session_token(self.session, salt=TEXT_TOKEN_SALT)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', {**args, 'session_token': expired})
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', args)
        self.assertTrue(self.exists())

    def test_grant_cannot_be_retargeted_to_another_users_workspace(self):
        args = self.delete_arguments()
        other = get_user_model().objects.create_user(username='other-delete-owner')
        session = WorkspaceSession.objects.create(user=other, payload={'running': True, 'run_id': 'run-1'})
        workspace.commit_text(session, 'story.txt', 'other owner', '', uuid4())
        forged_scope = signing.dumps({'session_id': str(session.pk), 'user_id': self.user.pk,
                                      'run_id': 'run-1', 'file_delete_allowed': True}, salt=TEXT_TOKEN_SALT)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.delete_file', {**args, 'session_token': forged_scope})
        self.assertTrue((workspace.workspace_root(session) / 'story.txt').exists())

    def test_file_changed_during_authorization_is_not_removed(self):
        args = self.delete_arguments()
        checks = 0

        def change_file(*a, **kw):
            nonlocal checks
            result = authorized_session(*a, **kw)
            checks += 1
            if checks == 3:
                (workspace.workspace_root(self.session) / 'story.txt').write_text('changed by another writer')
            return result

        with patch('apps.mcp.toolsets.workspace_text.authorized_session', side_effect=change_file):
            with self.assertRaises(MCPToolError):
                call_tool('workspace.delete_file', args)
        self.assertEqual((workspace.workspace_root(self.session) / 'story.txt').read_text(), 'changed by another writer')

    def test_revocation_before_atomic_rename_preserves_the_original(self):
        args = self.delete_arguments()
        checks = 0

        def stop_before_delete(*a, **kw):
            nonlocal checks
            result = authorized_session(*a, **kw)
            checks += 1
            if checks == 3:
                self.session.payload['running'] = False
                self.session.save(update_fields=['payload'])
            return result

        with patch('apps.mcp.toolsets.workspace_text.authorized_session', side_effect=stop_before_delete):
            with self.assertRaises(MCPToolError):
                call_tool('workspace.delete_file', args)
        self.assertTrue(self.exists())
        self.assertEqual(WorkspaceFileEvent.objects.filter(commit__receipt__operation='delete').count(), 0)

    def test_failed_receipt_is_recoverable_without_deleting_a_new_file(self):
        args = self.delete_arguments()
        with patch.object(workspace, 'finalize_file_commit', side_effect=RuntimeError('receipt unavailable')):
            with self.assertRaises(RuntimeError):
                call_tool('workspace.delete_file', args)
        self.assertFalse(self.exists())
        workspace.commit_text(self.session, 'story.txt', 'replacement', '', uuid4())
        result = call_tool('workspace.delete_file', args)
        self.assertTrue(result['deleted'])
        self.assertTrue(self.exists())
        self.assertEqual(WorkspaceFileEvent.objects.filter(commit__receipt__operation='delete').count(), 1)
