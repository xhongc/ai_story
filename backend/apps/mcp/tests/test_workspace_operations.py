import io
import json
import wave
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase
from rest_framework.test import APIClient

from apps.agent.models import WorkspaceFileCommit, WorkspaceFileEvent, WorkspaceSession
from apps.agent.services import workspace as fs, workspace_operations as operations
from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.mcp.tests import test_workspace_media as fixtures
from apps.projects.models import Project


class WorkspaceOperationTests(TestCase):
    setUp = fixtures.WorkspaceMediaTests.setUp

    def invoke(self, tool_name, **arguments):
        return call_tool('workspace.' + tool_name, {
            'session_token': session_token(self.session, salt=TEXT_TOKEN_SALT), **arguments})

    def write(self, path='story.txt', text='你好，世界\n第二行'):
        return fs.commit_text(self.session, path, text, '', uuid4())

    def test_discovery_paginates_to_new_tools(self):
        names = set()
        offset = 0
        while True:
            page = call_tool('tools.discover', {'group': 'workspace_text', 'offset': offset})
            names.update(tool['name'] for tool in page['tools'])
            if page.get('next_offset') is None:
                break
            offset = page['next_offset']
        self.assertTrue({'workspace.move_file', 'workspace.operation_receipt', 'workspace.restore_file',
                         'workspace.inspect_media', 'workspace.extract_video_frame'} <= names)

    def test_create_rename_move_receipt_and_idempotency(self):
        mkdir_id = str(uuid4())
        folder = self.invoke('create_directory', path='scripts', request_id=mkdir_id)
        self.assertEqual(self.invoke('create_directory', path='scripts', request_id=mkdir_id), folder)
        entry = self.write()
        renamed = self.invoke('rename_file', path='story.txt', name='new.txt',
                              expected_version=entry['version'], request_id=str(uuid4()))
        request_id = str(uuid4())
        args = dict(path='new.txt', destination='scripts/new.txt', expected_version=renamed['version'], request_id=request_id)
        moved = self.invoke('move_file', **args)
        self.assertEqual(self.invoke('move_file', **args), moved)
        self.assertEqual(self.invoke('operation_receipt', request_id=request_id)['receipt'], moved)
        self.assertFalse((fs.workspace_root(self.session) / 'new.txt').exists())
        self.assertEqual((fs.workspace_root(self.session) / 'scripts/new.txt').read_text(), '你好，世界\n第二行')
        with self.assertRaises(MCPToolError):
            self.invoke('move_file', **{**args, 'destination': 'different.txt'})

    def test_move_collision_stale_version_and_traversal(self):
        source = self.write()
        self.write('occupied.txt', 'keep')
        for change in [dict(destination='occupied.txt'), dict(expected_version='stale'),
                       dict(destination='../escape.txt'), dict(destination='missing/new.txt')]:
            args = dict(path='story.txt', destination='new.txt', expected_version=source['version'], request_id=str(uuid4()))
            with self.assertRaises(MCPToolError):
                self.invoke('move_file', **{**args, **change})
        self.assertEqual((fs.workspace_root(self.session) / 'occupied.txt').read_text(), 'keep')
        self.assertTrue((fs.workspace_root(self.session) / 'story.txt').exists())

    def test_move_recovers_after_receipt_failure_without_removing_recreated_source(self):
        source = self.write()
        args = dict(path='story.txt', destination='new.txt', expected_version=source['version'], request_id=str(uuid4()))
        with patch.object(fs, 'finalize_file_commit', side_effect=RuntimeError()):
            with self.assertRaises(RuntimeError):
                self.invoke('move_file', **args)
        self.write('story.txt', 'new original')
        with self.assertRaises(MCPToolError):
            self.invoke('move_file', **args)
        self.assertEqual((fs.workspace_root(self.session) / 'story.txt').read_text(), 'new original')

    def test_delete_restore_and_same_request_replay(self):
        entry = self.write()
        deleted = self.invoke('delete_file', path='story.txt', expected_version=entry['version'], request_id=str(uuid4()))
        self.assertTrue(deleted['recoverable'])
        self.assertEqual(self.invoke('list_trash')['entries'], [deleted])
        args = dict(trash_id=deleted['trash_id'], request_id=str(uuid4()))
        restored = self.invoke('restore_file', **args)
        self.assertEqual(restored['path'], 'story.txt')
        self.assertEqual(self.invoke('restore_file', **args), restored)
        self.assertEqual(self.invoke('list_trash')['entries'], [])
        self.assertEqual(WorkspaceFileEvent.objects.filter(commit__receipt__operation='restore').count(), 1)

    def test_restore_conflict_and_alternate_path(self):
        entry = self.write()
        deleted = self.invoke('delete_file', path='story.txt', expected_version=entry['version'], request_id=str(uuid4()))
        self.write('story.txt', 'replacement')
        with self.assertRaises(MCPToolError):
            self.invoke('restore_file', trash_id=deleted['trash_id'], request_id=str(uuid4()))
        restored = self.invoke('restore_file', trash_id=deleted['trash_id'], destination='restored.txt', request_id=str(uuid4()))
        self.assertEqual(restored['path'], 'restored.txt')
        self.assertEqual((fs.workspace_root(self.session) / 'story.txt').read_text(), 'replacement')

    def test_directory_trash_survives_parent_deletion(self):
        fs.create_directory(self.session, 'shots')
        entry = self.write('shots/story.txt')
        deleted = self.invoke('delete_file', path=entry['path'], expected_version=entry['version'], request_id=str(uuid4()))
        directory = fs.entry_metadata(self.session, 'shots', include_descendants=True)
        removed = fs.delete_entry(self.session, 'shots', directory['version'], uuid4())
        operations.restore_entry(self.session, removed['trash_id'], uuid4())
        self.invoke('restore_file', trash_id=deleted['trash_id'], request_id=str(uuid4()))
        self.assertTrue((fs.workspace_root(self.session) / 'shots/story.txt').exists())

    def test_restore_receipt_failure_replays_once_and_checks_replaced_target(self):
        entry = self.write()
        deleted = self.invoke('delete_file', path=entry['path'], expected_version=entry['version'], request_id=str(uuid4()))
        args = dict(trash_id=deleted['trash_id'], request_id=str(uuid4()))
        with patch.object(fs, 'finalize_file_commit', side_effect=RuntimeError()):
            with self.assertRaises(RuntimeError):
                self.invoke('restore_file', **args)
        result = self.invoke('restore_file', **args)
        self.assertTrue(result['restored'])
        self.assertEqual(self.invoke('restore_file', **args), result)

    def test_chunked_utf8_read_and_invalid_contract(self):
        entry = self.write(text='你好吗？abcdefgh\n第二行')
        offset, text = 0, ''
        while True:
            page = self.invoke('read_text_page', path=entry['path'], expected_version=entry['version'], offset=offset, limit=4)
            text += page['content']
            if page['eof']:
                break
            self.assertGreater(page['next_offset'], offset)
            offset = page['next_offset']
        self.assertEqual(text, '你好吗？abcdefgh\n第二行')
        for extra in [dict(limit=100000), dict(offset=True), dict(offset=1), dict(expected_version='stale'), dict(force=True)]:
            with self.assertRaises(MCPToolError):
                self.invoke('read_text_page', **{**dict(path=entry['path'], expected_version=entry['version']), **extra})

    def test_search_pagination_and_hidden_files(self):
        root = fs.workspace_root(self.session)
        fs.create_directory(self.session, 'scripts')
        for index in range(55):
            (root / 'scripts' / f'story{index:02}.txt').write_text('text')
        (root / '.story-private').write_text('secret')
        first = self.invoke('search_files', query='story')
        second = self.invoke('search_files', query='story', after=first['next_after'])
        self.assertEqual(len(first['entries']), 50)
        self.assertEqual(len(second['entries']), 5)
        self.assertIsNone(second['next_after'])

    def test_old_grants_and_stopped_run_cannot_organize(self):
        old = signing.dumps({'session_id': str(self.session.pk), 'user_id': self.user.pk,
                             'run_id': 'run-1', 'file_delete_allowed': True}, salt=TEXT_TOKEN_SALT)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.create_directory', {'session_token': old, 'path': 'scripts', 'request_id': str(uuid4())})
        self.session.payload['running'] = False
        self.session.save(update_fields=['payload'])
        with self.assertRaises(MCPToolError):
            self.invoke('create_directory', path='scripts', request_id=str(uuid4()))

    def test_cross_project_receipts_and_trash_are_private(self):
        source = self.write()
        deleted_id = str(uuid4())
        deleted = self.invoke('delete_file', path=source['path'], expected_version=source['version'], request_id=deleted_id)
        other_user = get_user_model().objects.create_user(username='other-files')
        other = WorkspaceSession.objects.create(user=other_user, payload={})
        self.assertEqual(operations.operation_receipt(other, deleted_id)['status'], 'not_found')
        self.assertEqual(operations.list_trash(other)['entries'], [])
        with self.assertRaises(Exception):
            operations.restore_entry(other, deleted['trash_id'], uuid4())
        project = Project.objects.create(user=self.user, name='Shared project')
        self.session.project = project
        self.session.save(update_fields=['project'])
        sibling = WorkspaceSession.objects.create(user=self.user, project=project)
        self.assertEqual(operations.operation_receipt(sibling, deleted_id)['status'], 'committed')

    def test_direct_media_inspection_does_not_require_canvas(self):
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(8000); wav.writeframes(b'\x00\x00' * 8000)
        entry = fs.write_file(self.session, 'voice.wav', [buffer.getvalue()], '')
        result = self.invoke('inspect_media', path='voice.wav', expected_version=entry['version'], kind='audio')
        self.assertEqual(result['facts']['duration'], 1)
        source = self.write('video.mp4', 'placeholder')
        with patch('apps.workflows.media_facts.shutil.which', return_value=None):
            result = self.invoke('inspect_media', path=source['path'], expected_version=source['version'], kind='video')
        self.assertFalse(result['verified'])
        self.assertEqual(result['facts'], {})

    def test_extract_frame_uses_versioned_local_handle(self):
        from PIL import Image
        image = io.BytesIO()
        Image.new('RGB', (32, 32)).save(image, format='PNG')
        source = self.write('video.mp4')
        with patch('apps.workflows.media_facts.shutil.which', return_value='/local/ffmpeg'), patch(
                'apps.workflows.media_facts.subprocess.run') as run:
            run.return_value.stdout = image.getvalue()
            result = self.invoke('extract_video_frame', path=source['path'], expected_version=source['version'], seconds=0)
            self.assertIsNotNone(result)
            self.assertTrue(run.call_args.kwargs['pass_fds'])
            self.assertIn('-protocol_whitelist', run.call_args.args[0])
        with self.assertRaises(MCPToolError):
            self.invoke('extract_video_frame', path=source['path'], expected_version='stale', seconds=0)

    def test_trash_http_restore_and_foreign_access(self):
        entry = self.write()
        deleted = self.invoke('delete_file', path=entry['path'], expected_version=entry['version'], request_id=str(uuid4()))
        self.session.payload['running'] = False
        self.session.save(update_fields=['payload'])
        client = APIClient()
        client.force_authenticate(self.user)
        endpoint = f'/api/v1/agent/workspaces/{self.session.pk}/file-trash/'
        self.assertEqual(client.get(endpoint).data['entries'], [deleted])
        response = client.post(endpoint, {'trash_id': deleted['trash_id'], 'request_id': str(uuid4())}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        other = get_user_model().objects.create_user(username='other-api')
        client.force_authenticate(other)
        self.assertEqual(client.get(endpoint).status_code, 404)

    def test_legacy_delete_receipt_stays_non_recoverable(self):
        from hashlib import sha256
        request_id = uuid4()
        fingerprint = sha256(json.dumps(['delete_file', 'old.txt', 'v1']).encode()).hexdigest()
        WorkspaceFileCommit.objects.create(session=self.session, request_id=request_id, fingerprint=fingerprint,
            receipt={'deleted': True, 'operation': 'delete', 'path': 'old.txt', 'version': 'v1'})
        result = self.invoke('delete_file', path='old.txt', expected_version='v1', request_id=str(request_id))
        self.assertNotIn('recoverable', result)
        self.assertEqual(self.invoke('list_trash')['entries'], [])

    def test_revocation_immediately_before_each_mutation_preserves_files(self):
        from apps.agent.services.generation import authorized_session
        for tool in ('create_directory', 'rename_file', 'move_file', 'restore_file'):
            with self.subTest(tool=tool):
                self.session.payload = {**self.session.payload, 'running': True}
                self.session.save(update_fields=['payload'])
                entry = self.write(tool + '.txt')
                args = {'path': entry['path'], 'expected_version': entry['version'], 'request_id': str(uuid4())}
                if tool == 'create_directory':
                    args = {'path': 'new-folder', 'request_id': str(uuid4())}
                elif tool == 'rename_file':
                    args['name'] = 'renamed.txt'
                elif tool == 'move_file':
                    args['destination'] = 'moved.txt'
                else:
                    removed = self.invoke('delete_file', **args)
                    args = {'trash_id': removed['trash_id'], 'request_id': str(uuid4())}
                checks = 0

                def revoke(*a, **kw):
                    nonlocal checks
                    result = authorized_session(*a, **kw)
                    checks += 1
                    if checks == 2:
                        self.session.payload['running'] = False
                        self.session.save(update_fields=['payload'])
                    return result

                with patch('apps.mcp.toolsets.workspace_text.authorized_session', side_effect=revoke):
                    with self.assertRaises(MCPToolError):
                        self.invoke(tool, **args)
                self.assertFalse((fs.workspace_root(self.session) / 'new-folder').exists())
                self.assertFalse((fs.workspace_root(self.session) / 'renamed.txt').exists())
                self.assertFalse((fs.workspace_root(self.session) / 'moved.txt').exists())
                self.assertEqual((fs.workspace_root(self.session) / entry['path']).exists(), tool != 'restore_file')

    def test_restore_refuses_destination_created_after_preflight(self):
        entry = self.write()
        removed = self.invoke('delete_file', path=entry['path'], expected_version=entry['version'], request_id=str(uuid4()))
        original = operations.rename_without_overwrite

        def concurrent_file(source, name, destination, target):
            (fs.workspace_root(self.session) / 'story.txt').write_text('concurrent file')
            return original(source, name, destination, target)

        with patch.object(operations, 'rename_without_overwrite', side_effect=concurrent_file):
            with self.assertRaises(MCPToolError):
                self.invoke('restore_file', trash_id=removed['trash_id'], request_id=str(uuid4()))
        self.assertEqual((fs.workspace_root(self.session) / 'story.txt').read_text(), 'concurrent file')
        self.assertEqual(len(self.invoke('list_trash')['entries']), 1)

    def test_legacy_pending_delete_still_finishes(self):
        import hashlib
        import os
        entry = self.write()
        request_id = uuid4()
        root = fs.workspace_root(self.session)
        info = (root / 'story.txt').stat()
        marker = f'.delete-{self.session.pk.hex}-{request_id.hex}'
        os.rename(root / 'story.txt', root / marker)
        WorkspaceFileCommit.objects.create(session=self.session, request_id=request_id,
            fingerprint=hashlib.sha256(json.dumps(['delete_file', 'story.txt', entry['version']]).encode()).hexdigest(),
            staged={'inode': info.st_ino, 'device': info.st_dev})
        result = self.invoke('delete_file', path='story.txt', expected_version=entry['version'], request_id=str(request_id))
        self.assertTrue(result['deleted'])
        self.assertFalse((root / marker).exists())
        self.assertNotIn('recoverable', result)
