"""Opt-in real provider -> candidate JSON -> actual state service acceptance.

This does not claim OpenCode/MCP orchestration or external media generation.
The caller supplies a private provider fixture and explicitly opts into calls.
"""
from copy import deepcopy
import json
import os
import re
from pathlib import Path
import time
import unittest

from django.contrib.auth import get_user_model
from django.test import TestCase
from apps.content.models import Storyboard
from apps.models.models import ModelProvider
from apps.projects.models import Project
from apps.projects.storyboard_state import read_storyboards, commit_storyboards
from apps.workflows.models import WorkflowCanvas, WorkflowNode
from apps.workflows.state_service import commit_scene
from apps.workflows.graph_state import read_graph, commit_graph
from apps.workflows.composition_service import save_composition
from core.ai_client.factory import create_ai_client
from core.ai_client.base import AIResponse
from .test_compositions import DOCUMENT
from .test_director_state import SCENE


@unittest.skipUnless(os.environ.get('LIVE_MODEL_CONFIG'), 'requires explicit private LIVE_MODEL_CONFIG')
class LiveModelEditingTests(TestCase):
    def setUp(self):
        config = json.loads(Path(os.environ['LIVE_MODEL_CONFIG']).read_text())
        self.provider = ModelProvider.objects.create(name='Live acceptance', provider_type='llm',
            timeout=45, max_tokens=3000, **config)
        self.client_model = create_ai_client(self.provider)
        self.user = get_user_model().objects.create_user(username='live-edit')
        self.project = Project.objects.create(user=self.user, name='Synthetic acceptance')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user,
            name='Synthetic acceptance', state_revision_enforced=True)
        self.node = WorkflowNode.objects.create(canvas=self.canvas, node_key='director', node_type='director',
            config_data={'type': 'director', 'directorScene': deepcopy(SCENE)})

    def candidate(self, current, instruction):
        start = time.monotonic()
        prompt = ('Return only a JSON object. Edit this existing state exactly as requested. '
            'Preserve all other values and stable IDs; do not add any fields. '
            + instruction + '\nState:\n' + json.dumps(current, ensure_ascii=False))
        if callable(getattr(self.client_model, 'generate_stream', None)):
            terminal = {}
            for event in self.client_model.generate_stream(prompt, max_tokens=3000, temperature=0.1):
                if event.get('type') in ('done', 'error'):
                    terminal = event
            response = AIResponse(success=terminal.get('type') == 'done', text=terminal.get('full_text', ''),
                                  error=terminal.get('error'), metadata=terminal.get('metadata'))
        else:
            response = self.client_model._generate_text(prompt, max_tokens=3000, temperature=0.1)
        status = re.search(r'(?<!\d)(400|401|403|404|405|408|422|429|500|502|503)(?!\d)', response.error or '')
        self.assertTrue(response.success, 'Real provider request failed; status=' +
                        (status.group(1) if status else 'unavailable') + '; provider body omitted')
        raw = response.text.strip()
        if raw.startswith('```'):
            raw = raw.split('\n', 1)[1].rsplit('```', 1)[0]
        result = json.loads(raw)
        print(json.dumps({'live_case': self._testMethodName, 'elapsed_seconds': round(time.monotonic() - start, 2),
                          'tokens_used': (response.metadata or {}).get('tokens_used')}))
        return result

    def test_live_director_edit_preserves_unrelated_objects(self):
        candidate = self.candidate(SCENE, 'Set the first camera fov to 65.')
        expected = deepcopy(SCENE); expected['cameras'][0]['fov'] = 65
        self.assertEqual(candidate, expected)
        receipt = commit_scene(self.user, self.canvas.pk, self.node.pk,
            {'base_revision': 0, 'request_id': 'live-director', 'scene': candidate})
        self.assertEqual(receipt['revision'], 1)
        self.node.refresh_from_db(); self.assertEqual(self.node.config_data['directorScene'], expected)

    def test_live_graph_edit_preserves_ids_and_scene(self):
        current = read_graph(self.user, self.canvas.pk)
        candidate = self.candidate(current['document'], 'Set the first node title to "New title".')
        expected = deepcopy(current['document']); expected['nodes'][0]['title'] = 'New title'
        self.assertEqual(candidate, expected)
        receipt = commit_graph(self.user, self.canvas.pk, {'schema_version': 1,
            'base_revision': current['revision'], 'request_id': 'live-graph', 'document': candidate})
        self.assertEqual(receipt['document'], expected)

    def test_live_storyboard_edit_preserves_other_fields(self):
        Storyboard.objects.create(project=self.project, sequence_number=1,
            scene_description='Room', narration_text='Before', image_prompt='Light')
        current = read_storyboards(self.user, self.project.pk)
        candidate = self.candidate(current['document'], 'Set first storyboard narration_text to "After".')
        expected = deepcopy(current['document']); expected['storyboards'][0]['narration_text'] = 'After'
        self.assertEqual(candidate, expected)
        receipt = commit_storyboards(self.user, self.project.pk, {'schema_version': 1,
            'base_revision': current['revision'], 'request_id': 'live-shot', 'document': candidate})
        self.assertEqual(receipt['document'], expected)

    def test_live_timeline_edit_preserves_media_and_timing(self):
        candidate = self.candidate(DOCUMENT, 'Set fontSize of every text clip to 40.')
        expected = deepcopy(DOCUMENT)
        for clip in expected['clips']:
            if clip['kind'] == 'text':
                clip['fontSize'] = 40
        self.assertEqual(candidate, expected)
        receipt = save_composition(self.user, self.canvas.pk, {'schema_version': 1,
            'base_revision': 0, 'request_id': 'live-timeline', 'document': candidate}, creating=True)
        self.assertEqual(receipt['document'], expected)
