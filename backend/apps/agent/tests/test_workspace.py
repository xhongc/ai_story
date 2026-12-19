import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.agent.models import WorkspaceSession
from apps.agent.services.gateway import AgentGateway
from apps.agent.services.session_manager import AgentSessionManager
from apps.agent.services.workspace import workspace_root


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class WorkspaceTests(APITestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.override = override_settings(AGENT_WORKSPACE_ROOT=Path(self.tmp.name), AGENT_RUNTIME_WORKSPACE_ROOT='/runtime/workspaces')
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.user = get_user_model().objects.create_user(username='creator', password='secret')
        self.other = get_user_model().objects.create_user(username='other', password='secret')
        self.client.force_authenticate(self.user)
        response = self.client.post('/api/v1/agent/workspaces/', {}, format='json')
        self.assertEqual(response.status_code, 201)
        self.id = response.data['id']
        self.scope = response.data['scope_key']
        self.base = f'/api/v1/agent/workspaces/{self.id}/'
        self.row = WorkspaceSession.objects.get(pk=self.id)

    def upload(self, name='story.txt', text=b'hello', expected=''):
        return self.client.post(self.base + 'files/', {'path': name, 'expected_version': expected, 'file': SimpleUploadedFile(name.rsplit('/', 1)[-1], text)})

    def test_creation_preferences_persist_and_reject_invalid_values(self):
        settings = {'aspect_ratio': '9:16', 'image_resolution': '2k',
                    'video_resolution': '720p', 'duration_seconds': 5}
        response = self.client.patch(self.base, {'creation_settings': settings}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(self.base).data['creation_settings'], settings)
        for invalid in ({'duration_seconds': True}, {'aspect_ratio': 'bad'}, {'extra': 1}):
            self.assertEqual(self.client.patch(self.base, {'creation_settings': invalid}, format='json').status_code, 400)
        self.assertEqual(self.client.get(self.base).data['creation_settings'], settings)

    def test_owner_and_scope_isolation(self):
        self.client.force_authenticate(self.other)
        for endpoint in ('', 'files/', 'file/?path=story.txt'):
            self.assertEqual(self.client.get(self.base + endpoint).status_code, 404)
        self.assertEqual(self.client.post('/api/v1/agent/session/init/', {'scope_key': self.scope}, format='json').status_code, 404)
        self.assertEqual(self.client.get('/api/v1/agent/workspaces/').data['results'], [])

    def test_files_versions_and_delete_conflict(self):
        self.assertEqual(self.client.post(self.base + 'files/', {'path': 'scripts', 'kind': 'directory'}, format='json').status_code, 201)
        upload = self.upload('scripts/story.txt')
        self.assertEqual(upload.status_code, 201)
        old = upload.data['version']
        self.assertEqual(self.upload('scripts/story.txt', b'overwrite').status_code, 409)
        files = self.client.get(self.base + 'files/').data['entries']
        directory = next(e for e in files if e['kind'] == 'directory')
        saved = self.client.put(self.base + 'file/', {'path': 'scripts/story.txt', 'content': 'changed', 'expected_version': old}, format='json')
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.put(self.base + 'file/', {'path': 'scripts/story.txt', 'content': 'lost', 'expected_version': old}, format='json').status_code, 409)
        self.assertEqual(self.client.delete(self.base + 'file/', {'path': 'scripts', 'expected_version': directory['version']}, format='json').status_code, 409)
        self.assertEqual(self.client.get(self.base + 'file/', {'path': 'scripts/story.txt'}).data['content'], 'changed')
        directory = next(e for e in self.client.get(self.base + 'files/').data['entries'] if e['kind'] == 'directory')
        self.assertEqual(self.client.delete(self.base + 'file/', {'path': 'scripts', 'expected_version': directory['version']}, format='json').status_code, 200)

    def test_symlinks_and_path_escape(self):
        external = Path(self.tmp.name) / 'private.txt'
        external.write_text('do not read')
        (workspace_root(self.row) / 'leak').symlink_to(external)
        for path in ('../private.txt', '/private.txt', 'leak', '.env'):
            self.assertEqual(self.client.get(self.base + 'file/', {'path': path}).status_code, 400)
        self.assertEqual(self.upload('leak', b'do not overwrite').status_code, 400)
        self.assertEqual(external.read_text(), 'do not read')
        self.assertEqual(self.client.get(self.base + 'files/').data['entries'], [])

    def test_persistent_history_and_model_validation(self):
        manager = AgentSessionManager()
        for i in range(25):
            manager.append_message(self.user.id, self.scope, 'user', f'Message {i}')
        self.assertEqual(len(AgentSessionManager().get_session(self.user.id, self.scope)['messages']), 25)
        self.assertEqual(len(self.client.get(self.base).data['messages']), 25)
        self.assertEqual(self.client.patch(self.base, {'models': {'image2video': 'not-a-uuid'}}, format='json').status_code, 400)

    def test_run_lock_stop_and_stream_persistence(self):
        manager = AgentSessionManager()
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': 'Create a story'}, format='json')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': 'duplicate'}, format='json').status_code, 409)
        token = str(RefreshToken.for_user(self.user).access_token)
        with patch.object(AgentGateway, 'stream_response', return_value=iter([{'type': 'message', 'content': 'Created'}])):
            response = self.client.get(f'/api/v1/agent/session/{self.scope}/stream/', {'access_token': token, 'stream_token': first.data['stream_token']})
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'Created', b''.join(response.streaming_content))
        self.assertFalse(manager.get_session(self.user.id, self.scope)['running'])
        self.assertEqual(manager.get_session(self.user.id, self.scope)['messages'][-1]['content'], 'Created')
        gateway = AgentGateway()
        gateway.bind_workspace(self.user.id, self.scope)
        self.assertEqual(gateway.project_directory, f'/runtime/workspaces/{self.user.id}/{self.id}')

    def test_recreated_empty_directory_has_a_new_version(self):
        self.client.post(self.base + 'files/', {'kind': 'directory', 'path': 'empty'}, format='json')
        old = self.client.get(self.base + 'files/').data['entries'][0]['version']
        self.client.delete(self.base + 'file/', {'path': 'empty', 'expected_version': old}, format='json')
        self.client.post(self.base + 'files/', {'kind': 'directory', 'path': 'empty'}, format='json')
        self.assertEqual(self.client.delete(self.base + 'file/', {'path': 'empty', 'expected_version': old}, format='json').status_code, 409)
