import base64
import copy
import io
import json
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.content.models import GeneratedImage, GeneratedVideo, Storyboard
from apps.models.models import ModelProvider
from apps.projects.storyboard_state import patch_storyboard, read_storyboards
from apps.video_analysis import characters, creative, media, remake_media, services
from apps.video_analysis.creative_tasks import Cancelled, checkpoint, execute_creative, invoke
from apps.video_analysis.models import VideoCreativeRun
from apps.video_analysis.tests.test_analysis import AnalysisTests
from apps.workflows.state_service import StateConflict


class CreativeTests(APITestCase):
    setUp = AnalysisTests.setUp
    ready = AnalysisTests.ready

    def configure(self):
        self.ready()
        self.job.characters = {'characters': [], 'reviewed': True}
        self.job.save()
        self.image = ModelProvider.objects.create(name='reference-image', provider_type='text2image',
            model_name='image', api_url='https://example.invalid/images', api_key='secret',
            extra_config={'supports_reference_images': True})
        self.video = ModelProvider.objects.create(name='silent-video', provider_type='image2video',
            model_name='silent', api_url='https://example.invalid/videos', api_key='secret',
            executor_class=creative.SILENT_VIDEO_EXECUTOR, extra_config={'supported_durations': [5, 10]})

    def role(self, identity=None):
        return {'id': identity or str(uuid.uuid4()), 'name': '主角', 'description': '红衣短发人物',
                'replacement_description': '', 'shot_ids': [self.shot_id], 'confirmed': True, 'uncertainties': []}

    def submit_payload(self):
        return {'kind': 'remake', 'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job),
            'storyboard_revision': read_storyboards(self.user, self.project.pk)['revision'],
            'confirm_generation': True, 'image_provider_id': str(self.image.pk), 'video_provider_id': str(self.video.pk),
            'clip_duration_seconds': 5, 'style': '水彩'}

    def submit(self, payload=None):
        with patch('apps.video_analysis.creative.dispatch'), patch('apps.video_analysis.media.executable', return_value='ffmpeg'):
            receipt = creative.submit(self.user, self.project.pk, self.job.pk, 'remake', payload or self.submit_payload())
        return VideoCreativeRun.objects.get(pk=receipt['id'])

    def test_character_state_schema_permissions_version_and_idempotency(self):
        self.ready()
        payload = {'schema_version': 1, 'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job),
                   'document': {'characters': [self.role()], 'reviewed': True}}
        first = characters.save(self.user, self.project.pk, self.job.pk, payload)
        self.assertEqual(first, characters.save(self.user, self.project.pk, self.job.pk, payload))
        payload['request_id'] = str(uuid.uuid4())
        with self.assertRaises(StateConflict):
            characters.save(self.user, self.project.pk, self.job.pk, payload)
        self.client.force_authenticate(self.other)
        url = reverse('video-analysis-characters', kwargs={'project_id': self.project.pk, 'job_id': self.job.pk})
        self.assertEqual(self.client.put(url, payload, format='json').status_code, 404)

    def test_character_references_and_confirmation_are_validated(self):
        self.ready()
        for field, invalid in [('shot_ids', [str(uuid.uuid4())]), ('confirmed', 'yes'), ('id', 'x'), ('name', '')]:
            role = self.role()
            role[field] = invalid
            with self.assertRaises(ValidationError):
                characters.validate(self.job, {'characters': [role], 'reviewed': True})

    def test_visual_normalization_proposes_unconfirmed_stable_identity(self):
        self.ready()
        role = self.role()
        raw = {k: v for k, v in role.items() if k not in ('confirmed', 'replacement_description')}
        shot = self.job.shots[0]
        shot['frames'] = [{'index': 0, 'file': '00.jpg', 'seconds': 0.5}]
        directory = media.shot_directory(self.job, shot)
        directory.mkdir(parents=True)
        (directory / '00.jpg').write_bytes(b'jpeg')
        with patch('requests.post') as post:
            post.return_value.__enter__.return_value.json.return_value = {
                'choices': [{'message': {'content': json.dumps({'characters': [raw]})}}]}
            result = characters.infer(self.job, lambda: None)
            content = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertTrue(any(x['type'] == 'image_url' for x in content))
        self.assertEqual(result['characters'][0]['id'], role['id'])
        self.assertFalse(result['characters'][0]['confirmed'])
        self.assertFalse(result['reviewed'])

    def test_normalizer_rejects_hallucinated_shots(self):
        self.ready()
        shot = self.job.shots[0]
        shot['frames'] = [{'index': 0, 'file': '00.jpg', 'seconds': 0.5}]
        directory = media.shot_directory(self.job, shot)
        directory.mkdir(parents=True)
        (directory / '00.jpg').write_bytes(b'jpeg')
        role = self.role()
        role['shot_ids'] = [str(uuid.uuid4())]
        raw = {k: v for k, v in role.items() if k not in ('confirmed', 'replacement_description')}
        with patch('requests.post') as post:
            post.return_value.__enter__.return_value.json.return_value = {
                'choices': [{'message': {'content': json.dumps({'characters': [raw]})}}]}
            with self.assertRaises(ValidationError):
                characters.infer(self.job, lambda: None)

    def test_role_task_stale_analysis_does_not_overwrite(self):
        self.ready()
        with patch('apps.video_analysis.creative.dispatch'):
            result = creative.submit(self.user, self.project.pk, self.job.pk, 'characters', {
                'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job)})
        self.job.candidate['shots'][0]['image_prompt'] = 'changed'
        self.job.save()
        with patch('apps.video_analysis.characters.infer', return_value={'characters': [], 'reviewed': False}):
            execute_creative(result['id'])
        run = VideoCreativeRun.objects.get(pk=result['id'])
        self.assertEqual(run.status, 'failed')
        self.job.refresh_from_db()
        self.assertEqual(self.job.characters, {})

    def test_remake_requires_review_confirmed_roles_and_explicit_generation(self):
        self.configure()
        payload = self.submit_payload()
        payload['confirm_generation'] = False
        with self.assertRaises(ValidationError):
            self.submit(payload)
        self.job.characters = {'characters': [self.role()], 'reviewed': False}
        self.job.save()
        with self.assertRaises(ValidationError):
            self.submit()
        self.job.characters['reviewed'] = True
        self.job.characters['characters'][0]['confirmed'] = False
        self.job.save()
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertFalse(Storyboard.objects.exists())

    def test_remake_atomic_import_idempotency_and_frozen_inputs(self):
        self.configure()
        payload = self.submit_payload()
        run = self.submit(payload)
        original = self.submit(payload)
        self.assertEqual(run.pk, original.pk)
        self.assertEqual(Storyboard.objects.count(), 1)
        self.assertEqual(run.snapshot['characters'], self.job.characters)
        self.assertTrue(run.snapshot['silent'])
        self.assertEqual(run.snapshot['storyboards'][0]['duration_seconds'], 2.5)
        payload['style'] = 'changed'
        with self.assertRaises(StateConflict):
            self.submit(payload)

    def test_remake_invalid_models_duration_and_old_storyboard_revision(self):
        self.configure()
        payload = self.submit_payload()
        payload['clip_duration_seconds'] = 6
        with self.assertRaises(ValidationError):
            self.submit(payload)
        payload['clip_duration_seconds'] = 5
        payload['storyboard_revision'] = 'old'
        with self.assertRaises(StateConflict):
            self.submit(payload)
        self.video.executor_class = 'core.ai_client.image2video_client.VideoGeneratorClient'
        self.video.save()
        with self.assertRaises(ValidationError):
            self.submit()

    def test_active_run_prevents_other_creative_commands(self):
        self.configure()
        self.submit()
        with self.assertRaises(StateConflict):
            self.submit()
        with self.assertRaises(StateConflict):
            creative.submit(self.user, self.project.pk, self.job.pk, 'characters', {
                'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job)})

    def test_paid_request_unknown_result_is_not_resubmitted(self):
        self.configure()
        run = self.submit()
        run.status = 'running'
        run.save()
        with self.assertRaises(RuntimeError):
            invoke(run, 'image:test', lambda: (_ for _ in ()).throw(RuntimeError('lost connection')))
        run.refresh_from_db()
        self.assertEqual(run.progress['inflight'], 'image:test')
        with self.assertRaises(ValidationError):
            invoke(run, 'image:test', lambda: self.fail('must not regenerate'))

    def test_known_supplier_output_is_reused_without_paid_call(self):
        self.configure()
        run = self.submit()
        run.status = 'running'
        run.progress = {'provider_outputs': {'image:test': 'https://example.invalid/generated.png'}}
        run.save()
        self.assertEqual(invoke(run, 'image:test', lambda: self.fail('duplicate charge')),
                         'https://example.invalid/generated.png')
        self.assertNotIn('provider_outputs', creative.present(run)['progress'])

    def test_old_worker_is_fenced_after_recovery(self):
        self.configure()
        run = self.submit()
        run.status, run.run_token = 'running', uuid.uuid4()
        run.save()
        VideoCreativeRun.objects.filter(pk=run.pk).update(run_token=uuid.uuid4())
        with self.assertRaises(Cancelled):
            checkpoint(run, phase='stale')
        run.refresh_from_db()
        self.assertNotEqual(run.phase, 'stale')

    def test_account_revocation_stops_future_calls(self):
        self.configure()
        run = self.submit()
        run.status = 'running'
        run.save()
        self.user.is_active = False
        self.user.save()
        with self.assertRaises(Cancelled):
            checkpoint(run)

    def test_cancel_and_recover_do_not_retry_inflight(self):
        self.configure()
        run = self.submit()
        result = creative.control(self.user, self.project.pk, self.job.pk, run.pk, 'cancel')
        self.assertEqual(result['status'], 'cancelled')
        run.status = 'running'
        run.progress = {'inflight': 'video:test'}
        run.save()
        VideoCreativeRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(minutes=31))
        result = creative.control(self.user, self.project.pk, self.job.pk, run.pk, 'recover')
        self.assertEqual(result['status'], 'needs_review')
        with self.assertRaises(StateConflict):
            creative.control(self.user, self.project.pk, self.job.pk, run.pk, 'resume')

    def test_storyboard_cross_edit_stops_run_before_generation(self):
        self.configure()
        run = self.submit()
        row = run.snapshot['storyboards'][0]
        state = read_storyboards(self.user, self.project.pk)
        patch_storyboard(self.user, self.project.pk, row['id'], {'image_prompt': 'UI edit'},
                         base_revision=state['revision'], request_id='ui-edit')
        with patch('apps.video_analysis.creative_tasks.image_generation') as generate:
            execute_creative(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, 'failed')
        generate.assert_not_called()

    def test_media_and_control_isolated_by_project_owner(self):
        self.configure()
        run = self.submit()
        args = {'project_id': self.project.pk, 'job_id': self.job.pk, 'run_id': run.pk}
        self.client.force_authenticate(self.other)
        url = reverse('video-analysis-control', kwargs=args)
        self.assertEqual(self.client.post(url, {'action': 'cancel'}, format='json').status_code, 404)
        url = reverse('video-analysis-creative-media', kwargs={**args, 'filename': 'film.mp4'})
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_segmentation_changes_invalidate_character_confirmation(self):
        self.ready()
        self.job.characters = {'characters': [self.role()], 'reviewed': True}
        self.job.save()
        result = services.update_segmentation(self.user, self.project.pk, self.job.pk, {
            'schema_version': 1, 'request_id': str(uuid.uuid4()), 'base_revision': services.revision(self.job),
            'document': {'shots': [
                {'id': self.shot_id, 'start_seconds': 0, 'end_seconds': 1},
                {'id': str(uuid.uuid4()), 'start_seconds': 1, 'end_seconds': 2.5},
            ]}})
        self.assertFalse(result['characters']['reviewed'])
        self.assertFalse(result['characters']['characters'][0]['confirmed'])

    def test_automatic_normalization_is_queued_after_analysis_only_when_requested(self):
        from apps.video_analysis.tasks import analyze_video
        self.ready()
        self.job.status = 'queued'
        self.job.options = {'normalize_characters': True}
        self.job.save()
        with patch('apps.video_analysis.creative.submit', return_value={}) as submit:
            analyze_video(str(self.job.pk))
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args[3], 'characters')

    def test_cancelled_run_does_not_start_generation(self):
        self.configure()
        run = self.submit()
        creative.control(self.user, self.project.pk, self.job.pk, run.pk, 'cancel')
        with patch('apps.video_analysis.creative_tasks.image_generation') as generate:
            execute_creative(str(run.pk))
        generate.assert_not_called()

    def test_failed_materialization_reuses_saved_provider_response_on_resume(self):
        self.configure()
        run = self.submit()
        with (patch('apps.video_analysis.creative_tasks.image_generation', return_value='data:image/png;base64,eA=='),
              patch('apps.video_analysis.remake_media.image_file', side_effect=ValidationError('文件未保存'))):
            execute_creative(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, 'failed')
        self.assertFalse(run.progress.get('inflight'))
        with patch('apps.video_analysis.creative.dispatch'):
            creative.control(self.user, self.project.pk, self.job.pk, run.pk, 'resume')
        with (patch('apps.video_analysis.creative_tasks.image_generation') as regenerate,
              patch('apps.video_analysis.remake_media.image_file', side_effect=ValidationError('仍不可用'))):
            execute_creative(str(run.pk))
        regenerate.assert_not_called()

    @skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_full_silent_film_reuses_character_reference_and_persists_domain_results(self):
        from PIL import Image
        self.configure()
        self.job.characters = {'characters': [self.role()], 'reviewed': True}
        self.job.save()
        run = self.submit()
        image = io.BytesIO()
        Image.new('RGB', (160, 120), 'red').save(image, format='PNG')
        uri = 'data:image/png;base64,' + base64.b64encode(image.getvalue()).decode()
        clip = Path(self.directory.name) / 'source-generated.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=160x120:r=25:d=1',
                        '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(clip)], check=True, timeout=20)
        def generated_video(**kwargs):
            self.assertIs(kwargs['generate_audio'], False)
            self.assertTrue(kwargs['image_uri'].startswith('data:image/png;base64,'))
            return {'success': True, 'data': [{'url': '/storage/source-generated.mp4'}]}
        with override_settings(STORAGE_ROOT=self.directory.name), patch(
            'apps.video_analysis.creative_tasks.image_generation', return_value=uri
        ) as generate, patch('apps.video_analysis.creative_tasks.create_ai_client_for_user',
                             return_value=SimpleNamespace(_generate_video=generated_video)):
            execute_creative(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, 'completed', run.error)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(len(generate.call_args_list[1].args[3]), 1)
        self.assertFalse(run.progress['film']['has_audio'])
        self.assertAlmostEqual(run.progress['film']['duration_seconds'], 2.5, delta=0.1)
        self.assertEqual(GeneratedImage.objects.count(), 1)
        self.assertEqual(GeneratedVideo.objects.count(), 1)
        self.assertEqual(GeneratedVideo.objects.get().duration, 1.0)
        response = self.client.get(reverse('video-analysis-creative-media', kwargs={
            'project_id': self.project.pk, 'job_id': self.job.pk, 'run_id': run.pk, 'filename': 'film.mp4'}))
        self.assertEqual(response.status_code, 200)
        response.close()
