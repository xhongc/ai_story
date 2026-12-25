import copy
import hashlib
import json
import shutil
import subprocess
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.content.models import Storyboard
from apps.models.models import ModelProvider, ModelUsageLog
from apps.projects.models import Project, ProjectStage, StoryboardEvent
from apps.projects.storyboard_state import read_storyboards, patch_storyboard
from apps.video_analysis import media, services
from apps.video_analysis.models import VideoAnalysisJob, VideoStoryboardSource, VideoImportReceipt
from apps.video_analysis.tasks import analyze_video
from apps.workflows.state_service import StateConflict


class AnalysisTests(APITestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.options = override_settings(VIDEO_ANALYSIS_ROOT=self.directory.name)
        self.options.enable()
        self.addCleanup(self.options.disable)
        self.user = get_user_model().objects.create_user(username='video-owner')
        self.other = get_user_model().objects.create_user(username='video-other')
        self.project = Project.objects.create(user=self.user, name='参考视频')
        ProjectStage.objects.create(project=self.project, stage_type='storyboard')
        self.provider = ModelProvider.objects.create(name='vision', provider_type='llm',
            api_url='https://example.invalid/chat/completions', api_key='private-secret',
            model_name='vision-test', extra_config={'supports_vision': True})
        self.client.force_authenticate(self.user)
        self.job = VideoAnalysisJob.objects.create(project=self.project, provider=self.provider,
            request_id=uuid.uuid4(), source_name='reference.mp4', source_hash=hashlib.sha256(b'source').hexdigest(),
            source_extension='.mp4', source_size=6)
        path = media.source_path(self.job)
        path.parent.mkdir()
        path.write_bytes(b'source')
        self.shot_id = str(uuid.uuid4())

    def ready(self, failed=False):
        self.job.status = 'partial' if failed else 'completed'
        self.job.facts = {'duration_seconds': 2.5}
        self.job.shots = [{'id': self.shot_id, 'start_seconds': 0.0, 'end_seconds': 2.5,
            'status': 'failed' if failed else 'completed', 'frames': [], 'error': 'retry' if failed else '',
            'analysis': None if failed else {'scene_description': '人物近景', 'image_prompt': '暖光人物近景'}}]
        self.job.candidate = {'shots': [{'id': self.shot_id, 'selected': True,
            'scene_description': '人物近景', 'image_prompt': '暖光人物近景',
            'narration_text': '', 'duration_seconds': 2.5}]}
        self.job.save()

    def payload(self):
        return {'schema_version': 1, 'request_id': str(uuid.uuid4()),
                'analysis_revision': services.revision(self.job),
                'base_revision': read_storyboards(self.user, self.project.pk)['revision'],
                'document': copy.deepcopy(self.job.candidate)}

    def url(self, name, **extra):
        return reverse('video-analysis-' + name, kwargs={'project_id': self.project.pk,
            **({'job_id': self.job.pk} if name not in ('list', 'providers') else {}), **extra})

    def test_upload_idempotency_and_mismatched_reuse(self):
        identity = str(uuid.uuid4())
        with patch('apps.video_analysis.services.dispatch') as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                first = services.create_analysis(self.user, self.project.pk,
                    SimpleUploadedFile('a.mp4', b'new-source'), self.provider.pk, identity)
            second = services.create_analysis(self.user, self.project.pk,
                SimpleUploadedFile('a.mp4', b'new-source'), self.provider.pk, identity)
            self.assertEqual(first.pk, second.pk)
            self.assertEqual(media.source_path(first).read_bytes(), b'new-source')
            dispatch.assert_called_once_with(first.pk)
            with self.assertRaises(StateConflict):
                services.create_analysis(self.user, self.project.pk,
                    SimpleUploadedFile('a.mp4', b'different'), self.provider.pk, identity)
        self.assertFalse(list(Path(self.directory.name).glob('upload-*')))

    def test_upload_rejects_missing_vision_capability_and_bad_uuid(self):
        self.provider.extra_config = {}
        self.provider.capabilities = ['text_generation']
        self.provider.save()
        for provider_id in (self.provider.pk, 'not-a-uuid'):
            response = self.client.post(self.url('list'), {'file': SimpleUploadedFile('a.mp4', b'video'),
                'provider_id': str(provider_id), 'request_id': str(uuid.uuid4())}, format='multipart')
            self.assertEqual(response.status_code, 400)

    def test_authentication_and_project_isolation_all_endpoints(self):
        self.ready()
        self.client.force_authenticate(self.other)
        for name, method, data in [
            ('detail', 'get', None), ('list', 'get', None), ('providers', 'get', None),
            ('candidate', 'put', {}), ('retry', 'post', {}), ('import', 'post', self.payload()),
        ]:
            response = getattr(self.client, method)(self.url(name), data, format='json')
            self.assertEqual(response.status_code, 404, name)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.url('detail')).status_code, 401)

    def test_media_frame_requires_project_authorization(self):
        self.ready()
        self.job.shots[0]['frames'] = [{'index': 0, 'file': '00.jpg', 'seconds': 1.0}]
        self.job.save()
        path = media.shot_directory(self.job, self.job.shots[0]) / '00.jpg'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'jpeg')
        url = self.url('frame', shot_id=self.shot_id, index=0)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_authenticate(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'jpeg')
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_import_preserves_existing_rows_and_records_source(self):
        original = Storyboard.objects.create(project=self.project, sequence_number=7,
            scene_description='原分镜', image_prompt='原提示词', narration_text='原台词', duration_seconds=8)
        self.ready()
        payload = self.payload()
        first = services.import_candidate(self.user, self.project.pk, self.job.pk, payload)
        second = services.import_candidate(self.user, self.project.pk, self.job.pk, payload)
        self.assertEqual(first, second)
        self.assertTrue(first['saved'])
        self.assertEqual(Storyboard.objects.filter(project=self.project).count(), 2)
        original.refresh_from_db()
        self.assertEqual(original.scene_description, '原分镜')
        new = Storyboard.objects.get(pk=first['storyboard_ids'][0])
        self.assertEqual(new.sequence_number, 8)
        self.assertEqual(new.video_source.source_hash, self.job.source_hash)
        self.assertEqual(new.video_source.end_seconds, 2.5)
        self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 1)
        self.assertEqual(VideoImportReceipt.objects.count(), 1)
        payload['document']['shots'][0]['image_prompt'] = 'changed'
        with self.assertRaises(StateConflict):
            services.import_candidate(self.user, self.project.pk, self.job.pk, payload)

    def test_ui_edit_invalidates_import_base_without_overwrite(self):
        original = Storyboard.objects.create(project=self.project, sequence_number=1, scene_description='before')
        self.ready()
        payload = self.payload()
        patch_storyboard(self.user, self.project.pk, str(original.pk), {'scene_description': 'UI 修改'},
                         base_revision=payload['base_revision'], request_id='ui-change')
        with self.assertRaises(StateConflict):
            services.import_candidate(self.user, self.project.pk, self.job.pk, payload)
        original.refresh_from_db()
        self.assertEqual(original.scene_description, 'UI 修改')
        self.assertEqual(Storyboard.objects.count(), 1)

    def test_duplicate_shot_new_request_is_rejected(self):
        self.ready()
        services.import_candidate(self.user, self.project.pk, self.job.pk, self.payload())
        with self.assertRaises(StateConflict):
            services.import_candidate(self.user, self.project.pk, self.job.pk, self.payload())
        self.assertEqual(Storyboard.objects.count(), 1)

    def test_import_rolls_back_storyboards_history_and_receipt_on_source_failure(self):
        self.ready()
        with patch('apps.video_analysis.services.VideoStoryboardSource.objects.create', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                services.import_candidate(self.user, self.project.pk, self.job.pk, self.payload())
        self.assertEqual(Storyboard.objects.count(), 0)
        self.assertEqual(StoryboardEvent.objects.filter(project=self.project).count(), 0)
        self.assertEqual(VideoImportReceipt.objects.count(), 0)

    def test_candidate_versioned_save_and_idempotency(self):
        self.ready()
        payload = {'schema_version': 1, 'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job),
                   'document': copy.deepcopy(self.job.candidate)}
        payload['document']['shots'][0]['scene_description'] = '用户修改'
        first = services.update_candidate(self.user, self.project.pk, self.job.pk, payload)
        self.assertEqual(first, services.update_candidate(self.user, self.project.pk, self.job.pk, payload))
        payload['request_id'] = str(uuid.uuid4())
        with self.assertRaises(StateConflict):
            services.update_candidate(self.user, self.project.pk, self.job.pk, payload)

    def test_candidate_rejects_tampering_and_invalid_numbers(self):
        self.ready()
        for key, value in [('duration_seconds', True), ('duration_seconds', float('nan')),
                           ('duration_seconds', -1), ('selected', 'true'), ('id', str(uuid.uuid4())),
                           ('source_hash', 'invented')]:
            candidate = copy.deepcopy(self.job.candidate)
            candidate['shots'][0][key] = value
            with self.assertRaises(ValidationError, msg=key):
                services.validate_document(self.job, candidate)

    def test_unknown_or_duplicate_shots_and_empty_import_rejected(self):
        self.ready()
        document = copy.deepcopy(self.job.candidate)
        document['shots'].append(copy.deepcopy(document['shots'][0]))
        with self.assertRaises(ValidationError):
            services.validate_document(self.job, document)
        payload = self.payload()
        payload['document']['shots'][0]['selected'] = False
        with self.assertRaises(ValidationError):
            services.import_candidate(self.user, self.project.pk, self.job.pk, payload)

    def test_dispatch_failure_is_explicit_and_does_not_lose_source(self):
        with patch('apps.video_analysis.tasks.analyze_video.apply_async', side_effect=OSError('broker')):
            services.dispatch(self.job.pk)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'failed')
        self.assertTrue(media.source_path(self.job).exists())

    def test_running_retry_rejected_but_expired_lease_can_recover(self):
        self.job.status = 'running'
        self.job.lease_until = timezone.now() + timedelta(minutes=1)
        self.job.save()
        payload = {'base_revision': services.revision(self.job)}
        with self.assertRaises(StateConflict):
            services.retry_analysis(self.user, self.project.pk, self.job.pk, payload)
        self.job.lease_until = timezone.now() - timedelta(seconds=1)
        self.job.save()
        with patch('apps.video_analysis.services.dispatch'), self.captureOnCommitCallbacks(execute=True):
            result = services.retry_analysis(self.user, self.project.pk, self.job.pk, payload)
        self.assertEqual(result['status'], 'queued')

    def test_worker_retries_only_failed_shot_and_preserves_user_candidate(self):
        self.ready(failed=True)
        second_id = str(uuid.uuid4())
        self.job.shots.append({**copy.deepcopy(self.job.shots[0]), 'id': second_id,
            'status': 'completed', 'analysis': {'scene_description': 'already', 'image_prompt': 'already'}})
        self.job.candidate['shots'].append({**copy.deepcopy(self.job.candidate['shots'][0]), 'id': second_id,
                                           'scene_description': '用户已编辑，必须保留'})
        self.job.save()
        with patch('apps.video_analysis.services.dispatch'), self.captureOnCommitCallbacks(execute=True):
            services.retry_analysis(self.user, self.project.pk, self.job.pk,
                {'base_revision': services.revision(self.job), 'shot_id': self.shot_id})
        with patch('apps.video_analysis.media.extract_frames', return_value=[]), patch(
            'apps.video_analysis.media.analyze_shot', return_value={'scene_description': 'new', 'image_prompt': 'new'}
        ) as analyze:
            analyze_video(str(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'completed')
        self.assertEqual(analyze.call_count, 1)
        self.assertEqual(self.job.candidate['shots'][1]['scene_description'], '用户已编辑，必须保留')
        # User-filled first shot is also retained, not overwritten on retry.
        self.assertEqual(self.job.candidate['shots'][0]['scene_description'], '人物近景')

    def test_changed_source_is_rejected_before_model_call(self):
        media.source_path(self.job).write_bytes(b'replaced')
        with patch('apps.video_analysis.media.analyze_shot') as model:
            analyze_video(str(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'failed')
        model.assert_not_called()

    def test_model_call_sends_multiple_images_and_sanitizes_credentials(self):
        self.ready()
        shot = self.job.shots[0]
        directory = media.shot_directory(self.job, shot)
        directory.mkdir(parents=True)
        shot['frames'] = []
        for index in range(3):
            name = f'{index:02d}.jpg'
            (directory / name).write_bytes(b'image')
            shot['frames'].append({'index': index, 'file': name, 'seconds': index / 2})
        with patch('requests.post') as post:
            response = post.return_value.__enter__.return_value
            response.json.return_value = {'choices': [{'message': {'content': json.dumps({
                'scene_description': '人物', 'image_prompt': '人物', 'camera_movement': None,
                'action': None, 'uncertainties': ['动作不可确定']})}}]}
            result = media.analyze_shot(self.job, shot)
        self.assertIsNone(result['action'])
        content = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertEqual(sum(x['type'] == 'image_url' for x in content), 3)
        log = ModelUsageLog.objects.get()
        self.assertNotIn('private-secret', json.dumps(log.request_data))
        self.assertNotIn('data:image/jpeg;base64', json.dumps(log.request_data))

    def test_upstream_errors_do_not_expose_secrets(self):
        self.ready()
        with patch('requests.post', side_effect=RuntimeError('private-secret https://upstream.invalid/secret')):
            with self.assertRaises(ValidationError) as raised:
                media.analyze_shot(self.job, self.job.shots[0])
        self.assertNotIn('private-secret', str(raised.exception))
        self.assertNotIn('upstream.invalid', str(raised.exception))

    def test_project_delete_with_imported_sources(self):
        self.ready()
        services.import_candidate(self.user, self.project.pk, self.job.pk, self.payload())
        with self.captureOnCommitCallbacks(execute=True):
            self.project.delete()
        self.assertEqual(VideoStoryboardSource.objects.count(), 0)
        self.assertFalse(media.source_path(self.job).exists())

    def test_import_is_visible_through_existing_stage_api(self):
        self.ready()
        imported = services.import_candidate(self.user, self.project.pk, self.job.pk, self.payload())
        response = self.client.get(reverse('project-stages', args=[self.project.pk]))
        self.assertEqual(response.status_code, 200)
        stage = next(s for s in response.data if s['stage_type'] == 'storyboard')
        self.assertEqual(stage['domain_data']['storyboards'][0]['id'], imported['storyboard_ids'][0])

    def test_model_change_prevents_mixed_analysis(self):
        self.ready()
        self.job.facts['model'] = media.provider_snapshot(self.provider)
        self.provider.model_name = 'different-model'
        self.provider.save()
        self.job.provider = self.provider
        with self.assertRaises(ValidationError):
            media.analyze_shot(self.job, self.job.shots[0])

    def test_stale_worker_cannot_publish_over_retry(self):
        from apps.video_analysis.tasks import persist
        token = uuid.uuid4()
        self.job.status, self.job.run_token = 'running', uuid.uuid4()
        self.job.save()
        with self.assertRaises(RuntimeError):
            persist(self.job, token, shots=[{'id': 'stale'}])
        self.job.refresh_from_db()
        self.assertEqual(self.job.shots, [])

    def test_segmentation_split_is_versioned_and_does_not_dispatch_inference(self):
        self.ready()
        new_id = str(uuid.uuid4())
        payload = {'schema_version': 1, 'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job),
            'document': {'shots': [
                {'id': self.shot_id, 'start_seconds': 0.0, 'end_seconds': 1.0},
                {'id': new_id, 'start_seconds': 1.0, 'end_seconds': 2.5},
            ]}}
        with patch('apps.video_analysis.services.dispatch') as dispatch:
            first = services.update_segmentation(self.user, self.project.pk, self.job.pk, payload)
            self.assertEqual(first, services.update_segmentation(self.user, self.project.pk, self.job.pk, payload))
            dispatch.assert_not_called()
        self.assertEqual([s['status'] for s in first['shots']], ['pending', 'pending'])
        self.assertEqual(first['candidate']['shots'][0]['image_prompt'], '')
        self.assertEqual(first['shots'][0]['id'], self.shot_id)
        self.assertNotEqual(media.shot_directory(self.job, self.job.shots[0]), media.shot_directory(self.job, first['shots'][0]))

    def test_segmentation_rejects_gaps_and_changes_to_imported_source(self):
        self.ready()
        payload = {'schema_version': 1, 'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job),
            'document': {'shots': [{'id': self.shot_id, 'start_seconds': 0.2, 'end_seconds': 2.5}]}}
        with self.assertRaises(ValidationError):
            services.update_segmentation(self.user, self.project.pk, self.job.pk, payload)
        services.import_candidate(self.user, self.project.pk, self.job.pk, self.payload())
        payload['document']['shots'] = [{'id': str(uuid.uuid4()), 'start_seconds': 0.0, 'end_seconds': 2.5}]
        with self.assertRaises(ValidationError):
            services.update_segmentation(self.user, self.project.pk, self.job.pk, payload)

    def test_timestamp_transcript_crosses_shots_without_duplicated_narration(self):
        self.ready()
        second_id, segment_id = str(uuid.uuid4()), str(uuid.uuid4())
        self.job.status = 'queued'
        self.job.shots[0].update(end_seconds=1.0, status='pending')
        self.job.shots.append({**copy.deepcopy(self.job.shots[0]), 'id': second_id, 'start_seconds': 1.0, 'end_seconds': 2.5})
        self.job.facts['transcription'] = {'status': 'completed', 'segments': [
            {'id': segment_id, 'start_seconds': 0.9, 'end_seconds': 1.4, 'text': '跨镜头的一句话'}]}
        self.job.candidate = {}
        self.job.save()
        with patch('apps.video_analysis.media.extract_frames', return_value=[]), patch(
            'apps.video_analysis.media.analyze_shot', return_value={'scene_description': 'a', 'image_prompt': 'b'}):
            analyze_video(str(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual([s['transcript_ids'] for s in self.job.shots], [[segment_id], [segment_id]])
        self.assertEqual([r['narration_text'] for r in self.job.candidate['shots']], ['跨镜头的一句话', ''])

    @override_settings(MEDIA_WHISPER_EXECUTABLE='', MEDIA_WHISPER_MODEL='')
    def test_optional_transcription_reports_missing_dependency_and_silent_input(self):
        self.job.facts = {'has_audio': True}
        self.assertEqual(media.transcribe(self.job)['status'], 'unavailable')
        self.job.facts['has_audio'] = False
        self.assertEqual(media.transcribe(self.job)['status'], 'no_audio')

    @override_settings(MEDIA_WHISPER_EXECUTABLE='whisper-cli', MEDIA_WHISPER_MODEL='local.bin')
    def test_whisper_json_uses_milliseconds_and_validates_bounds(self):
        self.job.facts = {'has_audio': True, 'duration_seconds': 2.5}
        def execute(command, **kwargs):
            if command[0] == 'whisper-cli':
                path = Path(command[command.index('-of') + 1]).with_suffix('.json')
                path.write_text(json.dumps({'transcription': [{'offsets': {'from': 100, 'to': 1600}, 'text': '台词'}]}))
            return b''
        with patch('apps.video_analysis.media.run', side_effect=execute), patch('apps.video_analysis.media.executable', return_value='ffmpeg'):
            result = media.transcribe(self.job)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['segments'][0]['start_seconds'], 0.1)
        self.assertEqual(result['segments'][0]['end_seconds'], 1.6)


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and FFprobe required')
class RealMediaTests(TestCase):
    """Synthetic silent color frames exercise the actual detector/decoder, with no model/network calls."""

    def test_two_shots_and_real_multiframe_extraction(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory, override_settings(VIDEO_ANALYSIS_ROOT=directory):
            provider = SimpleNamespace(pk=uuid.uuid4(), model_name='test', api_url='https://example.invalid', extra_config={})
            job = SimpleNamespace(pk=uuid.uuid4(), source_extension='.mp4', provider=provider)
            path = media.source_path(job)
            path.parent.mkdir()
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=160x120:r=25:d=1',
                '-f', 'lavfi', '-i', 'color=c=blue:s=160x120:r=25:d=1', '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0[v]',
                '-map', '[v]', '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)], check=True, timeout=30)
            job.source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
            job.facts = media.inspect(job)
            shots = media.detect_shots(job)
            self.assertEqual(len(shots), 2)
            self.assertAlmostEqual(shots[0]['end_seconds'], 1.0, delta=0.05)
            self.assertEqual(shots[-1]['end_seconds'], job.facts['duration_seconds'])
            frames = media.extract_frames(job, shots[0])
            self.assertEqual(len(frames), 3)
            self.assertTrue(all(shots[0]['start_seconds'] <= f['seconds'] < shots[0]['end_seconds'] for f in frames))
            preview = media.preview(job, shots[0])
            self.assertGreater(preview.stat().st_size, 100)
            probe = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(preview)],
                capture_output=True, check=True, timeout=10).stdout)
            self.assertEqual([s['codec_type'] for s in probe['streams']], ['video'])
