from tempfile import TemporaryDirectory
from pathlib import Path
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from apps.agent.models import WorkspaceSession
from apps.agent.services.context_builder import AgentContextBuilder
from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
from apps.agent.services.project_context import project_read_token
from apps.agent.services.working_context import comic_working_context
from apps.content.models import Storyboard
from apps.mcp.errors import MCPToolError
from apps.mcp.registry import call_tool
from apps.projects.models import Project
from apps.projects.storyboard_state import commit_storyboards, read_storyboards
from apps.workflows.models import WorkflowCanvas, WorkflowNode


class ComicProjectReadTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(AGENT_WORKSPACE_ROOT=Path(self.tmp.name))
        override.enable()
        self.addCleanup(override.disable)
        self.user = get_user_model().objects.create_user(username='project-reader')
        self.other = get_user_model().objects.create_user(username='other-project-reader')
        self.project = Project.objects.create(user=self.user, name='Episode')
        self.foreign = Project.objects.create(user=self.other, name='Private')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Script')
        self.foreign_canvas = WorkflowCanvas.objects.create(project=self.foreign, created_by=self.other, name='Secret')
        self.shot = Storyboard.objects.create(project=self.project, sequence_number=1, narration_text='Saved text')
        WorkflowNode.objects.create(canvas=self.canvas, node_key='text', node_type='rewrite',
            config_data={'text': 'An ordinary text node with storyboard notes'})
        WorkflowNode.objects.create(canvas=self.canvas, node_key='draft', node_type='dynamic_schema',
            latest_output={'items': [{'scene_description': 'Generated but not saved'}]})
        self.run_id = str(uuid4())
        self.session = WorkspaceSession.objects.create(user=self.user, project=self.project)
        self.context = comic_working_context(self.session, {
            'schema_version': 1, 'surface': 'comic', 'workspace_id': str(self.session.pk),
            'project_id': str(self.project.pk), 'project_read': True,
            'revision': self.session.updated_at.isoformat(),
        }, {}, [], '')
        self.session.payload = {'running': True, 'run_id': self.run_id, 'run': {
            'id': self.run_id, 'status': 'running', 'request': {'working_context': self.context},
        }}
        self.session.save()
        self.args = {'session_token': project_read_token(self.session, self.run_id)}

    def read(self, **kwargs):
        return call_tool('workspace.read_project_state', {**self.args, **kwargs})

    def test_project_read_requires_no_per_message_storyboard_reference(self):
        overview = self.read()
        self.assertEqual(overview['project']['id'], str(self.project.pk))
        self.assertEqual(overview['storyboards']['count'], 1)
        self.assertEqual([canvas['id'] for canvas in overview['canvases']], [str(self.canvas.pk)])
        self.assertEqual(self.read(view='storyboards')['document']['storyboards'][0]['narration_text'], 'Saved text')
        canvas = self.read(view='canvas', canvas_id=str(self.canvas.pk))
        self.assertEqual(len(canvas['document']['nodes']), 2)
        self.assertEqual(canvas['generation_results'][0]['latest_output']['items'][0]['scene_description'],
                         'Generated but not saved')
        self.assertEqual(Storyboard.objects.filter(project=self.project).count(), 1)

    def test_ui_edits_are_immediately_visible_to_agent(self):
        state = read_storyboards(self.user, self.project.pk)
        state['document']['storyboards'][0]['narration_text'] = 'Edited in UI'
        commit_storyboards(self.user, self.project.pk, {
            'schema_version': 1, 'base_revision': state['revision'], 'document': state['document'],
            'request_id': str(uuid4()),
        }, source='ui')
        self.assertEqual(self.read(view='storyboards')['document']['storyboards'][0]['narration_text'], 'Edited in UI')

    def test_project_read_token_is_separate_and_does_not_grant_writes(self):
        with self.assertRaises(MCPToolError):
            call_tool('workspace.read_project_state', {'session_token': session_token(self.session, salt=TEXT_TOKEN_SALT)})
        with self.assertRaises(MCPToolError):
            call_tool('workspace.commit_text', {**self.args, 'path': 'x.txt', 'content': 'overwrite',
                                               'expected_version': '', 'request_id': str(uuid4())})
        with self.assertRaises(MCPToolError):
            call_tool('workspace.propose_shared_storyboard', {**self.args, 'proposal_id': str(uuid4()), 'storyboard': {}})

    def test_cross_project_canvas_and_invalid_id_are_rejected(self):
        for canvas_id in (str(self.foreign_canvas.pk), 'invalid'):
            with self.subTest(canvas_id=canvas_id), self.assertRaises(MCPToolError):
                self.read(view='canvas', canvas_id=canvas_id)

    def test_stop_completion_and_next_run_revoke_project_read(self):
        original = self.session.payload.copy()
        for payload in ({**original, 'running': False}, {**original, 'run_id': str(uuid4())},
                        {**original, 'run': {**original['run'], 'status': 'stopping'}}):
            self.session.payload = payload
            self.session.save()
            with self.assertRaises(MCPToolError):
                self.read()

    def test_old_run_is_not_automatically_granted_new_capability(self):
        self.session.payload['run']['request']['working_context'].pop('project_read')
        self.session.save()
        with self.assertRaises(MCPToolError):
            self.read()

    def test_context_issues_only_explicit_read_capability(self):
        context = AgentContextBuilder().build(user=self.user, scope_key=self.session.scope_key,
            working_context=self.context, run_id=self.run_id)
        self.assertIn('project_read_token', context)
        self.assertTrue(context['project_read_access']['read_only'])
        context = AgentContextBuilder().build(user=self.user, scope_key=self.session.scope_key,
            working_context={**self.context, 'project_read': False}, run_id=self.run_id)
        self.assertNotIn('project_read_token', context)

    def test_project_transfer_revokes_access(self):
        self.project.user = self.other
        self.project.save()
        with self.assertRaises(MCPToolError):
            self.read()
