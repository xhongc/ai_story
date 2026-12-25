"""Existing media provenance and timeline links, without model or file I/O."""
from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

from rest_framework.test import APITestCase

from apps.agent.models import WorkspaceGeneration, WorkspaceSession
from apps.content.models import GeneratedImage, Storyboard
from apps.projects.models import Project
from apps.projects.storyboard_state import read_storyboards
from apps.workflows.models import CompositionRender, WorkflowCanvas, WorkflowComposition
from apps.workflows.production_continuity import storyboard_version
from apps.workflows.tests import test_production_continuity as fixtures


class ProductionCatalogTests(APITestCase):
    setUp = fixtures.ProductionContinuityTests.setUp

    def catalog(self):
        response = self.client.get(self.base + 'state/storyboards/production/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def shot_row(self):
        return read_storyboards(self.user, self.project.pk)['document']['storyboards'][0]

    def job(self, shot=None, session=None):
        return WorkspaceGeneration.objects.create(
            session=session or self.session, request_id=str(uuid4()), run_id='run',
            kind='image2video', status='succeeded',
            payload={'input_snapshot': {'storyboard': shot or {
                **self.shot_row(), 'content_version': storyboard_version(self.shot_row()),
            }}, 'prompt': 'PRIVATE_PROMPT', 'model': 'PRIVATE_MODEL'},
            result={'path': 'PRIVATE_PATH.mp4', 'version': 'saved-file-version',
                    'provider': 'PRIVATE_PROVIDER'},
        )

    def timeline(self):
        return {'name': 'Cut', 'portrait': False,
                'tracks': [{'id': 'v', 'type': 'video', 'name': 'Video'}],
                'assets': [{'id': 'media', 'source': {'storyboard_id': str(self.shot.pk),
                            'storyboard_version': storyboard_version(self.shot_row())},
                            'url': 'https://example.invalid/?key=PRIVATE_URL'}],
                'clips': [{'id': 'clip', 'kind': 'video', 'assetId': 'media',
                           'trackId': 'v', 'start': 12, 'in': 2, 'out': 6}]}

    def test_old_media_input_version_stays_unknown_without_file_or_network_reads(self):
        image = GeneratedImage.objects.create(storyboard=self.shot, status='completed',
                                               image_url='https://example.invalid/PRIVATE_URL')
        with patch('apps.agent.services.workspace.list_entries', side_effect=AssertionError('file scan')):
            first = self.catalog()
            self.assertEqual(first, self.catalog())
        media = first['storyboards'][0]['media'][0]
        self.assertEqual(media['id'], str(image.pk))
        self.assertEqual(media['input_status'], 'unknown')
        self.assertIsNone(media['input_version'])
        self.assertEqual(media['media_check'], 'not_checked')
        self.assertNotIn('PRIVATE_URL', str(first))

    def test_input_status_uses_frozen_version_and_sorting_does_not_invalidate_it(self):
        self.job()
        self.assertEqual(self.catalog()['storyboards'][0]['media'][0]['input_status'], 'current')
        self.shot.sequence_number = 3
        self.shot.save()
        row = next(row for row in self.catalog()['storyboards'] if row['storyboard_id'] == str(self.shot.pk))
        self.assertEqual(row['media'][0]['input_status'], 'current')
        self.shot.image_prompt = 'red dress'
        self.shot.save()
        row = next(row for row in self.catalog()['storyboards'] if row['storyboard_id'] == str(self.shot.pk))
        self.assertEqual(row['media'][0]['input_status'], 'outdated')

    def test_workspace_source_does_not_disclose_private_payload_or_file_paths(self):
        job = self.job()
        response = self.catalog()
        media = response['storyboards'][0]['media'][0]
        self.assertEqual(media['id'], str(job.pk))
        self.assertEqual(media['record_version'], 'saved-file-version')
        self.assertNotIn('PRIVATE', str(response))

    def test_foreign_projects_and_foreign_session_owners_do_not_leak_media(self):
        foreign = Project.objects.create(user=self.other, name='Foreign')
        session = WorkspaceSession.objects.create(user=self.other, project=foreign)
        self.job(session=session)
        inconsistent = WorkspaceSession.objects.create(user=self.other, project=self.project)
        self.job(session=inconsistent)
        other_shot = Storyboard.objects.create(project=foreign, sequence_number=1)
        GeneratedImage.objects.create(storyboard=other_shot, image_url='https://example.invalid')
        self.assertTrue(all(not row['media'] for row in self.catalog()['storyboards']))
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.base + 'state/storyboards/production/').status_code, 404)

    def test_asset_source_links_find_clip_range_without_explicit_clip_storyboard(self):
        document = self.timeline()
        document['clips'].append({'id': 'unlinked', 'kind': 'text', 'start': 0, 'in': 0, 'out': 1})
        WorkflowComposition.objects.create(canvas=self.canvas, revision=4, document=document)
        result = self.catalog()
        clip = result['storyboards'][0]['compositions'][0]['clips'][0]
        self.assertEqual((clip['start'], clip['end']), (12, 16))
        self.assertEqual(clip['evidence'], ['asset_input_snapshot'])
        self.assertEqual(result['unlinked_clip_ids'], ['unlinked'])
        self.assertFalse(result['coverage']['complete'])

    def test_direct_and_asset_links_are_both_reported_without_duplicates(self):
        document = self.timeline()
        document['clips'][0]['storyboardId'] = str(self.shot.pk)
        WorkflowComposition.objects.create(canvas=self.canvas, document=document)
        clips = self.catalog()['storyboards'][0]['compositions'][0]['clips']
        self.assertEqual(len(clips), 1)
        self.assertEqual(clips[0]['evidence'], ['clip_storyboard_link', 'asset_input_snapshot'])

    def test_pending_clip_has_unknown_end(self):
        document = self.timeline()
        document['clips'][0].pop('out')
        document['clips'][0]['pendingSequence'] = True
        WorkflowComposition.objects.create(canvas=self.canvas, document=document)
        self.assertIsNone(self.catalog()['storyboards'][0]['compositions'][0]['clips'][0]['end'])

    def test_render_lineage_uses_its_snapshot_even_after_current_timeline_changes(self):
        render = CompositionRender.objects.create(
            canvas=self.canvas, workspace=self.session, request_id=uuid4(), intent={},
            snapshot={'composition_revision': 2, 'document': self.timeline()}, status='completed',
            result={'version': 'old-render-file', 'path': 'PRIVATE_RENDER_PATH'},
        )
        WorkflowComposition.objects.create(canvas=self.canvas, revision=3,
                                             document={'assets': [], 'clips': []})
        sibling = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Sibling')
        CompositionRender.objects.create(canvas=sibling, workspace=self.session,
            request_id=uuid4(), intent={}, snapshot=render.snapshot, status='completed')
        row = self.catalog()['storyboards'][0]
        self.assertEqual(row['compositions'], [])
        self.assertEqual([r['id'] for r in row['renders']], [str(render.pk)])
        self.assertEqual(row['renders'][0]['composition_revision'], 2)
        self.assertNotIn('PRIVATE', str(row))

    def test_impact_includes_media_source_links_and_render_without_writing(self):
        self.job()
        WorkflowComposition.objects.create(canvas=self.canvas, revision=1, document=self.timeline())
        render = CompositionRender.objects.create(canvas=self.canvas, workspace=self.session,
            request_id=uuid4(), intent={}, status='completed',
            snapshot={'composition_revision': 1, 'document': self.timeline()},
            result={'version': 'original-render'})
        state = read_storyboards(self.user, self.project.pk)
        original = deepcopy(state['document'])
        state['document']['storyboards'][0]['image_prompt'] = 'red dress'
        with patch('apps.agent.services.generation.app.send_task') as dispatch:
            result = self.client.post(self.base + 'state/storyboards/impact/', {
                'schema_version': 1, 'base_revision': state['revision'],
                'document': state['document'],
            }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        change = result.data['changes'][0]
        self.assertEqual(change['clip_ids'], ['clip'])
        self.assertEqual(len(change['media']), 1)
        self.assertEqual(change['renders'][0]['id'], str(render.pk))
        self.assertEqual(change['media'][0]['input_status'], 'current')
        self.assertNotEqual(change['candidate_content_version'], change['media'][0]['input_version'])
        self.assertEqual(read_storyboards(self.user, self.project.pk)['document'], original)
        dispatch.assert_not_called()

    def test_catalog_queries_do_not_grow_per_shot_or_generation(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as first:
            self.catalog()
        for number in range(3, 10):
            Storyboard.objects.create(project=self.project, sequence_number=number)
            self.job()
        with CaptureQueriesContext(connection) as second:
            self.catalog()
        self.assertEqual(len(second), len(first))
