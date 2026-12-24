"""Production state linking, immutable provenance and honest delivery checks."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from apps.agent.models import WorkspaceSession
from apps.agent.services import workspace
from apps.content.models import Storyboard, GeneratedImage, GeneratedVideo, CameraMovement
from apps.projects.models import Project
from apps.projects.storyboard_state import read_storyboards
from apps.workflows.composition_service import save_composition
from apps.workflows.models import WorkflowCanvas, WorkflowCompositionChange
from apps.workflows.production_continuity import storyboard_version
from .test_compositions import DOCUMENT


class ProductionContinuityTests(APITransactionTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        setting = override_settings(AGENT_WORKSPACE_ROOT=Path(self.tmp.name))
        setting.enable(); self.addCleanup(setting.disable)
        expiry = patch('apps.workflows.views._service_expired', return_value=False)
        expiry.start(); self.addCleanup(expiry.stop)
        self.user = get_user_model().objects.create_user(username='continuity')
        self.other = get_user_model().objects.create_user(username='foreign')
        self.project = Project.objects.create(user=self.user, name='Series episode')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Canvas')
        self.shot = Storyboard.objects.create(project=self.project, sequence_number=1,
            scene_description='room', narration_text='hello', image_prompt='sunset')
        self.second = Storyboard.objects.create(project=self.project, sequence_number=2,
            scene_description='garden', narration_text='world', image_prompt='morning')
        self.session = WorkspaceSession.objects.create(user=self.user, project=self.project)
        self.client.force_authenticate(self.user)
        self.base = f'/api/v1/workflows/canvases/{self.canvas.pk}/'

    def test_layer_render_command_replays_owned_artifact(self):
        from uuid import uuid4
        from apps.agent.models import WorkspaceFileCommit

        payload = {'request_id': str(uuid4()), 'base_revision': self.canvas.edit_revision,
                   'workspace_id': str(self.session.pk),
                   'document': {'schema_version': 1, 'width': 8, 'height': 8, 'layers': []}}
        endpoint = self.base + 'render-layers/'
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool
        from apps.workflows import state_auth

        scope = f'linknow:studio_chat:{self.project.pk}:{self.canvas.pk}'
        run_id = uuid4().hex
        state_auth.activate(self.user.pk, scope, run_id)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload',
                   return_value={'user_id': self.user.pk, 'scope_key': scope,
                                 'ui_context': {'canvas_id': str(self.canvas.pk)}}):
            token = state_auth.issue_token(self.user, self.canvas.pk, scope, run_id)
        catalog = call_tool('workflow.list_layer_assets', {'state_token': token})
        self.assertEqual(catalog['workspace_ids'], [str(self.session.pk)])
        payload['base_revision'] = catalog['revision']
        artifact = call_tool('workflow.render_layers', {**payload, 'state_token': token})
        response = self.client.post(endpoint, payload, format='json')
        self.assertEqual(response.data, artifact)
        state_auth.revoke(self.user.pk, scope, run_id)
        with self.assertRaises(MCPToolError):
            call_tool('workflow.render_layers', {**payload, 'state_token': token})
        self.assertEqual(response.status_code, 200, response.data)
        handle, version = workspace.open_file(self.session, response.data['path'])
        with handle:
            self.assertEqual(handle.read(8), bytes.fromhex('89504e470d0a1a0a'))
        self.assertEqual(response.data['version'], version)
        self.assertEqual(self.client.post(endpoint, payload, format='json').data, response.data)
        payload['document']['width'] = 16
        self.assertEqual(self.client.post(endpoint, payload, format='json').status_code, 409)
        self.assertEqual(WorkspaceFileCommit.objects.filter(session=self.session).count(), 1)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(endpoint, payload, format='json').status_code, 404)

    def asset_catalog(self):
        response = self.client.get(self.base + 'composition/assets/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['assets']

    def save(self, document=None):
        return save_composition(self.user, self.canvas.pk, {'schema_version': 1,
            'base_revision': 0, 'request_id': 'first', 'document': document or deepcopy(DOCUMENT)}, creating=True)

    def test_project_video_has_stable_source_but_no_fabricated_input_version_or_duration(self):
        image = GeneratedImage.objects.create(storyboard=self.shot, image_url='/storage/image/a.png')
        camera = CameraMovement.objects.create(storyboard=self.shot)
        video = GeneratedVideo.objects.create(storyboard=self.shot, image=image, camera_movement=camera,
            status='completed', duration=12, video_url='/storage/video/a.mp4')
        asset = self.asset_catalog()[0]
        self.assertEqual(asset['source']['storyboard_id'], str(self.shot.pk))
        self.assertNotIn('storyboard_version', asset['source'])
        self.assertNotIn('duration', asset)
        self.shot.sequence_number = 3; self.shot.save()
        reordered = self.asset_catalog()[0]
        self.assertEqual(asset['id'], reordered['id'])
        self.assertEqual(asset['source'], reordered['source'])
        video.status = 'failed'; video.save()
        self.assertEqual(self.asset_catalog(), [])

    def test_layer_images_require_current_project_catalog_version(self):
        from io import BytesIO
        from PIL import Image
        from rest_framework.exceptions import ValidationError
        from apps.workflows.layer_document import read_layer_images, render_layer_png
        from apps.workflows.production_continuity import workspace_assets

        buffer = BytesIO()
        Image.new('RGB', (2, 2), 'red').save(buffer, format='PNG')
        data = buffer.getvalue()
        file = workspace.write_file(self.session, 'layer.png', [data], '')
        self.assertEqual(workspace_assets(self.canvas), [])
        asset, = workspace_assets(self.canvas, kinds=('image',))
        document = {'schema_version': 1, 'width': 2, 'height': 2, 'layers': [{
            'id': 'layer', 'name': 'Image', 'type': 'image', 'visible': True,
            'x': 0, 'y': 0, 'scale': 1, 'width': 2, 'height': 2, 'asset_id': asset['id'],
        }]}
        user = self.canvas.created_by
        self.assertEqual(read_layer_images(user, self.canvas.pk, document), {asset['id']: data})
        document['width'] = 8
        document['height'] = 8
        document['layers'].append({
            'id': 'stroke', 'name': 'Stroke', 'type': 'brush', 'visible': True,
            'x': 0, 'y': 0, 'scale': 1, 'color': '#0000ff', 'size': 1,
            'points': [{'x': 0, 'y': 0}, {'x': 4, 'y': 0}],
        })
        with Image.open(BytesIO(render_layer_png(user, self.canvas.pk, document))) as output:
            self.assertEqual(output.size, (8, 8))
            self.assertEqual(output.getpixel((1, 0)), (0, 0, 255, 255))
            self.assertEqual(output.getpixel((1, 1)), (255, 0, 0, 255))
            self.assertEqual(output.getpixel((7, 7)), (0, 0, 0, 0))
        workspace.write_file(self.session, 'layer.png', [data], file['version'])
        with self.assertRaises(ValidationError):
            read_layer_images(user, self.canvas.pk, document)

    def test_workspace_file_is_versioned_and_scanned_once_for_shared_sessions(self):
        workspace.write_file(self.session, 'sample.webm', [b'video'], '')
        WorkspaceSession.objects.create(user=self.user, project=self.project)
        assets = self.asset_catalog()
        self.assertEqual(len(assets), 1)
        asset = assets[0]
        self.assertEqual(asset['source']['type'], 'workspace_file')
        response = self.client.get(asset['url'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'video')
        response.close()
        workspace.write_file(self.session, 'sample.webm', [b'new video'], asset['source']['version'])
        self.assertEqual(self.client.get(asset['url']).status_code, 409)
        self.assertNotEqual(asset['id'], self.asset_catalog()[0]['id'])

    def test_background_render_publishes_one_artifact(self):
        from uuid import uuid4
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool
        from apps.workflows import state_auth
        from apps.workflows.composition_render import run_render

        document = deepcopy(DOCUMENT)
        document['clips'] = document['clips'][2:]
        saved = save_composition(self.user, self.canvas.pk, {
            'schema_version': 1, 'base_revision': 0, 'request_id': 'create-render',
            'document': document,
        }, creating=True)
        endpoint = self.base + 'composition/renders/'
        payload = {'workspace_id': str(self.session.pk), 'request_id': str(uuid4()),
                   'format': 'webm', 'base_revision': saved['revision'],
                   'requirements': {'duration_seconds': 5, 'width': 720, 'require_audio': True}}
        scope, run_id = 'composition-render-test', uuid4().hex
        state_auth.activate(self.user.pk, scope, run_id)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload',
                   return_value={'user_id': self.user.pk, 'scope_key': scope,
                                 'ui_context': {'canvas_id': str(self.canvas.pk)}}):
            token = state_auth.issue_token(self.user, self.canvas.pk, scope, run_id)
        args = {**payload, 'state_token': token}
        with patch('apps.workflows.tasks.execute_composition_render.delay') as publish:
            receipt = call_tool('workflow.render_composition', args)
        self.assertEqual(receipt['status'], 'queued')
        identity = receipt['id']
        publish.assert_called_once_with(identity)
        with patch('apps.workflows.composition_render.render_composition', return_value=[b'fixture']) as render:
            run_render(identity)
            run_render(identity)
        render.assert_called_once()
        from apps.workflows.models import CompositionRender

        legacy_job = CompositionRender.objects.get(pk=identity)
        legacy_job.result.pop('workspace_id', None)
        legacy_job.save(update_fields=['result'])
        detail = self.client.get(f'{endpoint}{identity}/')
        self.assertEqual(detail.data['status'], 'completed', detail.data)
        self.assertEqual(detail.data['result']['workspace_id'], str(self.session.pk))
        self.assertEqual(detail.data['result']['composition_revision'], saved['revision'])
        query = {'state_token': token, 'render_id': identity}
        self.assertEqual(call_tool('workflow.read_composition_render', query), detail.data)
        state_auth.revoke(self.user.pk, scope, run_id)
        with self.assertRaises(MCPToolError):
            call_tool('workflow.read_composition_render', query)
        with self.assertRaises(MCPToolError):
            call_tool('workflow.render_composition', args)
        self.assertEqual(self.client.post(endpoint, payload, format='json').data, detail.data)
        self.assertEqual(self.client.post(endpoint, {**payload, 'requirements': {}}, format='json').status_code, 409)
        handle, version = workspace.open_file(self.session, detail.data['result']['path'])
        with handle:
            self.assertEqual(handle.read(), b'fixture')
        self.assertEqual(version, detail.data['result']['version'])
        check_url = f'{endpoint}{identity}/check/'
        with override_settings(MEDIA_FFMPEG_EXECUTABLE='/missing/fixture-ffmpeg'):
            checked = self.client.get(check_url)
        self.assertEqual(checked.data['artifact_status'], 'verified')
        self.assertEqual(checked.data['cost'], {
            'status': 'verified', 'scope': 'export_model_usage', 'billable_calls': 0,
        })
        self.assertNotIn('cost', checked.data['checks_pending'])
        self.assertIn('playback', checked.data['checks_pending'])
        self.assertEqual(checked.data['playback']['status'], 'unavailable')
        from subprocess import CompletedProcess

        with override_settings(MEDIA_FFPROBE_EXECUTABLE='fixture-ffprobe'), patch(
            'apps.workflows.composition_render.subprocess.run',
            return_value=CompletedProcess([], 0, stdout=b'{"format":{"duration":"5.1","format_name":"matroska,webm"},"streams":[{"codec_type":"video","width":720,"height":1280,"codec_name":"vp9"},{"codec_type":"audio"}]}'),
        ) as probe:
            specs = self.client.get(check_url).data['media_specifications']
            self.assertEqual(specs['status'], 'verified')
            self.assertEqual(specs['actual']['duration_seconds'], 5.1)
            probe.return_value.stdout = b'{"format":{"duration":"6","format_name":"mov,mp4"},"streams":[{"codec_type":"video","width":1280,"height":720,"codec_name":"h264"}]}'
            specs = self.client.get(check_url).data['media_specifications']
            self.assertCountEqual(specs['mismatches'], ['dimensions', 'duration', 'format', 'codec',
                'requirements.duration_seconds', 'requirements.width', 'requirements.require_audio'])
            probe.return_value.stdout = b''
            self.assertEqual(self.client.get(check_url).data['media_specifications']['status'], 'unavailable')
        with override_settings(MEDIA_FFMPEG_EXECUTABLE='fixture-ffmpeg'), patch(
            'apps.workflows.composition_render.subprocess.run',
            return_value=CompletedProcess([], 0, stdout=b''),
        ) as decoder:
            checked = self.client.get(check_url).data
            self.assertEqual(checked['playback']['status'], 'verified')
            self.assertNotIn('playback', checked['checks_pending'])
            decoder.return_value = CompletedProcess([], 1, stdout=b'')
            self.assertEqual(self.client.get(check_url).data['playback']['status'], 'failed')
        review_payload = {'artifact_version': version}
        self.assertEqual(self.client.post(check_url, {'artifact_version': 'stale'}, format='json').status_code, 409)
        confirmed = self.client.post(check_url, review_payload, format='json')
        self.assertEqual(confirmed.status_code, 200)
        review = confirmed.data['review']
        self.assertEqual(review['artifact_version'], version)
        self.assertEqual(review['reviewed_by'], str(self.user.pk))
        self.assertEqual(self.client.post(check_url, review_payload, format='json').data['review'], review)
        self.assertEqual(self.client.get(check_url).data['review'], review)
        legacy_job.refresh_from_db()
        legacy_job.result.pop('cost')
        legacy_job.save(update_fields=['result'])
        legacy_check = self.client.get(check_url).data
        self.assertEqual(legacy_check['cost'], {'status': 'unavailable'})
        self.assertIn('cost', legacy_check['checks_pending'])
        workspace.write_file(self.session, detail.data['result']['path'], [b'replacement'], version)
        self.assertEqual(self.client.get(check_url).data['artifact_status'], 'changed')
        self.assertIsNone(self.client.get(check_url).data['review'])
        self.assertEqual(self.client.post(check_url, review_payload, format='json').status_code, 409)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f'{endpoint}{identity}/').status_code, 404)
        self.assertEqual(self.client.get(check_url).status_code, 404)
        self.assertEqual(self.client.post(check_url, review_payload, format='json').status_code, 404)

    def test_render_snapshot_rechecks_workspace_source_version(self):
        from rest_framework.exceptions import ValidationError
        from apps.workflows.composition_render import read_render_snapshot, stage_render_media

        info = workspace.write_file(self.session, 'sample.webm', [b'fixture'], '')
        asset = self.asset_catalog()[0]
        document = deepcopy(DOCUMENT)
        document['assets'] = [asset]
        document['clips'] = [{**document['clips'][0], 'assetId': asset['id']}]
        saved = save_composition(self.user, self.canvas.pk, {
            'schema_version': 1, 'base_revision': 0, 'request_id': 'render-source',
            'document': document,
        }, creating=True)
        revision = saved['revision']
        snapshot = read_render_snapshot(self.user, self.canvas.pk, revision)
        source = snapshot['document']['assets'][0]
        self.assertEqual(source['source']['version'], info['version'])
        self.assertNotIn('url', source)
        with stage_render_media(self.user, self.canvas.pk, snapshot) as files:
            staged = Path(files[asset['id']])
            self.assertEqual(staged.read_bytes(), b'fixture')
        self.assertFalse(staged.exists())
        workspace.write_file(self.session, 'sample.webm', [b'updated'], info['version'])
        with self.assertRaises(workspace.WorkspaceConflict):
            with stage_render_media(self.user, self.canvas.pk, snapshot):
                self.fail('Stale media was staged')
        with self.assertRaises(ValidationError) as rejected:
            read_render_snapshot(self.user, self.canvas.pk, revision)
        self.assertEqual(rejected.exception.detail['code'], 'render_asset_unavailable')

    @override_settings(MEDIA_FFMPEG_EXECUTABLE='fixture-ffmpeg')
    def test_video_frame_returns_versioned_png_or_explicit_failure(self):
        from io import BytesIO
        from subprocess import CompletedProcess
        from uuid import uuid4
        from base64 import b64decode
        from PIL import Image
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool
        from apps.workflows import state_auth

        source = workspace.write_file(self.session, 'frame.webm', [b'video'], '')
        asset = self.asset_catalog()[0]
        output = BytesIO()
        Image.new('RGB', (16, 9), 'red').save(output, format='PNG')
        url = self.base + 'composition/media-frame/'
        payload = {'asset_id': asset['id'], 'seconds': 0.5}
        scope, run_id = 'media-frame-test', uuid4().hex
        state_auth.activate(self.user.pk, scope, run_id)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload',
                   return_value={'user_id': self.user.pk, 'scope_key': scope,
                                 'ui_context': {'canvas_id': str(self.canvas.pk)}}):
            token = state_auth.issue_token(self.user, self.canvas.pk, scope, run_id)
        arguments = {**payload, 'state_token': token}
        with patch('apps.workflows.media_facts.subprocess.run',
                   return_value=CompletedProcess([], 0, stdout=output.getvalue())) as extract:
            response = self.client.post(url, payload, format='json')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Content-Type'], 'image/png')
            self.assertEqual(response['X-Source-Version'], source['version'])
            self.assertEqual(response.content, output.getvalue())
            image = call_tool('workflow.extract_composition_frame', arguments)
            self.assertEqual(image.metadata['source_version'], source['version'])
            self.assertEqual(b64decode(image.payload()['content'][-1]['data']), response.content)
            state_auth.revoke(self.user.pk, scope, run_id)
            with self.assertRaises(MCPToolError):
                call_tool('workflow.extract_composition_frame', arguments)
            extract.return_value.stdout = b''
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 400)
            self.client.force_authenticate(self.other)
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 404)
            self.assertEqual(extract.call_count, 3)

    @override_settings(MEDIA_FFMPEG_EXECUTABLE='fixture-ffmpeg',
                       MEDIA_WHISPER_EXECUTABLE='fixture-whisper', MEDIA_WHISPER_MODEL='fixture-model')
    def test_transcript_returns_text_and_source_version(self):
        from subprocess import CalledProcessError
        from uuid import uuid4
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool
        from apps.workflows import state_auth

        source = workspace.write_file(self.session, 'speech.wav', [b'fixture'], '')
        asset = self.asset_catalog()[0]
        endpoint = self.base + 'composition/transcript/'
        body = {'asset_id': asset['id']}
        scope, run_id = 'transcript-test', uuid4().hex
        state_auth.activate(self.user.pk, scope, run_id)
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload',
                   return_value={'user_id': self.user.pk, 'scope_key': scope,
                                 'ui_context': {'canvas_id': str(self.canvas.pk)}}):
            token = state_auth.issue_token(self.user, self.canvas.pk, scope, run_id)
        arguments = {**body, 'state_token': token}

        def transcribe(command, **kwargs):
            if command[0] == 'fixture-whisper':
                Path(command[-1]).with_suffix('.txt').write_text('测试字幕', encoding='utf-8')

        with patch('apps.workflows.media_facts.subprocess.run', side_effect=transcribe) as process:
            response = self.client.post(endpoint, body, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['text'], '测试字幕')
            self.assertEqual(response.data['source_version'], source['version'])
            self.assertEqual(response.data['max_input_seconds'], 60)
            self.assertEqual(call_tool('workflow.transcribe_composition_media', arguments), response.data)
            state_auth.revoke(self.user.pk, scope, run_id)
            with self.assertRaises(MCPToolError):
                call_tool('workflow.transcribe_composition_media', arguments)
            process.side_effect = CalledProcessError(1, 'fixture-ffmpeg')
            self.assertEqual(self.client.post(endpoint, body, format='json').status_code, 400)
            self.client.force_authenticate(self.other)
            self.assertEqual(self.client.post(endpoint, body, format='json').status_code, 404)
            self.assertEqual(process.call_count, 5)

    def test_private_source_permission_and_foreign_catalog_are_rejected(self):
        workspace.write_file(self.session, 'sample.webm', [b'video'], '')
        asset = self.asset_catalog()[0]
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(asset['url']).status_code, 404)
        self.assertEqual(self.client.get(self.base + 'composition/assets/').status_code, 404)

    def test_source_fact_forgery_is_rejected_for_ui_without_creating_history(self):
        workspace.write_file(self.session, 'sample.webm', [b'video'], '')
        asset = self.asset_catalog()[0]
        document = deepcopy(DOCUMENT); document['assets'].append(asset)
        document['assets'][-1]['source']['version'] = 'forged'
        response = self.client.post(self.base + 'composition/', {'schema_version': 1,
            'base_revision': 0, 'request_id': 'forged', 'document': document}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(WorkflowCompositionChange.objects.exists())

    def test_source_snapshot_survives_source_deletion_and_replay(self):
        info = workspace.write_file(self.session, 'sample.webm', [b'video'], '')
        asset = self.asset_catalog()[0]
        document = deepcopy(DOCUMENT); document['assets'].append(asset)
        saved = self.save(document)
        workspace.delete_entry(self.session, 'sample.webm', info['version'])
        response = self.client.put(self.base + 'composition/', {'schema_version': 1,
            'base_revision': saved['revision'], 'request_id': 'retain', 'document': document}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(asset, response.data['document']['assets'])

    def test_impact_is_local_and_does_not_write_or_generate(self):
        document = deepcopy(DOCUMENT); document['clips'][0]['storyboardId'] = str(self.shot.pk)
        self.save(document)
        state = read_storyboards(self.user, self.project.pk)
        state['document']['storyboards'][0]['narration_text'] = 'changed line'
        response = self.client.post(self.base + 'state/storyboards/impact/', {
            'schema_version': 1, 'base_revision': state['revision'], 'document': state['document']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['changes']), 1)
        change = response.data['changes'][0]
        self.assertEqual(change['clip_ids'], ['clip-v'])
        self.assertEqual(change['impacts'][0]['scope'], 'audio_subtitles')
        self.assertFalse(response.data['generation_submitted'])
        self.shot.refresh_from_db(); self.assertEqual(self.shot.narration_text, 'hello')
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)

    def test_storyboard_removal_rechecks_composition_references_at_approval(self):
        from uuid import uuid4
        from apps.workflows.graph_proposals import propose_graph

        state = read_storyboards(self.user, self.project.pk)
        proposal_id = uuid4()
        propose_graph(self.user, self.canvas.pk, proposal_id, {
            'schema_version': 1,
            'base_revision': state['revision'],
            'document': {'storyboards': []},
        }, surface='storyboard')

        document = deepcopy(DOCUMENT)
        document['clips'][0]['storyboardId'] = str(self.shot.pk)
        self.save(document)
        endpoint = self.base + f'state/storyboards/proposals/{proposal_id}/'
        response = self.client.post(endpoint, {'action': 'accept'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('分镜仍被项目剪辑引用', str(response.data))
        self.assertEqual(self.client.get(endpoint).data['status'], 'pending')
        self.assertTrue(Storyboard.objects.filter(pk=self.shot.pk).exists())

    def test_impact_rejects_stale_revision_and_cross_project_shots(self):
        state = read_storyboards(self.user, self.project.pk)
        self.shot.narration_text = 'concurrent'; self.shot.save()
        response = self.client.post(self.base + 'state/storyboards/impact/', {
            'schema_version': 1, 'base_revision': state['revision'], 'document': state['document']}, format='json')
        self.assertEqual(response.status_code, 409)
        foreign = Project.objects.create(user=self.other, name='Foreign')
        shot = Storyboard.objects.create(project=foreign, sequence_number=1, duration_seconds=3)
        document = deepcopy(DOCUMENT); document['clips'][0]['storyboardId'] = str(shot.pk)
        response = self.client.post(self.base + 'composition/', {'schema_version': 1,
            'base_revision': 0, 'request_id': 'bad-link', 'document': document}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_manifest_is_sanitized_and_never_claims_render_or_export(self):
        document = deepcopy(DOCUMENT)
        document['assets'][0]['url'] = 'https://example.com/movie?token=PRIVATE'
        document['clips'][0]['storyboardId'] = str(self.shot.pk)
        saved = self.save(document)
        response = self.client.post(self.base + 'composition/manifest/',
            {'base_revision': saved['revision']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('PRIVATE', str(response.data))
        self.assertNotIn('https://', str(response.data))
        self.assertFalse(response.data['rendered']); self.assertFalse(response.data['exported'])
        self.assertEqual(len(response.data['storyboards']), 1)
        self.assertEqual(response.data['assets'][0]['metadata_trust'], 'recorded_unverified')
        self.assertEqual(self.client.post(self.base + 'composition/manifest/',
            {'base_revision': 0}, format='json').status_code, 409)

    def test_storyboard_content_version_ignores_reordering(self):
        row = read_storyboards(self.user, self.project.pk)['document']['storyboards'][0]
        reordered = {**row, 'sequence_number': 10}
        self.assertEqual(storyboard_version(row), storyboard_version(reordered))
        self.assertNotEqual(storyboard_version(row), storyboard_version({**row, 'image_prompt': 'new'}))

    def test_real_wave_facts_are_verified_without_network_or_document_changes(self):
        import io
        import wave
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as audio:
            audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(8000)
            audio.writeframes(b'\x00\x00' * 8000)
        workspace.write_file(self.session, 'voice.wav', [buffer.getvalue()], '')
        asset = self.asset_catalog()[0]
        response = self.client.post(self.base + 'composition/media-facts/',
            {'asset_id': asset['id']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['verified'])
        self.assertEqual(response.data['facts']['duration'], 1)
        self.assertEqual(response.data['method'], 'python_wave')
        self.assertFalse(WorkflowCompositionChange.objects.exists())

    def test_truncated_wave_and_arbitrary_url_probe_are_rejected(self):
        workspace.write_file(self.session, 'voice.wav', [b'RIFF invalid'], '')
        asset = self.asset_catalog()[0]
        self.assertEqual(self.client.post(self.base + 'composition/media-facts/',
            {'asset_id': asset['id']}, format='json').status_code, 400)
        self.assertEqual(self.client.post(self.base + 'composition/media-facts/',
            {'asset_id': 'http://127.0.0.1/private'}, format='json').status_code, 400)

    def test_workspace_generation_lineage_uses_frozen_shot_version_not_current_content(self):
        from apps.agent.models import WorkspaceGeneration
        info = workspace.write_file(self.session, 'shot.webm', [b'video'], '')
        shot = read_storyboards(self.user, self.project.pk)['document']['storyboards'][0]
        original_version = storyboard_version(shot)
        job = WorkspaceGeneration.objects.create(session=self.session, request_id='generated', run_id='run',
            kind='image2video', status='succeeded',
            payload={'input_snapshot': {'storyboard': {**shot, 'content_version': original_version}}},
            result={'path': info['path'], 'version': info['version']})
        self.shot.narration_text = 'a later edit'; self.shot.save()
        asset = self.asset_catalog()[0]
        self.assertEqual(asset['source']['storyboard_id'], str(self.shot.pk))
        self.assertEqual(asset['source']['storyboard_version'], original_version)
        self.assertEqual(asset['source']['generation_id'], str(job.pk))
        workspace.write_file(self.session, 'shot.webm', [b'replacement'], info['version'])
        replacement = self.asset_catalog()[0]
        self.assertNotIn('storyboard_id', replacement['source'])
        self.assertNotIn('generation_id', replacement['source'])

    def test_verified_media_facts_persist_and_reject_forged_longer_trim(self):
        import io
        import wave
        from apps.workflows.models import WorkflowMediaInspection
        data = io.BytesIO()
        with wave.open(data, 'wb') as audio:
            audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(8000)
            audio.writeframes(b'\x00\x00' * 8000)
        workspace.write_file(self.session, 'voice.wav', [data.getvalue()], '')
        asset = self.asset_catalog()[0]
        url = self.base + 'composition/media-facts/'
        first = self.client.post(url, {'asset_id': asset['id']}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        second = self.client.post(url, {'asset_id': asset['id']}, format='json')
        self.assertEqual(first.data, second.data)
        self.assertEqual(WorkflowMediaInspection.objects.count(), 1)
        catalog = self.client.get(self.base + 'composition/assets/').data
        self.assertEqual(catalog['verified_metadata'][asset['id']]['facts']['duration'], 1)
        document = deepcopy(DOCUMENT)
        document['assets'].append({**asset, 'duration': 20})
        document['clips'][1].update(assetId=asset['id'], **{'in': 0, 'out': 2})
        response = self.client.post(self.base + 'composition/', {'schema_version': 1,
            'base_revision': 0, 'request_id': 'too-long', 'document': document}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(WorkflowCompositionChange.objects.exists())

    def test_old_client_cannot_silently_strip_existing_source_facts(self):
        workspace.write_file(self.session, 'sample.webm', [b'video'], '')
        asset = self.asset_catalog()[0]
        document = deepcopy(DOCUMENT); document['assets'].append(asset)
        saved = self.save(document)
        del document['assets'][-1]['source']
        response = self.client.put(self.base + 'composition/', {'schema_version': 1,
            'base_revision': saved['revision'], 'request_id': 'strip-source', 'document': document}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkflowCompositionChange.objects.count(), 1)
