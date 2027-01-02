from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.content.models import Storyboard
from apps.projects.models import Project, StoryboardStateChange
from apps.projects.storyboard_state import commit_storyboards, read_storyboards
from apps.workflows.models import WorkflowCanvas, WorkflowNode, WorkflowNodeRun, WorkflowNodeSchema
from apps.workflows.node_capabilities import schema_snapshot
from apps.workflows.serializers import WorkflowNodeSchemaSerializer
from apps.workflows.state_service import StateConflict
from apps.workflows.storyboard_sources import preview_storyboard_source


class StoryboardSourceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='storyboard-owner')
        self.other = get_user_model().objects.create_user(username='storyboard-other')
        self.project = Project.objects.create(user=self.user, name='Episode')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Canvas')
        self.schema = WorkflowNodeSchema.objects.create(key='arbitrary-key', name='Any title', created_by=self.user,
            schema_config={'output_schema': {'domain': 'storyboard', 'items_path': 'items',
                'item_key_path': 'scene_number', 'storyboard_fields': {
                    'scene_description': 'shot_type', 'narration_text': 'narration',
                    'image_prompt': 'visual_prompt', 'duration_seconds': 'duration',
                }}})
        self.node = WorkflowNode.objects.create(canvas=self.canvas, node_key='source', node_type='dynamic_schema',
            config_data={'node_schema_key': self.schema.key})
        self.output = {'items': [{'scene_number': 1, 'shot_type': 'Close-up', 'narration': 'Hello',
                                 'visual_prompt': 'A rainy street', 'duration': 4}]}
        self.run = WorkflowNodeRun.objects.create(canvas=self.canvas, node=self.node, node_key='source',
            node_type='dynamic_schema', sequence=1, status='completed', normalized_output=self.output,
            execution_context={'node_schema': schema_snapshot(self.schema)})
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/state/storyboards/'

    def preview(self):
        return preview_storyboard_source(self.user, self.canvas.pk, self.node.pk)

    def payload(self, preview):
        return {key: preview[key] for key in ('schema_version', 'base_revision', 'document')} | {'request_id': str(uuid4())}

    def test_preview_does_not_save_and_http_commit_uses_same_authoritative_rows(self):
        existing = Storyboard.objects.create(project=self.project, sequence_number=1, scene_description='Unrelated')
        response = self.client.get(self.endpoint, {'source_node_id': str(self.node.pk)})
        self.assertEqual(response.status_code, 200, response.data)
        preview = response.data
        self.assertEqual(Storyboard.objects.count(), 1)
        self.assertFalse(preview['all_saved'])
        generated = preview['generated_storyboards'][0]
        self.assertEqual(generated['sequence_number'], 2)
        self.assertEqual(generated['image_prompt'], 'A rainy street')
        request = self.payload(preview)
        saved = self.client.put(self.endpoint, request, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        repeated = self.client.put(self.endpoint, request, format='json')
        self.assertEqual(repeated.data, saved.data)
        self.assertEqual(StoryboardStateChange.objects.count(), 1)
        self.assertEqual(Storyboard.objects.get(pk=existing.pk).scene_description, 'Unrelated')
        self.assertTrue(self.preview()['all_saved'])
        self.assertEqual(read_storyboards(self.user, self.project.pk)['document'], saved.data['document'])

    def test_stable_ids_regeneration_preserves_other_fields_until_confirmed(self):
        commit_storyboards(self.user, self.project.pk, self.payload(self.preview()), source='ui')
        row = Storyboard.objects.get(project=self.project)
        identity = row.pk
        row.scene_description = 'Human edit'
        row.generation_metadata = {'keep': 'media provenance'}
        row.save()
        self.output['items'][0]['visual_prompt'] = 'A sunny street'
        self.run.normalized_output = self.output
        self.run.save(update_fields=['normalized_output'])
        preview = self.preview()
        self.assertFalse(preview['all_saved'])
        self.assertEqual(preview['generated_storyboards'][0]['id'], str(identity))
        self.assertEqual(preview['saved_storyboards'][0]['scene_description'], 'Human edit')
        self.assertEqual(Storyboard.objects.get(pk=identity).image_prompt, 'A rainy street')
        commit_storyboards(self.user, self.project.pk, self.payload(preview), source='ui')
        row.refresh_from_db()
        self.assertEqual(row.pk, identity)
        self.assertEqual(row.image_prompt, 'A sunny street')
        self.assertEqual(row.generation_metadata, {'keep': 'media provenance'})

    def test_concurrent_ui_edit_rejects_stale_source_candidate(self):
        first = self.preview()
        Storyboard.objects.create(project=self.project, sequence_number=1, scene_description='New edit')
        with self.assertRaises(StateConflict):
            commit_storyboards(self.user, self.project.pk, self.payload(first), source='ui')
        self.assertEqual(Storyboard.objects.count(), 1)

    def test_invalid_item_rolls_back_entire_candidate_and_history(self):
        preview = self.preview()
        payload = self.payload(preview)
        payload['document']['storyboards'].append({**deepcopy(payload['document']['storyboards'][0]),
            'id': str(uuid4()), 'sequence_number': 2, 'duration_seconds': -1})
        with self.assertRaises(ValidationError):
            commit_storyboards(self.user, self.project.pk, payload, source='ui')
        self.assertFalse(Storyboard.objects.exists())
        self.assertFalse(StoryboardStateChange.objects.exists())

    def test_history_failure_rolls_back_saved_rows(self):
        payload = self.payload(self.preview())
        with patch.object(StoryboardStateChange.objects, 'create', side_effect=DatabaseError('failure')):
            with self.assertRaises(DatabaseError):
                commit_storyboards(self.user, self.project.pk, payload, source='ui')
        self.assertFalse(Storyboard.objects.exists())

    def test_undeclared_text_and_duplicate_identities_are_not_inferred_as_storyboards(self):
        for items in ([{'scene_number': 1}, {'scene_number': 1}], [{'text': '分镜一'}]):
            self.run.normalized_output = {'items': items}
            self.run.save()
            with self.assertRaises(ValidationError):
                self.preview()
        self.schema.schema_config = {'output_schema': {'items_path': 'items'}}
        self.schema.save()
        self.run.execution_context = {'node_schema': schema_snapshot(self.schema)}
        self.run.save()
        with self.assertRaisesMessage(ValidationError, '未声明'):
            self.preview()

    def test_old_result_can_be_explicitly_declared_without_paid_regeneration(self):
        frozen = schema_snapshot(self.schema)
        frozen['schema_config']['output_schema'].pop('domain')
        self.run.execution_context = {'node_schema': frozen}
        self.run.save()
        self.assertEqual(len(self.preview()['generated_storyboards']), 1)

    def test_cross_owner_access_and_invalid_output_contract_are_rejected(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.endpoint, {'source_node_id': str(self.node.pk)}).status_code, 404)
        for declaration in ({'domain': 'guess'}, {'domain': 'storyboard', 'item_key_path': '{{ item.id }}'},
                            {'domain': 'storyboard', 'storyboard_fields': {'url': 'image_url'}}):
            serializer = WorkflowNodeSchemaSerializer(data={'key': 'test', 'name': 'Test',
                                                           'schema_config': {'output_schema': declaration}})
            self.assertFalse(serializer.is_valid())
