"""The same read/validate/commit lifecycle across all four editable domains."""

from copy import deepcopy
from uuid import uuid4

from rest_framework.test import APITestCase

from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.mcp.tests import test_native_state as fixtures
from apps.projects.storyboard_state import commit_storyboards, read_storyboards
from apps.workflows.composition_service import read_composition, save_composition
from apps.workflows.graph_state import commit_graph, read_graph
from apps.workflows.state_auth import activate, revoke
from apps.workflows.state_service import commit_scene, read_scene
from apps.workflows.tests.test_director_state import SCENE


class EditLifecycleMixin:
    def setUp(self):
        fixtures.NativeStateTests.setUp(self)
        if self.domain == 'director_scene':
            self.node.node_type = 'director'
            self.node.config_data = {'type': 'director', 'directorScene': deepcopy(SCENE)}
            self.node.save(update_fields=['node_type', 'config_data'])
        elif self.domain == 'composition':
            save_composition(self.user, self.canvas.pk, {
                'schema_version': 1, 'base_revision': 0, 'request_id': 'seed',
                'document': {'name': 'Original', 'portrait': False,
                             'tracks': [], 'clips': [], 'assets': []},
            }, creating=True)

    def tool(self, action, **arguments):
        if self.domain == 'director_scene':
            arguments['node_id'] = str(self.node.pk)
        return call_tool(f'workflow.{action}_{self.domain}', {
            'state_token': self.token, **arguments,
        })

    def candidate(self, label):
        state = self.tool('read')
        field = 'scene' if self.domain == 'director_scene' else 'document'
        document = deepcopy(state[field])
        if self.domain == 'canvas_graph':
            document['nodes'][0]['title'] = label
        elif self.domain == 'storyboards':
            document['storyboards'][0]['narration_text'] = label
        elif self.domain == 'director_scene':
            document['cameras'][0]['name'] = label
        else:
            document['name'] = label
        return {'schema_version': 1, 'base_revision': state['revision'],
                'request_id': str(uuid4()), field: document}

    def ui_save(self, payload):
        if self.domain == 'canvas_graph':
            return commit_graph(self.user, self.canvas.pk, payload, source='ui')
        if self.domain == 'storyboards':
            return commit_storyboards(self.user, self.project.pk, payload, source='ui')
        if self.domain == 'director_scene':
            return commit_scene(self.user, self.canvas.pk, self.node.pk, payload, source='ui')
        return save_composition(self.user, self.canvas.pk, payload, source='ui')

    def persisted(self):
        if self.domain == 'canvas_graph':
            return read_graph(self.user, self.canvas.pk)
        if self.domain == 'storyboards':
            return read_storyboards(self.user, self.project.pk)
        if self.domain == 'director_scene':
            self.canvas.refresh_from_db()
            return read_scene(self.canvas, self.node.pk)
        return read_composition(self.user, self.canvas.pk)

    def test_preflight_does_not_persist_candidate_or_change_revision(self):
        before = self.tool('read')
        self.assertTrue(self.tool('validate', **self.candidate('Agent draft'))['valid'])
        self.assertEqual(self.tool('read'), before)

    def test_ui_edit_after_preflight_rejects_stale_agent_commit(self):
        pending = self.candidate('Agent draft')
        self.assertTrue(self.tool('validate', **pending)['valid'])
        self.ui_save(self.candidate('UI saved'))
        latest = self.tool('read')
        with self.assertRaises(MCPToolError):
            self.tool('commit', **pending)
        self.assertEqual(self.tool('read'), latest)

    def test_revocation_after_preflight_prevents_commit(self):
        pending = self.candidate('Agent draft')
        before = self.persisted()
        self.assertTrue(self.tool('validate', **pending)['valid'])
        revoke(self.user.pk, self.scope, 'run')
        with self.assertRaises(MCPToolError):
            self.tool('commit', **pending)
        self.assertEqual(self.persisted(), before)

    def test_new_run_invalidates_preflight_and_original_token(self):
        pending = self.candidate('Old run draft')
        self.assertTrue(self.tool('validate', **pending)['valid'])
        activate(self.user.pk, self.scope, 'replacement-run')
        for action, arguments in [('read', {}), ('validate', pending), ('commit', pending)]:
            with self.subTest(action=action), self.assertRaises(MCPToolError):
                self.tool(action, **arguments)

    def test_retry_after_later_ui_edit_returns_original_receipt_without_overwrite(self):
        pending = self.candidate('Agent saved')
        receipt = self.tool('commit', **pending)
        self.ui_save(self.candidate('New UI saved'))
        latest = self.tool('read')
        self.assertEqual(self.tool('commit', **pending), receipt)
        self.assertEqual(self.tool('read'), latest)

    def test_commit_revalidates_candidate_changed_after_successful_preflight(self):
        pending = self.candidate('Valid draft')
        before = self.persisted()
        self.assertTrue(self.tool('validate', **pending)['valid'])
        field = 'scene' if self.domain == 'director_scene' else 'document'
        pending[field] = {}
        with self.assertRaises(MCPToolError):
            self.tool('commit', **pending)
        self.assertEqual(self.persisted(), before)

    def test_account_disabled_after_preflight_cannot_read_or_commit(self):
        pending = self.candidate('Draft before account disabled')
        self.assertTrue(self.tool('validate', **pending)['valid'])
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        for action, arguments in [('read', {}), ('validate', pending), ('commit', pending)]:
            with self.subTest(action=action), self.assertRaises(MCPToolError):
                self.tool(action, **arguments)

    def test_same_request_id_with_different_candidate_is_rejected(self):
        pending = self.candidate('First saved')
        self.tool('commit', **pending)
        latest = self.tool('read')
        changed = self.candidate('Changed intent')
        changed['request_id'] = pending['request_id']
        with self.assertRaises(MCPToolError):
            self.tool('commit', **changed)
        self.assertEqual(self.tool('read'), latest)


class GraphEditLifecycleTests(EditLifecycleMixin, APITestCase):
    domain = 'canvas_graph'


class StoryboardEditLifecycleTests(EditLifecycleMixin, APITestCase):
    domain = 'storyboards'


class DirectorEditLifecycleTests(EditLifecycleMixin, APITestCase):
    domain = 'director_scene'


class CompositionEditLifecycleTests(EditLifecycleMixin, APITestCase):
    domain = 'composition'
