from copy import deepcopy
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from rest_framework.test import APITestCase

from apps.projects.models import Project
from apps.workflows.models import WorkflowCanvas, WorkflowComposition, WorkflowCompositionChange

DOCUMENT = {
    'name': 'Episode', 'portrait': True,
    'tracks': [{'id': 'v1', 'name': 'Video', 'type': 'video', 'muted': False},
               {'id': 'a1', 'name': 'Audio', 'type': 'audio', 'muted': True},
               {'id': 's1', 'name': 'Subtitles', 'type': 'text', 'muted': False}],
    'assets': [{'id': 'asset-v', 'label': 'Video', 'kind': 'video', 'url': '/storage/video/clip.mp4',
                'availability': 'ready', 'duration': 20},
               {'id': 'asset-a', 'label': 'Audio', 'kind': 'audio', 'url': 'https://example.com/audio.mp3',
                'availability': 'ready', 'duration': 40}],
    'clips': [{'id': 'clip-v', 'assetId': 'asset-v', 'kind': 'video', 'trackId': 'v1', 'start': 0,
               'in': 2, 'out': 12, 'duration': 20, 'volume': 0.7, 'opacity': 0.8, 'scale': 1.2,
               'x': 0.3, 'y': 0.4, 'transition': 'fade', 'transitionDuration': 0.6},
              {'id': 'clip-a', 'assetId': 'asset-a', 'kind': 'audio', 'trackId': 'a1', 'start': 1,
               'in': 1, 'out': 15, 'volume': 0.5},
              {'id': 'clip-s', 'kind': 'text', 'trackId': 's1', 'start': 2, 'in': 0, 'out': 3,
               'text': '第一行\n第二行', 'fontSize': 48, 'color': '#aAbbCC', 'y': 0.9}],
}


class CompositionTests(APITestCase):
    def test_render_snapshot_freezes_saved_subtitle_and_rejects_stale_revision(self):
        from apps.workflows.composition_render import read_render_snapshot
        from apps.workflows.state_service import StateConflict

        document = deepcopy(DOCUMENT)
        document['clips'] = document['clips'][2:]
        saved = self.client.post(self.url, self.payload(document), format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        revision = saved.data['revision']
        snapshot = read_render_snapshot(self.user, self.canvas.pk, revision)
        self.assertEqual(snapshot['document']['tracks'], document['tracks'])
        self.assertEqual(snapshot['document']['clips'], document['clips'])
        self.assertEqual(snapshot['document']['assets'], [])
        document['clips'][0]['text'] = '更新字幕'
        updated = self.client.put(self.url, self.payload(document, revision, 'update'), format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        with self.assertRaises(StateConflict):
            read_render_snapshot(self.user, self.canvas.pk, revision)
        self.assertNotEqual(snapshot['fingerprint'], read_render_snapshot(
            self.user, self.canvas.pk, updated.data['revision'],
        )['fingerprint'])

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='composer')
        self.other = get_user_model().objects.create_user(username='other-composer')
        project = Project.objects.create(user=self.user, name='Project')
        self.canvas = WorkflowCanvas.objects.create(project=project, created_by=self.user, name='Canvas')
        self.client.force_authenticate(self.user)
        self.expiry = patch('apps.workflows.views._service_expired', return_value=False)
        self.expiry.start()
        self.addCleanup(self.expiry.stop)
        self.url = f'/api/v1/workflows/canvases/{self.canvas.pk}/composition/'

    def payload(self, document=None, revision=0, request_id='create', **kwargs):
        return {'schema_version': 1, 'base_revision': revision, 'request_id': request_id,
                'document': deepcopy(DOCUMENT if document is None else document), **kwargs}

    def create(self):
        response = self.client.post(self.url, self.payload(), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response

    def test_absent_document_is_not_created_by_get(self):
        self.assertEqual(self.client.get(self.url).data, {'exists': False, 'revision': 0, 'schema_version': 1})
        self.assertFalse(WorkflowComposition.objects.exists())

    def test_create_roundtrip_preserves_every_editing_field(self):
        response = self.create()
        self.assertEqual(response.data['document'], DOCUMENT)
        self.assertEqual(self.client.get(self.url).data, response.data)
        self.assertEqual(response.data['revision'], 1)
        self.canvas.refresh_from_db()
        self.assertEqual(self.canvas.edit_revision, 0)

    def test_update_preserves_history_and_advances_only_document_revision(self):
        self.create()
        changed = deepcopy(DOCUMENT)
        changed['clips'][0]['out'] = 10
        response = self.client.put(self.url, self.payload(changed, 1, 'edit'), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['revision'], 2)
        self.assertEqual(WorkflowCompositionChange.objects.get(revision=1).document, DOCUMENT)
        self.assertEqual(WorkflowCompositionChange.objects.get(revision=2).document, changed)

    def test_create_retry_returns_same_receipt_even_after_later_edit(self):
        first = self.create()
        changed = deepcopy(DOCUMENT); changed['name'] = 'Edited'
        self.client.put(self.url, self.payload(changed, 1, 'edit'), format='json')
        retried = self.client.post(self.url, self.payload(), format='json')
        self.assertEqual(retried.data, first.data)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 2)
        self.assertEqual(self.client.get(self.url).data['revision'], 2)

    def test_explicit_version_remains_readable_after_autosave(self):
        self.create()
        payload = self.payload(revision=1, request_id='checkpoint', origin='version')
        saved = self.client.put(self.url, payload, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        changed = deepcopy(DOCUMENT)
        changed['name'] = 'Later edit'
        update = self.client.put(self.url, self.payload(changed, 2, 'autosave'), format='json')
        self.assertEqual(update.status_code, 200, update.data)
        self.assertEqual(self.client.put(self.url, payload, format='json').data, saved.data)
        self.assertEqual([entry['revision'] for entry in self.client.get(self.url + 'versions/').data], [2])
        version_url = self.url + 'versions/2/'
        self.assertEqual(self.client.get(version_url).data['document'], DOCUMENT)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(version_url).status_code, 404)

    def test_update_retry_is_idempotent(self):
        self.create()
        payload = self.payload(revision=1, request_id='edit')
        first = self.client.put(self.url, payload, format='json')
        second = self.client.put(self.url, payload, format='json')
        self.assertEqual(first.data, second.data)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 2)

    def test_second_tab_cannot_create_over_existing_document(self):
        self.create()
        response = self.client.post(self.url, self.payload(request_id='other-tab'), format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(WorkflowComposition.objects.count(), 1)

    def test_stale_update_is_rejected(self):
        self.create()
        response = self.client.put(self.url, self.payload(request_id='old'), format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)

    def test_update_without_existing_document_is_conflict(self):
        self.assertEqual(self.client.put(self.url, self.payload(), format='json').status_code, 409)

    def test_same_id_with_different_content_is_conflict(self):
        self.create()
        payload = self.payload(); payload['document']['name'] = 'Different'
        self.assertEqual(self.client.post(self.url, payload, format='json').status_code, 409)

    def test_owned_document_and_history_are_private(self):
        self.create()
        self.client.force_authenticate(self.other)
        for method, path in [('get', self.url), ('get', self.url + 'history/'), ('post', self.url), ('put', self.url)]:
            with self.subTest(method=method, path=path):
                self.assertEqual(getattr(self.client, method)(path, self.payload(), format='json').status_code, 404)

    def test_unauthenticated_calls_rejected(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.url).status_code, (401, 403))
        self.assertIn(self.client.post(self.url, self.payload(), format='json').status_code, (401, 403))

    def test_bad_request_envelopes_rejected(self):
        for key, value in [('schema_version', 2), ('schema_version', True), ('origin', 'agent'),
                           ('request_id', ''), ('request_id', ' '), ('request_id', 1),
                           ('request_id', 'a' * 101), ('base_revision', True), ('base_revision', '0')]:
            payload = self.payload(); payload[key] = value
            with self.subTest(key=key, value=value):
                self.assertIn(self.client.post(self.url, payload, format='json').status_code, (400, 409))
        self.assertEqual(self.client.post(self.url, [], format='json').status_code, 400)
        self.assertFalse(WorkflowComposition.objects.exists())

    def test_history_is_small_metadata_and_marks_legacy_import(self):
        self.client.post(self.url, self.payload(origin='legacy_import'), format='json')
        history = self.client.get(self.url + 'history/').data
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['origin'], 'legacy_import')
        self.assertEqual(history[0]['clip_count'], 3)
        self.assertNotIn('document', history[0])

    def test_missing_media_and_unknown_old_timing_can_be_saved_as_draft(self):
        document = deepcopy(DOCUMENT)
        document['assets'][0].update(url='', availability='missing', missingReason='原浏览器文件不可用')
        del document['assets'][0]['duration']
        del document['clips'][0]['out']; del document['clips'][0]['duration']
        document['clips'][0]['pendingSequence'] = True
        response = self.client.post(self.url, self.payload(document), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['document'], document)

    def test_empty_draft_is_valid(self):
        document = {'name': 'Empty', 'portrait': False, 'assets': [], 'tracks': [], 'clips': []}
        self.assertEqual(self.client.post(self.url, self.payload(document), format='json').status_code, 201)

    def test_invalid_content_never_writes_partial_document(self):
        mutations = [
            lambda d: d.update(name=' '), lambda d: d.update(layout={'panelWidths': {}}),
            lambda d: d['tracks'].append(deepcopy(d['tracks'][0])),
            lambda d: d['assets'].append(deepcopy(d['assets'][0])),
            lambda d: d['clips'].append(deepcopy(d['clips'][0])),
            lambda d: d['clips'][0].update(assetId='missing'),
            lambda d: d['clips'][0].update(trackId='a1'),
            lambda d: d['clips'][0].update(out=100),
            lambda d: d['clips'][0].update(out=2.01),
            lambda d: d['clips'][0].update(volume=2),
            lambda d: d['clips'][0].update(scale=-1),
            lambda d: d['clips'][0].update(start=-1),
            lambda d: d['clips'][0].pop('out'),
            lambda d: d['clips'][1].update(transition='dissolve'),
            lambda d: d['clips'][0].update(transition='dissolve'),
            lambda d: d['clips'][2].update(text=''),
            lambda d: d['clips'][2].update(fontSize=True),
            lambda d: d['assets'][0].update(url='blob:local'),
            lambda d: d['assets'][0].update(url='javascript:alert(1)'),
            lambda d: d['assets'][0].update(url='//example.com/video'),
            lambda d: d['assets'][0].update(availability='missing'),
        ]
        for mutate in mutations:
            document = deepcopy(DOCUMENT); mutate(document)
            with self.subTest(mutation=mutate):
                response = self.client.post(self.url, self.payload(document), format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(WorkflowComposition.objects.exists())

    def test_history_failure_rolls_back_create_and_update(self):
        with patch.object(WorkflowCompositionChange.objects, 'create', side_effect=DatabaseError('history')):
            with self.assertRaises(DatabaseError):
                self.client.post(self.url, self.payload(), format='json')
        self.assertFalse(WorkflowComposition.objects.exists())
        self.create()
        with patch.object(WorkflowCompositionChange.objects, 'create', side_effect=DatabaseError('history')):
            with self.assertRaises(DatabaseError):
                self.client.put(self.url, self.payload(revision=1, request_id='update'), format='json')
        self.assertEqual(self.client.get(self.url).data['revision'], 1)

    def test_canvas_delete_cascades_composition_and_history(self):
        self.create()
        self.canvas.delete()
        self.assertFalse(WorkflowComposition.objects.exists())
        self.assertFalse(WorkflowCompositionChange.objects.exists())
