import tempfile
import uuid
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase
from django.http import Http404

from apps.agent.models import WorkspaceSession
from apps.content.models import Storyboard
from apps.projects.models import Project, ProjectAssetBinding
from apps.prompts.models import GlobalVariable
from apps.video_analysis import characters, integration, remake_media, services
from apps.video_analysis.models import VideoCreativeRun
from apps.video_analysis.tests import test_analysis
from apps.workflows.models import WorkflowCanvas, WorkflowComposition
from apps.workflows.state_service import StateConflict


class WorkflowIntegrationTests(APITestCase):
    ready = test_analysis.AnalysisTests.ready

    def setUp(self):
        test_analysis.AnalysisTests.setUp(self)
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        settings = override_settings(AGENT_WORKSPACE_ROOT=self.workspace.name, MEDIA_ROOT=self.directory.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.canvas = WorkflowCanvas.objects.create(name='项目剪辑', project=self.project, created_by=self.user)
        self.ready()
        self.storyboard = Storyboard.objects.create(project=self.project, sequence_number=1,
            scene_description='人物', image_prompt='人物', duration_seconds=2.5)
        self.run = VideoCreativeRun.objects.create(job=self.job, kind='remake', request_id=uuid.uuid4(),
            fingerprint='x', status='completed', snapshot={'aspect_ratio': '16:9', 'storyboards': [
                {'id': str(self.storyboard.pk), 'sequence_number': 1, 'duration_seconds': 2.5}]},
            progress={'film': {'file': 'film.mp4'}})
        (remake_media.directory(self.run) / 'clip-0000.mp4').write_bytes(b'local-clip')

    def payload(self):
        return {'request_id': str(uuid.uuid4()), 'canvas_id': str(self.canvas.pk), 'base_revision': 0}

    def test_send_to_editor_saves_shared_timeline_and_retries_original_receipt(self):
        payload = self.payload()
        first = integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk, payload)
        second = integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk, payload)
        self.assertEqual(first, second)
        document = WorkflowComposition.objects.get(canvas=self.canvas).document
        self.assertEqual(len(document['clips']), 1)
        self.assertEqual(document['clips'][0]['storyboardId'], str(self.storyboard.pk))
        self.assertEqual(document['clips'][0]['out'], 2.5)
        self.assertEqual(document['assets'][0]['source']['type'], 'workspace_file')
        self.assertTrue(document['tracks'][0]['muted'])
        self.assertEqual(WorkspaceSession.objects.filter(project=self.project).count(), 1)

    def test_preserves_existing_clips_and_appends_after_timeline_end(self):
        from apps.workflows.composition_service import save_composition
        save_composition(self.user, self.canvas.pk, {'schema_version': 1, 'request_id': 'existing', 'base_revision': 0,
            'document': {'name': '已有剪辑', 'portrait': False, 'tracks': [{'id': 'text', 'type': 'text', 'name': '字幕', 'muted': False}],
                'assets': [], 'clips': [{'id': 'original', 'kind': 'text', 'trackId': 'text', 'start': 0, 'in': 0, 'out': 3, 'text': '原字幕'}]}}, creating=True)
        payload = {**self.payload(), 'base_revision': 1}
        integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk, payload)
        document = WorkflowComposition.objects.get(canvas=self.canvas).document
        self.assertEqual(document['clips'][0]['text'], '原字幕')
        self.assertEqual(document['clips'][1]['start'], 3)

    def test_conflict_writes_no_workspace_files_and_cross_project_is_rejected(self):
        with self.assertRaises(StateConflict):
            integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk,
                {**self.payload(), 'base_revision': 5})
        self.assertFalse(WorkspaceSession.objects.filter(project=self.project).exists())
        foreign = Project.objects.create(name='其他项目', user=self.user)
        canvas = WorkflowCanvas.objects.create(name='其他画布', project=foreign, created_by=self.user)
        with self.assertRaises(Http404):
            integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk,
                {**self.payload(), 'canvas_id': str(canvas.pk)})

    def test_second_new_request_cannot_duplicate_run_on_same_timeline(self):
        integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk, self.payload())
        with self.assertRaises(StateConflict):
            integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk,
                {**self.payload(), 'base_revision': 1})
        self.assertEqual(len(WorkflowComposition.objects.get(canvas=self.canvas).document['clips']), 1)

    def test_timeline_rollback_keeps_source_recoverable_with_original_request(self):
        payload = self.payload()
        with patch('apps.video_analysis.integration.save_composition', side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):
                integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk, payload)
        self.assertFalse(WorkflowComposition.objects.filter(canvas=self.canvas).exists())
        result = integration.adopt_timeline(self.user, self.project.pk, self.job.pk, self.run.pk, payload)
        self.assertTrue(result['saved'])

    def test_role_can_reference_only_accessible_bound_project_images(self):
        asset = GlobalVariable.objects.create(key='hero', value='hero', description='主角', variable_type='image',
            scope='user', created_by=self.user, image_file=SimpleUploadedFile('hero.png', b'image'))
        role = {'id': str(uuid.uuid4()), 'name': '主角', 'description': '人物', 'replacement_description': '',
                'shot_ids': [self.shot_id], 'confirmed': True, 'uncertainties': [], 'asset_id': str(asset.pk)}
        with self.assertRaises(Http404):
            characters.validate(self.job, {'characters': [role], 'reviewed': True})
        ProjectAssetBinding.objects.create(project=self.project, asset=asset)
        self.assertEqual(characters.validate(self.job, {'characters': [role], 'reviewed': True})['characters'][0]['asset_id'], str(asset.pk))
        foreign = GlobalVariable.objects.create(key='foreign', variable_type='image', scope='user', created_by=self.other,
                                               image_file=SimpleUploadedFile('other.png', b'image'))
        ProjectAssetBinding.objects.create(project=self.project, asset=foreign)
        role['asset_id'] = str(foreign.pk)
        with self.assertRaises(Http404):
            characters.validate(self.job, {'characters': [role], 'reviewed': True})
