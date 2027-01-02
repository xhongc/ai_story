import tempfile
from uuid import uuid4
from pathlib import Path
from unittest.mock import patch
import requests

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.agent.models import WorkspaceSession
from apps.agent.services.gateway import AgentGateway
from apps.agent.services.context_builder import AgentContextBuilder
from apps.agent.services.session_manager import AgentSessionManager
from apps.agent.services.workspace import workspace_root
from apps.agent.services.workspace_run import execute_workspace_run
from apps.projects.models import Project


class MemoryRunEvents:
    entries = {}
    claimed = set()

    def __init__(self, run_id):
        self.run_id = run_id

    def publish(self, event):
        entries = self.entries.setdefault(self.run_id, [])
        event_id = f'{len(entries) + 1}-0'
        entries.append((event_id, event))
        return event_id

    def read(self, cursor):
        return [(key, event) for key, event in self.entries.get(self.run_id, []) if int(key.split('-')[0]) > int(cursor.split('-')[0])]

    def claim(self):
        if self.run_id in self.claimed:
            return False
        self.claimed.add(self.run_id)
        return True

    def close(self):
        pass


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class WorkspaceTests(APITestCase):
    def setUp(self):
        self.queue = patch('config.celery_app.app.send_task').start()
        patch('apps.agent.services.run_events.RunEvents', MemoryRunEvents).start()
        patch('apps.agent.services.workspace_run.RunEvents', MemoryRunEvents).start()
        self.build_context = AgentContextBuilder.build
        patch('apps.agent.services.workspace_run.AgentContextBuilder.build', return_value={}).start()
        self.addCleanup(patch.stopall)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.override = override_settings(AGENT_WORKSPACE_ROOT=Path(self.tmp.name), AGENT_RUNTIME_WORKSPACE_ROOT='/runtime/workspaces')
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.user = get_user_model().objects.create_user(username='creator', password='secret')
        self.other = get_user_model().objects.create_user(username='other', password='secret')
        self.client.force_authenticate(self.user)
        response = self.client.post('/api/v1/agent/workspaces/', {}, format='json')
        self.assertEqual(response.status_code, 201)
        self.id = response.data['id']
        self.scope = response.data['scope_key']
        self.base = f'/api/v1/agent/workspaces/{self.id}/'
        self.row = WorkspaceSession.objects.get(pk=self.id)

    def upload(self, name='story.txt', text=b'hello', expected=''):
        return self.client.post(self.base + 'files/', {'path': name, 'expected_version': expected, 'file': SimpleUploadedFile(name.rsplit('/', 1)[-1], text)})

    def test_versioned_upload_replays_receipt_and_emits_one_event(self):
        request_id = str(uuid4())

        def send(content, version=''):
            return self.client.post(self.base + 'files/', {
                'path': 'shot.jpg', 'expected_version': version, 'request_id': request_id,
                'file': SimpleUploadedFile('shot.jpg', content),
            })

        first = send(b'\x00\xff')
        self.assertEqual(first.status_code, 201, first.data)
        repeat = send(b'\x00\xff')
        self.assertEqual(repeat.status_code, 201, repeat.data)
        self.assertEqual(repeat.data, first.data)
        self.assertEqual(send(b'other').status_code, 409)
        self.assertEqual(send(b'\x00\xff', first.data['version']).status_code, 409)
        events = self.client.get(self.base + 'file-events/').data['events']
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['path'], 'shot.jpg')
        self.assertEqual(events[0]['version'], first.data['version'])

    def test_legacy_upload_and_text_save_emit_file_events(self):
        created = self.upload()
        self.assertEqual(created.status_code, 201, created.data)
        saved = self.client.put(self.base + 'file/', {
            'path': 'story.txt', 'content': 'updated', 'expected_version': created.data['version'],
        }, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        read = self.client.get(self.base + 'file/', {'path': 'story.txt'}).data
        self.assertEqual(read['entry'], saved.data)
        self.assertEqual(read['version'], read['entry']['version'])
        events = self.client.get(self.base + 'file-events/').data['events']
        self.assertEqual([event['version'] for event in events], [
            created.data['version'], saved.data['version'],
        ])
        self.assertTrue(all(event['path'] == 'story.txt' for event in events))

    def test_latest_file_event_cursor_skips_only_existing_events(self):
        self.assertEqual(self.upload().status_code, 201)
        endpoint = self.base + 'file-events/'
        baseline = self.client.get(endpoint, {'after': 'latest'})
        self.assertEqual(baseline.status_code, 200)
        self.assertEqual(baseline.data['events'], [])
        self.assertFalse(baseline.data['has_more'])
        self.assertEqual(self.upload('new.txt').status_code, 201)
        events = self.client.get(endpoint, {'after': baseline.data['next_cursor']}).data['events']
        self.assertEqual([event['path'] for event in events], ['new.txt'])

    def test_workspace_list_projects_summary_without_loading_messages(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        payload = {
            'running': False,
            'models': {'llm': ''},
            'creation_settings': {'aspect_ratio': '16:9'},
            'messages': [{'role': 'user', 'content': 'long transcript ' * 10000}],
        }
        WorkspaceSession.objects.filter(pk=self.id).update(payload=payload)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/v1/agent/workspaces/')
        self.assertEqual(response.status_code, 200)
        summary, = response.data['results']
        self.assertEqual(summary['models'], payload['models'])
        self.assertEqual(summary['creation_settings'], payload['creation_settings'])
        self.assertIs(summary['running'], False)
        self.assertNotIn('messages', summary)
        selects = [entry['sql'] for entry in queries if 'agent_workspacesession' in entry['sql']]
        self.assertEqual(len(selects), 1)
        self.assertNotIn(', "agent_workspacesession"."payload"', selects[0])
        self.assertEqual(self.client.get(self.base).data['messages'], payload['messages'])

    def test_directory_pages_skip_descendants_and_detect_directory_changes(self):
        from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
        from apps.mcp.registry import call_tool

        root = workspace_root(self.row)
        folder = root / 'folder'
        folder.mkdir()
        (folder / 'child.txt').write_text('child')
        (root / 'linked').symlink_to(folder)
        for index in range(51):
            (root / f'{index:02}.txt').write_text('fixture')
        url = self.base + 'files/'
        first = self.client.get(url, {'directory': ''})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.data['entries']), 50)
        cursor = {'directory': '', 'after': first.data['next_after'],
                  'directory_version': first.data['directory_version']}
        second = self.client.get(url, cursor)
        self.assertEqual([item['name'] for item in second.data['entries']], ['50.txt', 'folder'])
        self.assertIsNone(second.data['next_after'])
        child = self.client.get(url, {'directory': 'folder'})
        self.assertEqual(child.data['entries'][0]['path'], 'folder/child.txt')
        self.row.payload.update(running=True, run_id='active')
        self.row.save(update_fields=['payload'])
        self.assertEqual(call_tool('workspace.list_files', {
            'session_token': session_token(self.row, salt=TEXT_TOKEN_SALT), 'directory': 'folder',
        }), child.data)
        self.assertEqual(self.client.get(url, {'directory': 'linked'}).status_code, 400)
        (root / 'new.txt').write_text('new')
        self.assertEqual(self.client.get(url, cursor).status_code, 409)

    def test_message_pages_remain_stable_when_history_grows(self):
        messages = [{'role': 'user', 'content': str(index)} for index in range(120)]
        WorkspaceSession.objects.filter(pk=self.id).update(payload={'messages': messages})
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            latest = self.client.get(self.base, {'message_limit': 50}).data
        for query in queries:
            self.assertNotRegex(
                query['sql'], r'(?:SELECT |, )["`]agent_workspacesession["`].["`]payload["`](?:,|\s+FROM)',
            )
        self.assertEqual(latest['messages'], messages[70:])
        self.assertEqual(latest['message_offset'], 70)
        self.assertTrue(latest['has_older_messages'])

        messages.append({'role': 'assistant', 'content': 'later'})
        WorkspaceSession.objects.filter(pk=self.id).update(payload={'messages': messages})
        older = self.client.get(self.base, {'message_limit': 50, 'before_message': 70}).data
        self.assertEqual(older['messages'], messages[20:70])
        self.assertEqual(older['message_offset'], 20)
        first = self.client.get(self.base, {'message_limit': 50, 'before_message': 20}).data
        self.assertEqual(first['messages'], messages[:20])
        self.assertFalse(first['has_older_messages'])
        self.assertEqual(
            self.client.get(self.base, {'message_limit': 1}).data['messages'], messages[-1:],
        )
        self.assertEqual(self.client.get(self.base).data['messages'], messages)
        rejected = self.client.patch(self.base + '?message_limit=101', {'title': 'Rejected'}, format='json')
        self.assertEqual(rejected.status_code, 400)
        self.row.refresh_from_db()
        self.assertNotEqual(self.row.title, 'Rejected')

    def test_versioned_run_freezes_workspace_settings_and_file_version(self):
        project = Project.objects.create(user=self.user, name='Comic')
        self.row.project = project
        self.row.save()
        self.assertEqual(self.upload().status_code, 201)
        saved = self.client.patch(self.base, {'creation_settings': {'aspect_ratio': '9:16'}}, format='json')
        payload = {'text': 'Create', 'ui_context': {'references': [{'path': 'story.txt'}],
                   'creation_settings': {'aspect_ratio': '1:1'}},
                   'working_context': {'schema_version': 1, 'surface': 'comic', 'workspace_id': self.id,
                                       'project_id': str(project.id), 'revision': saved.data['updated_at']}}
        endpoint = f'/api/v1/agent/session/{self.scope}/message/'
        result = self.client.post(endpoint, payload, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        snapshot = result.data['working_context']
        self.assertEqual(snapshot['creation_settings']['aspect_ratio'], '9:16')
        self.assertTrue(snapshot['references'][0]['version'])
        self.client.patch(self.base, {'creation_settings': {'aspect_ratio': '1:1'}}, format='json')
        with patch.object(AgentContextBuilder, 'build', self.build_context), \
                patch.object(AgentGateway, 'stream_response', return_value=iter([{'type': 'done'}])) as stream:
            execute_workspace_run(self.user.id, self.scope, result.data['run_id'])
        context = stream.call_args.kwargs['context']
        self.assertEqual(context['working_context'], snapshot)
        self.assertEqual(context['creation_settings']['aspect_ratio'], '9:16')
        self.assertEqual(context['referenced_files'][0]['version'], snapshot['references'][0]['version'])
        self.assertEqual(self.client.post(endpoint, payload, format='json').status_code, 409)
        latest = self.client.get(self.base)
        payload['working_context']['revision'] = latest.data['updated_at']
        next_run = self.client.post(endpoint, payload, format='json')
        self.assertEqual(next_run.status_code, 200, next_run.data)
        with patch.object(AgentContextBuilder, 'build', self.build_context), \
                patch.object(AgentGateway, 'stream_response', return_value=iter([{'type': 'done'}])) as stream:
            execute_workspace_run(self.user.id, self.scope, next_run.data['run_id'])
        self.assertEqual(stream.call_args.kwargs['context']['creation_settings']['aspect_ratio'], '1:1')

    def test_shared_storyboard_and_canvas_are_bound_to_accepted_versions(self):
        from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
        from apps.content.models import Storyboard
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool
        from apps.projects.storyboard_state import read_storyboards
        from apps.workflows.models import WorkflowCanvas

        project = Project.objects.create(user=self.user, name='Comic')
        self.row.project = project
        self.row.save()
        shot = Storyboard.objects.create(project=project, sequence_number=1, narration_text='Shared text')
        revision = read_storyboards(self.user, project.pk)['revision']
        target = {'id': str(shot.pk), 'base_revision': revision}
        canvas = WorkflowCanvas.objects.create(project=project, created_by=self.user, name='Shared')
        canvas_target = {'id': str(canvas.pk), 'base_revision': canvas.edit_revision}
        response = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {
            'text': 'Read the selected storyboard',
            'working_context': {'schema_version': 1, 'surface': 'comic', 'workspace_id': self.id,
                                'project_id': str(project.pk), 'revision': self.row.updated_at.isoformat(),
                                'storyboard': {**target, 'proposal_canvas_id': str(canvas.pk)}, 'canvas': canvas_target},
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['working_context']['storyboard'],
                         {**target, 'proposal_canvas_id': str(canvas.pk)})
        self.assertEqual(response.data['working_context']['canvas'], canvas_target)
        self.row.refresh_from_db()
        args = {'session_token': session_token(self.row, salt=TEXT_TOKEN_SALT)}
        result = call_tool('workspace.read_shared_storyboard', args)
        self.assertEqual(result['storyboard']['narration_text'], 'Shared text')
        proposal_args = {**args, 'proposal_id': str(uuid4()),
                         'storyboard': {**result['storyboard'], 'narration_text': 'Candidate text'}}
        with self.assertRaises(MCPToolError):
            call_tool('workspace.propose_shared_storyboard', {
                **proposal_args, 'storyboard': {**proposal_args['storyboard'], 'id': str(uuid4())},
            })
        proposal = call_tool('workspace.propose_shared_storyboard', proposal_args)
        self.assertEqual(proposal['status'], 'pending')
        shot.refresh_from_db()
        self.assertEqual(shot.narration_text, 'Shared text')
        decision = self.client.post(
            f"/api/v1/workflows/canvases/{canvas.pk}/state/storyboards/proposals/{proposal['id']}/",
            {'action': 'accept'}, format='json',
        )
        self.assertEqual(decision.status_code, 200, decision.data)
        shot.refresh_from_db()
        self.assertEqual(shot.narration_text, 'Candidate text')
        self.assertEqual(call_tool('workspace.propose_shared_storyboard', proposal_args), decision.data)
        graph = call_tool('workspace.read_shared_canvas', args)
        self.assertEqual(graph['canvas_id'], str(canvas.pk))
        WorkflowCanvas.objects.filter(pk=canvas.pk).update(edit_revision=canvas.edit_revision + 1)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.read_shared_canvas', args)
        shot.narration_text = 'Updated text'
        shot.save()
        with self.assertRaises(MCPToolError):
            call_tool('workspace.read_shared_storyboard', args)

    def test_comic_canvas_proposal_requires_opt_in_and_user_approval(self):
        from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool
        from apps.workflows.graph_state import read_graph
        from apps.workflows.models import WorkflowCanvas, WorkflowNode

        project = Project.objects.create(user=self.user, name='Comic')
        self.row.project = project
        self.row.save()
        canvas = WorkflowCanvas.objects.create(project=project, created_by=self.user, name='Shared')
        node = WorkflowNode.objects.create(canvas=canvas, node_key='text', node_type='text', title='Original')
        state = read_graph(self.user, canvas.pk)
        state['document']['nodes'][0]['title'] = 'Candidate'
        endpoint = f'/api/v1/agent/session/{self.scope}/message/'
        for allow in (False, True):
            self.row.refresh_from_db()
            response = self.client.post(endpoint, {
                'text': 'Prepare a candidate',
                'working_context': {'schema_version': 1, 'surface': 'comic', 'workspace_id': self.id,
                                    'project_id': str(project.pk), 'revision': self.row.updated_at.isoformat(),
                                    'canvas': {'id': str(canvas.pk), 'base_revision': state['revision'],
                                               'allow_proposal': allow}},
            }, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.row.refresh_from_db()
            args = {'session_token': session_token(self.row, salt=TEXT_TOKEN_SALT),
                    'proposal_id': str(uuid4()), 'document': state['document']}
            if not allow:
                with self.assertRaises(MCPToolError):
                    call_tool('workspace.propose_shared_canvas', args)
                self.client.post(f'/api/v1/agent/session/{self.scope}/abort/')
                continue
            self.assertEqual(call_tool('workspace.propose_shared_canvas', args)['status'], 'pending')
            node.refresh_from_db()
            self.assertEqual(node.title, 'Original')
            review = f"/api/v1/workflows/canvases/{canvas.pk}/state/graph/proposals/{args['proposal_id']}/"
            decision = self.client.post(review, {'action': 'accept'}, format='json')
            self.assertEqual(decision.status_code, 200, decision.data)
            node.refresh_from_db()
            self.assertEqual(node.title, 'Candidate')
            self.assertEqual(call_tool('workspace.propose_shared_canvas', args), decision.data)
            with self.assertRaises(MCPToolError):
                call_tool('workspace.propose_shared_canvas', {**args, 'proposal_id': str(uuid4())})

    @override_settings(MCP_ACCESS_TOKEN='workspace-image-test')
    def test_mcp_image_returns_original_bytes_only_for_current_version_and_run(self):
        from base64 import b64decode
        from io import BytesIO

        from PIL import Image
        from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token

        buffer = BytesIO()
        Image.new('RGB', (2, 2), 'red').save(buffer, 'PNG')
        data = buffer.getvalue()
        uploaded = self.upload('reference.png', data)
        self.assertEqual(uploaded.status_code, 201)
        self.row.payload.update(running=True, run_id='image-test')
        self.row.save(update_fields=['payload'])
        token = session_token(self.row, salt=TEXT_TOKEN_SALT)

        def read(version):
            response = self.client.post('/mcp/', {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'workspace.read_image', 'arguments': {
                    'session_token': token, 'path': 'reference.png', 'expected_version': version,
                }},
            }, format='json', HTTP_AUTHORIZATION='Bearer workspace-image-test')
            self.assertEqual(response.status_code, 200)
            return response.json()['result']

        version = uploaded.data['version']
        result = read(version)
        self.assertFalse(result['isError'])
        self.assertEqual(result['structuredContent'], {'path': 'reference.png', 'version': version})
        image = result['content'][1]
        self.assertEqual((image['type'], image['mimeType']), ('image', 'image/png'))
        self.assertEqual(b64decode(image['data']), data)
        context = self.build_context(AgentContextBuilder(), user=self.user, scope_key=self.scope,
                                     run_id='image-test', ui_context={'references': [
                                         {'path': 'reference.png', 'version': version},
                                     ]})
        attachment, = AgentGateway._workspace_image_attachments(context)
        self.assertEqual(attachment['name'], 'reference.png')
        self.assertEqual(b64decode(attachment['uri'].split(',', 1)[1]), data)
        from apps.agent.services.workspace import WorkspaceConflict
        context['referenced_files'][0]['version'] = 'stale'
        with self.assertRaises(WorkspaceConflict):
            AgentGateway._workspace_image_attachments(context)
        self.assertTrue(read('stale')['isError'])
        self.row.payload['running'] = False
        self.row.save(update_fields=['payload'])
        self.assertTrue(read(version)['isError'])

    def test_mcp_text_commit_requires_an_active_text_grant_and_emits_one_event(self):
        from apps.agent.services.generation import TEXT_TOKEN_SALT, session_token
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool

        self.upload()
        self.row.payload.update(running=True, run_id='active')
        self.row.save(update_fields=['payload'])
        args = {'path': 'story.txt', 'session_token': session_token(self.row, salt=TEXT_TOKEN_SALT)}
        read = call_tool('workspace.read_text', args)
        with self.assertRaises(MCPToolError):
            call_tool('workspace.read_text', {**args, 'session_token': session_token(self.row)})
        write = {**args, 'content': 'MCP edit', 'expected_version': read['version'], 'request_id': str(uuid4())}
        receipt = call_tool('workspace.commit_text', write)
        self.assertEqual(call_tool('workspace.commit_text', write), receipt)
        events = self.client.get(self.base + 'file-events/').data['events']
        self.assertEqual([event['version'] for event in events], [read['version'], receipt['version']])
        self.row.payload['running'] = False
        self.row.save(update_fields=['payload'])
        with self.assertRaises(MCPToolError):
            call_tool('workspace.commit_text', write)

    def test_mcp_text_commit_rechecks_grant_before_replacing_staged_file(self):
        from unittest.mock import patch
        from apps.agent.services.generation import TEXT_TOKEN_SALT, authorized_session, session_token
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool

        self.row.payload.update(running=True, run_id='active')
        self.row.save(update_fields=['payload'])
        arguments = {
            'path': 'new.txt', 'content': 'new draft', 'expected_version': '',
            'request_id': str(uuid4()), 'session_token': session_token(self.row, salt=TEXT_TOKEN_SALT),
        }

        checks = 0

        def authorize_then_stop(*args, **kwargs):
            nonlocal checks
            result = authorized_session(*args, **kwargs)
            checks += 1
            if checks == 3:
                self.row.payload['run'] = {'status': 'stopping'}
                self.row.save(update_fields=['payload'])
            return result

        with patch('apps.mcp.toolsets.workspace_text.authorized_session', side_effect=authorize_then_stop):
            with self.assertRaises(MCPToolError):
                call_tool('workspace.commit_text', arguments)
        self.assertEqual(checks, 3)
        self.assertEqual(self.client.get(self.base + 'file-events/').data['events'], [])

    def test_directory_delete_replays_after_receipt_failure(self):
        from apps.agent.services import workspace

        workspace.create_directory(self.row, 'shots')
        self.assertEqual(self.upload(name='shots/story.txt').status_code, 201)
        directory = next(row for row in workspace.list_entries(self.row) if row['path'] == 'shots')
        version = directory['version']
        request_id = uuid4()
        payload = {'path': 'shots', 'expected_version': version, 'request_id': str(request_id)}
        with patch.object(workspace, 'finalize_file_commit', side_effect=RuntimeError('receipt unavailable')):
            with self.assertRaises(RuntimeError):
                workspace.delete_entry(self.row, 'shots', version, request_id)
        self.assertEqual(workspace.list_entries(self.row), [])
        workspace.create_directory(self.row, 'shots')
        self.assertEqual(self.upload(name='shots/new.txt').status_code, 201)
        endpoint = self.base + 'file/'
        response = self.client.delete(endpoint, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.delete(endpoint, payload, format='json').data, response.data)
        self.assertEqual(self.client.get(endpoint, {'path': 'shots/new.txt'}).data['content'], 'hello')
        events = self.client.get(self.base + 'file-events/').data['events']
        self.assertEqual([(item['kind'], item['path']) for item in events], [
            ('directory_created', 'shots'), ('file_committed', 'shots/story.txt'),
            ('directory_created', 'shots'), ('file_committed', 'shots/new.txt'),
            ('file_deleted', 'shots'),
        ])

    def test_create_directory_recovers_missing_receipt_and_emits_one_event(self):
        from apps.agent.services import workspace

        request_id = str(uuid4())
        payload = {'path': 'shots', 'kind': 'directory', 'request_id': request_id}
        with patch.object(workspace, 'finalize_file_commit', side_effect=RuntimeError('receipt unavailable')):
            with self.assertRaises(RuntimeError):
                workspace.create_directory(self.row, 'shots', request_id)
        entries = workspace.list_entries(self.row)
        self.assertEqual([entry['path'] for entry in entries], ['shots'])

        first = self.client.post(self.base + 'files/', payload, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data['version'], entries[0]['version'])
        self.assertEqual(self.client.post(self.base + 'files/', payload, format='json').data, first.data)
        self.assertEqual(self.client.post(self.base + 'files/', {**payload, 'path': 'another'},
                                          format='json').status_code, 409)
        self.assertEqual(self.client.post(self.base + 'files/', {**payload, 'request_id': str(uuid4())},
                                          format='json').status_code, 409)
        events = self.client.get(self.base + 'file-events/').data['events']
        self.assertEqual([(event['kind'], event['path'], event['version']) for event in events],
                         [('directory_created', 'shots', first.data['version'])])

    def test_rename_recovers_missing_receipt_and_emits_one_event(self):
        from apps.agent.services import workspace

        version = self.upload().data['version']
        payload = {'path': 'story.txt', 'name': 'renamed.txt', 'expected_version': version,
                   'request_id': str(uuid4())}
        with patch.object(workspace, 'finalize_file_commit', side_effect=RuntimeError('receipt unavailable')):
            with self.assertRaises(RuntimeError):
                workspace.rename_file(self.row, 'story.txt', 'renamed.txt', version, payload['request_id'])
        response = self.client.patch(self.base + 'file/', payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['version'], version)
        self.assertEqual(self.client.patch(self.base + 'file/', payload, format='json').data, response.data)
        self.assertEqual(self.client.get(self.base + 'file/', {'path': 'renamed.txt'}).data['content'], 'hello')
        events = self.client.get(self.base + 'file-events/').data['events']
        self.assertEqual([event['kind'] for event in events], ['file_committed', 'file_renamed'])
        self.assertEqual(events[1]['previous_path'], 'story.txt')

    def test_text_commit_recovers_replacement_without_rewriting(self):
        from apps.agent.models import WorkspaceFileCommit
        from apps.agent.services import workspace

        version = self.upload().data['version']
        request_id = uuid4()
        original_save = WorkspaceFileCommit.save

        def fail_receipt(instance, *args, **kwargs):
            if kwargs.get('update_fields') == ['receipt']:
                raise RuntimeError('receipt unavailable')
            return original_save(instance, *args, **kwargs)

        with patch.object(WorkspaceFileCommit, 'save', fail_receipt):
            with self.assertRaises(RuntimeError):
                workspace.commit_text(self.row, 'story.txt', 'new text', version, request_id)

        before = self.client.get(self.base + 'file/', {'path': 'story.txt'}).data
        self.assertEqual(before['content'], 'new text')
        events_url = self.base + 'file-events/'
        initial_page = self.client.get(events_url).data
        self.assertEqual([event['version'] for event in initial_page['events']], [version])
        payload = {'path': 'story.txt', 'content': 'new text', 'expected_version': version,
                   'request_id': str(request_id)}
        receipt = self.client.put(self.base + 'file/', payload, format='json')
        self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(receipt.data['version'], before['version'])
        self.assertEqual(self.client.put(self.base + 'file/', payload, format='json').data, receipt.data)
        self.assertEqual(self.client.put(self.base + 'file/', {**payload, 'content': 'different'},
                                         format='json').status_code, 409)
        page = self.client.get(events_url, {'after': initial_page['next_cursor']}).data
        self.assertEqual(len(page['events']), 1)
        self.assertEqual(page['events'][0]['version'], before['version'])
        self.assertEqual(self.client.get(events_url, {'after': page['next_cursor']}).data['events'], [])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(events_url).status_code, 404)

    def test_file_draft_is_shared_without_replacing_original(self):
        project = Project.objects.create(user=self.user, name='Comic drafts')
        self.row.project = project
        self.row.save()
        upload = self.upload()
        self.assertEqual(upload.status_code, 201)
        draft_id = str(uuid4())
        path = self.base + f'file-drafts/{draft_id}/'
        snapshot = {'path': 'story.txt', 'base_version': upload.data['version'], 'content': 'Draft only'}
        created = self.client.put(path, snapshot, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(self.client.put(path, snapshot, format='json').data, created.data)
        self.assertEqual(self.client.get(self.base + 'file/', {'path': 'story.txt'}).data['content'], 'hello')
        saved = self.client.get(self.base)
        endpoint = f'/api/v1/agent/session/{self.scope}/message/'
        accepted = self.client.post(endpoint, {'text': 'Review', 'working_context': {
            'schema_version': 1, 'surface': 'comic', 'workspace_id': self.id,
            'project_id': str(project.id), 'revision': saved.data['updated_at'], 'file_draft_ids': [draft_id],
        }}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        with patch.object(AgentContextBuilder, 'build', self.build_context), \
                patch.object(AgentGateway, 'stream_response', return_value=iter([{'type': 'done'}])) as stream:
            execute_workspace_run(self.user.id, self.scope, accepted.data['run_id'])
        self.assertEqual(stream.call_args.kwargs['context']['shared_file_drafts'], [snapshot])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_creation_preferences_persist_and_reject_invalid_values(self):
        settings = {'aspect_ratio': '9:16', 'image_resolution': '2k',
                    'video_resolution': '720p', 'duration_seconds': 5}
        response = self.client.patch(self.base, {'creation_settings': settings}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(self.base).data['creation_settings'], settings)
        for invalid in ({'duration_seconds': True}, {'aspect_ratio': 'bad'}, {'extra': 1}):
            self.assertEqual(self.client.patch(self.base, {'creation_settings': invalid}, format='json').status_code, 400)
        self.assertEqual(self.client.get(self.base).data['creation_settings'], settings)

    def test_model_selections_survive_partial_updates_and_reload(self):
        from apps.models.models import ModelProvider
        selected = {}
        for kind in ('llm', 'text2image', 'image2video'):
            provider = ModelProvider.objects.create(
                name=f'saved-{kind}', model_name=f'saved-{kind}', provider_type=kind,
                api_url='https://example.com/api', api_key='test-key',
            )
            selected[kind] = str(provider.pk)
            response = self.client.patch(self.base, {'models': {kind: str(provider.pk)}}, format='json')
            self.assertEqual(response.status_code, 200)
            for key, value in selected.items():
                self.assertEqual(response.data['models'][key], value)
        self.assertEqual(self.client.get(self.base).data['models'], selected)
        sessions = self.client.get('/api/v1/agent/workspaces/', {'project': str(self.row.project_id)}).data['results']
        self.assertEqual(next(row for row in sessions if row['id'] == self.id)['models'], selected)
        response = self.client.patch(self.base, {'models': {'text2image': ''}}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['models']['text2image'], '')
        self.assertEqual(response.data['models']['llm'], selected['llm'])
        self.assertEqual(response.data['models']['image2video'], selected['image2video'])
        self.assertEqual(self.client.patch(self.base, {'models': []}, format='json').status_code, 400)

    def test_image_reference_reaches_agent_context_and_message(self):
        from apps.agent.services.context_builder import AgentContextBuilder
        reference = self.upload('reference.jpg', b'fake-jpeg')
        refs = [{'path': 'reference.jpg', 'version': reference.data['version']}]
        context = self.build_context(AgentContextBuilder(), user=self.user, scope_key=self.scope, ui_context={'references': refs})
        self.assertEqual(context['referenced_files'][0]['mime'], 'image/jpeg')
        self.assertNotIn('absolute_path', context['referenced_files'][0])
        with override_settings(AGENT_RUNTIME_MOUNT_WORKSPACES=True):
            legacy = self.build_context(AgentContextBuilder(), user=self.user, scope_key=self.scope,
                                        ui_context={'references': refs})
        self.assertEqual(legacy['referenced_files'][0]['absolute_path'],
                         f'/runtime/workspaces/{self.user.pk}/{self.row.project_id}/reference.jpg')
        message = AgentGateway._message_with_references('根据这张图片生成视频', context)
        self.assertIn('reference.jpg', message)
        self.assertIn('reference_paths', message)
        self.assertIn('先读取', message)
        response = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {
            'text': '根据这张图片生成视频', 'ui_context': {'references': refs},
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.payload['messages'][-1]['extra']['references'], refs)
        self.assertEqual(self.row.payload['run']['request']['ui_context']['references'], refs)

    def test_invalid_reference_is_rejected_before_queuing(self):
        for path in ('missing.jpg', '../other.jpg'):
            response = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {
                'text': '查看图片', 'ui_context': {'references': [{'path': path}]},
            }, format='json')
            self.assertEqual(response.status_code, 400)
        self.queue.assert_not_called()

    def test_owner_and_scope_isolation(self):
        self.client.force_authenticate(self.other)
        for endpoint in ('', 'files/', 'file/?path=story.txt'):
            self.assertEqual(self.client.get(self.base + endpoint).status_code, 404)
        self.assertEqual(self.client.post('/api/v1/agent/session/init/', {'scope_key': self.scope}, format='json').status_code, 404)
        self.assertEqual(self.client.get('/api/v1/agent/workspaces/').data['results'], [])

    @override_settings(AGENT_RUNTIME_MOUNT_WORKSPACES=True)
    def test_runtime_binding_requires_current_project_owner(self):
        from django.conf import settings
        from django.http import Http404

        gateway = AgentGateway()
        gateway.bind_workspace(self.user.pk, self.scope)
        self.assertNotEqual(gateway.project_directory, settings.AGENT_SERVER_WORKSPACE_PATH)
        Project.objects.filter(pk=self.row.project_id).update(user=self.other)
        with self.assertRaises(Http404):
            gateway.bind_workspace(self.user.pk, self.scope)
        self.assertEqual(gateway.project_directory, settings.AGENT_SERVER_WORKSPACE_PATH)

    def test_rename_preserves_content_and_rejects_conflicts(self):
        self.client.post(self.base + 'files/', {'path': 'scripts', 'kind': 'directory'}, format='json')
        uploaded = self.upload('scripts/story.txt', b'original')
        data = {'path': 'scripts/story.txt', 'name': 'renamed.txt', 'expected_version': uploaded.data['version']}
        for name in ('../outside.txt', '.hidden', 'nested/name.txt', '', None):
            self.assertEqual(self.client.patch(self.base + 'file/', {**data, 'name': name}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(self.base + 'file/', {**data, 'expected_version': 'stale'}, format='json').status_code, 409)
        self.upload('scripts/existing.txt', b'keep')
        self.assertEqual(self.client.patch(self.base + 'file/', {**data, 'name': 'existing.txt'}, format='json').status_code, 409)
        self.assertEqual((workspace_root(self.row) / 'scripts/existing.txt').read_bytes(), b'keep')
        result = self.client.patch(self.base + 'file/', data, format='json')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['path'], 'scripts/renamed.txt')
        self.assertNotIn('operation', result.data)
        events = self.client.get(self.base + 'file-events/').data['events']
        renames = [event for event in events if event['kind'] == 'file_renamed']
        self.assertEqual([(event['previous_path'], event['path'], event['version']) for event in renames],
                         [('scripts/story.txt', 'scripts/renamed.txt', result.data['version'])])
        self.assertEqual(self.client.get(self.base + 'file/', {'path': result.data['path']}).data['content'], 'original')
        self.assertFalse((workspace_root(self.row) / data['path']).exists())

    def test_rename_rejects_other_owners_symlinks_and_running_sibling(self):
        uploaded = self.upload()
        data = {'path': 'story.txt', 'name': 'new.txt', 'expected_version': uploaded.data['version']}
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.patch(self.base + 'file/', data, format='json').status_code, 404)
        self.client.force_authenticate(self.user)
        sibling = WorkspaceSession.objects.create(user=self.user, project=self.row.project, payload={'running': True})
        self.assertEqual(self.client.patch(self.base + 'file/', data, format='json').status_code, 409)
        sibling.payload = {}
        sibling.save()
        (workspace_root(self.row) / 'link.txt').symlink_to('story.txt')
        self.assertEqual(self.client.patch(self.base + 'file/', {**data, 'path': 'link.txt'}, format='json').status_code, 400)
        self.assertEqual((workspace_root(self.row) / 'story.txt').read_bytes(), b'hello')

    def test_files_versions_and_delete_conflict(self):
        self.assertEqual(self.client.post(self.base + 'files/', {'path': 'scripts', 'kind': 'directory'}, format='json').status_code, 201)
        upload = self.upload('scripts/story.txt')
        self.assertEqual(upload.status_code, 201)
        old = upload.data['version']
        self.assertEqual(self.upload('scripts/story.txt', b'overwrite').status_code, 409)
        files = self.client.get(self.base + 'files/').data['entries']
        directory = next(e for e in files if e['kind'] == 'directory')
        saved = self.client.put(self.base + 'file/', {'path': 'scripts/story.txt', 'content': 'changed', 'expected_version': old}, format='json')
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.put(self.base + 'file/', {'path': 'scripts/story.txt', 'content': 'lost', 'expected_version': old}, format='json').status_code, 409)
        self.assertEqual(self.client.delete(self.base + 'file/', {'path': 'scripts', 'expected_version': directory['version']}, format='json').status_code, 409)
        self.assertEqual(self.client.get(self.base + 'file/', {'path': 'scripts/story.txt'}).data['content'], 'changed')
        directory = next(e for e in self.client.get(self.base + 'files/').data['entries'] if e['kind'] == 'directory')
        response = self.client.delete(self.base + 'file/', {
            'path': 'scripts', 'expected_version': directory['version'],
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'deleted': True})
        events = self.client.get(self.base + 'file-events/').data['events']
        deletes = [event for event in events if event['kind'] == 'file_deleted']
        self.assertEqual([(event['path'], event['version']) for event in deletes],
                         [('scripts', directory['version'])])

    def test_delete_checks_only_target_in_large_workspace(self):
        from apps.agent.services import workspace

        workspace.create_directory(self.row, 'shots')
        file = self.upload('keep.txt')
        self.upload('shots/scene.txt')
        directory = next(entry for entry in workspace.list_entries(self.row) if entry['path'] == 'shots')
        root = workspace_root(self.row)
        unrelated = root / 'unrelated'
        unrelated.mkdir()
        for index in range(3000):
            (unrelated / f'asset-{index:04}.txt').touch()

        self.assertEqual(self.client.get(self.base + 'files/').status_code, 400)
        endpoint = self.base + 'file/'
        query = {'metadata': '1', 'path': 'shots'}
        self.assertNotIn('version', self.client.get(endpoint, query).data['entry'])
        snapshot = self.client.get(endpoint, {**query, 'descendants': '1'}).data['entry']
        self.assertEqual(snapshot['file_count'], 1)
        self.assertEqual(snapshot['version'], directory['version'])
        self.assertIsNone(self.client.get(endpoint, {**query, 'path': 'missing.txt'}).data['entry'])
        self.assertEqual(self.client.get(endpoint, {**query, 'path': 'keep.txt'}).data['entry']['version'],
                         file.data['version'])
        for path, revision in [('keep.txt', file.data['version']), ('shots', directory['version'])]:
            response = self.client.delete(self.base + 'file/', {
                'path': path, 'expected_version': revision, 'request_id': str(uuid4()),
            }, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertFalse((root / path).exists())
        self.assertEqual(len(list(unrelated.iterdir())), 3000)

    def test_symlinks_and_path_escape(self):
        external = Path(self.tmp.name) / 'private.txt'
        external.write_text('do not read')
        (workspace_root(self.row) / 'leak').symlink_to(external)
        for path in ('../private.txt', '/private.txt', 'leak', '.env'):
            self.assertEqual(self.client.get(self.base + 'file/', {'path': path}).status_code, 400)
        self.assertEqual(self.upload('leak', b'do not overwrite').status_code, 400)
        self.assertEqual(external.read_text(), 'do not read')
        self.assertEqual(self.client.get(self.base + 'files/').data['entries'], [])

    def test_persistent_history_and_model_validation(self):
        manager = AgentSessionManager()
        for i in range(25):
            manager.append_message(self.user.id, self.scope, 'user', f'Message {i}')
        self.assertEqual(len(AgentSessionManager().get_session(self.user.id, self.scope)['messages']), 25)
        self.assertEqual(len(self.client.get(self.base).data['messages']), 25)
        self.assertEqual(self.client.patch(self.base, {'models': {'image2video': 'not-a-uuid'}}, format='json').status_code, 400)

    def test_message_request_replay_does_not_enqueue_or_append_twice(self):
        endpoint = f'/api/v1/agent/session/{self.scope}/message/'
        body = {'text': 'Create once', 'request_id': str(uuid4())}
        first = self.client.post(endpoint, body, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        second = self.client.post(endpoint, body, format='json')
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(first.data, second.data)
        self.assertEqual(self.queue.call_count, 1)
        detail = self.client.get(self.base).data
        self.assertEqual(sum(m['role'] == 'user' for m in detail['messages']), 1)
        different = self.client.post(endpoint, {**body, 'text': 'Changed'}, format='json')
        self.assertEqual(different.status_code, 409)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(endpoint, body, format='json').status_code, 404)

    def test_message_receipt_survives_completed_run(self):
        endpoint = f'/api/v1/agent/session/{self.scope}/message/'
        body = {'text': 'Create once', 'request_id': str(uuid4())}
        first = self.client.post(endpoint, body, format='json')
        with patch.object(AgentGateway, 'stream_response', return_value=iter([
            {'type': 'message', 'content': 'Created'}, {'type': 'done'},
        ])):
            execute_workspace_run(self.user.id, self.scope, first.data['run_id'])
        self.assertEqual(self.client.post(endpoint, body, format='json').data, first.data)
        self.assertEqual(self.queue.call_count, 1)

    def test_run_lock_stop_and_stream_persistence(self):
        manager = AgentSessionManager()
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': 'Create a story'}, format='json')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': 'duplicate'}, format='json').status_code, 409)
        token = str(RefreshToken.for_user(self.user).access_token)
        with patch.object(AgentGateway, 'stream_response', return_value=iter([{'type': 'message', 'content': 'Created'}, {'type': 'done'}])):
            execute_workspace_run(self.user.id, self.scope, first.data['stream_token'])
            response = self.client.get(f'/api/v1/agent/session/{self.scope}/stream/', {'access_token': token, 'stream_token': first.data['stream_token']})
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'Created', b''.join(response.streaming_content))
        self.assertFalse(manager.get_session(self.user.id, self.scope)['running'])
        self.assertEqual(manager.get_session(self.user.id, self.scope)['messages'][-1]['content'], 'Created')
        gateway = AgentGateway()
        gateway.bind_workspace(self.user.id, self.scope)
        from django.conf import settings
        self.assertEqual(gateway.project_directory, settings.AGENT_SERVER_WORKSPACE_PATH)
        with override_settings(AGENT_RUNTIME_MOUNT_WORKSPACES=True):
            gateway.bind_workspace(self.user.id, self.scope)
        self.assertEqual(gateway.project_directory, f'/runtime/workspaces/{self.user.id}/{self.row.project_id}')
        with override_settings(AGENT_RUNTIME_MOUNT_WORKSPACES=False):
            gateway.bind_workspace(self.user.id, self.scope)
        self.assertEqual(gateway.project_directory, settings.AGENT_SERVER_WORKSPACE_PATH)

    def test_refresh_disconnect_does_not_execute_or_stop_worker(self):
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json')
        run_id = first.data['run_id']
        self.queue.assert_called_once_with('apps.agent.tasks.execute_workspace_agent',
            args=[self.user.id, self.scope, run_id], task_id=run_id, queue='agent', retry=False)
        token = str(RefreshToken.for_user(self.user).access_token)
        endpoint = f'/api/v1/agent/session/{self.scope}/stream/'
        params = {'access_token': token, 'stream_token': run_id}
        with patch.object(AgentGateway, 'stream_response') as execute:
            response = self.client.get(endpoint, params)
            stream = iter(response.streaming_content)
            snapshot = next(stream)
            self.assertIn(b'snapshot', snapshot)
            response._iterator.close()
            execute.assert_not_called()
        self.assertTrue(AgentSessionManager().get_session(self.user.id, self.scope)['running'])
        with patch.object(AgentGateway, 'stream_response', return_value=iter([
            {'type': 'token', 'content': '恢复后的完整回复'}, {'type': 'done'},
        ])) as execute:
            execute_workspace_run(self.user.id, self.scope, run_id)
            execute_workspace_run(self.user.id, self.scope, run_id)
            execute.assert_called_once()
        for _ in range(2):
            reconnected = self.client.get(endpoint, {**params, 'last_event_id': '0-0'})
            body = b''.join(reconnected.streaming_content).decode()
            self.assertIn('恢复后的完整回复', body)
            self.assertIn('completed', body)
        self.assertEqual(len(self.client.get(self.base).data['messages']), 2)

    def test_agent_exception_finishes_task_and_allows_next_run(self):
        from apps.agent.tasks import execute_workspace_agent

        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json')
        with patch.object(AgentGateway, 'stream_response', side_effect=requests.ConnectionError('connection refused')):
            execute_workspace_agent.run(self.user.id, self.scope, first.data['run_id'])
        detail = self.client.get(self.base).data
        self.assertFalse(detail['running'])
        self.assertEqual(detail['run']['status'], 'failed')
        self.assertTrue(detail['run']['message']['error'])
        self.assertEqual(MemoryRunEvents.entries[first.data['run_id']][-1][1], {'type': 'done', 'status': 'failed'})
        second = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '继续创作'}, format='json')
        self.assertEqual(second.status_code, 200)

    def test_runtime_auth_error_is_shown_without_infrastructure_misdirection(self):
        from apps.agent.services.opencode_runtime import AgentRuntimeError

        first = self.client.post(
            f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json',
        )
        error = 'Agent 运行服务认证失败，请检查 AGENT_SERVER_PASSWORD。'
        with patch.object(AgentGateway, 'stream_response', side_effect=AgentRuntimeError(error)):
            execute_workspace_run(self.user.id, self.scope, first.data['run_id'])
        detail = self.client.get(self.base).data
        self.assertEqual(detail['run']['status'], 'failed')
        self.assertFalse(detail['running'])
        self.assertEqual(detail['run']['message']['error'], error)

    def test_project_read_is_bound_to_accepted_run_and_redacted_from_history(self):
        from apps.content.models import Storyboard
        from apps.mcp.errors import MCPToolError
        from apps.mcp.registry import call_tool

        self.row.project = Project.objects.create(user=self.user, name='Comic')
        self.row.save()
        Storyboard.objects.create(project=self.row.project, sequence_number=1, narration_text='Current project text')
        response = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {
            'text': 'Read my storyboards', 'working_context': {
                'schema_version': 1, 'surface': 'comic', 'workspace_id': self.id,
                'project_id': str(self.row.project_id), 'revision': self.row.updated_at.isoformat(),
                'project_read': True,
            },
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['working_context']['project_read'])
        captured = {}

        def respond(**kwargs):
            token = kwargs['context']['project_read_token']
            captured['token'] = token
            result = call_tool('workspace.read_project_state', {'session_token': token, 'view': 'storyboards'})
            self.assertEqual(result['document']['storyboards'][0]['narration_text'], 'Current project text')
            yield {'type': 'token', 'content': token}
            yield {'type': 'done'}

        with patch.object(AgentContextBuilder, 'build', self.build_context), \
                patch.object(AgentGateway, 'stream_response', side_effect=respond):
            execute_workspace_run(self.user.id, self.scope, response.data['run_id'])
        detail = self.client.get(self.base).data
        self.assertNotIn(captured['token'], str(detail))
        self.assertIn('[会话授权已省略]', detail['run']['message']['content'])
        with self.assertRaises(MCPToolError):
            call_tool('workspace.read_project_state', {'session_token': captured['token']})

    def test_worker_control_channel_is_project_scoped(self):
        from config.celery_app import app

        self.assertEqual(app.control.mailbox.namespace, 'ai_story')

    def test_stream_cannot_access_other_owner_or_inject_cursor(self):
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json')
        endpoint = f'/api/v1/agent/session/{self.scope}/stream/'
        other_token = str(RefreshToken.for_user(self.other).access_token)
        token = str(RefreshToken.for_user(self.user).access_token)
        self.assertEqual(self.client.get(endpoint, {'access_token': other_token, 'stream_token': first.data['run_id']}).status_code, 404)
        self.assertEqual(self.client.get(endpoint, {'access_token': token, 'stream_token': first.data['run_id'], 'last_event_id': '$'}).status_code, 400)

    def test_stop_queued_run_prevents_prompt_submission(self):
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json')
        self.assertEqual(self.client.post(f'/api/v1/agent/session/{self.scope}/clear/').status_code, 409)
        endpoint = f'/api/v1/agent/session/{self.scope}/abort/'
        self.assertEqual(self.client.post(endpoint, {'run_id': 'previous-run'}, format='json').status_code, 409)
        self.assertTrue(self.client.get(self.base).data['running'])
        self.assertEqual(self.client.post(endpoint, {'run_id': first.data['run_id']}, format='json').status_code, 200)
        with patch.object(AgentGateway, 'stream_response') as execute:
            execute_workspace_run(self.user.id, self.scope, first.data['run_id'])
            execute.assert_not_called()
        detail = self.client.get(self.base).data
        self.assertFalse(detail['running'])
        self.assertEqual(detail['run']['status'], 'stopped')
        self.assertNotIn('request', detail['run'])

    def test_failed_queue_releases_run_and_records_error(self):
        self.queue.side_effect = ConnectionError('queue offline')
        response = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json')
        self.assertEqual(response.status_code, 503)
        detail = self.client.get(self.base).data
        self.assertFalse(detail['running'])
        self.assertEqual(detail['run']['status'], 'failed')
        self.assertIn('队列', detail['messages'][-1]['extra']['error'])

    def test_duplicate_worker_claim_does_not_replay_prompt(self):
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': '后台创作'}, format='json')
        run_id = first.data['run_id']
        MemoryRunEvents.claimed.add(run_id)
        with patch.object(AgentGateway, 'stream_response') as execute:
            execute_workspace_run(self.user.id, self.scope, run_id)
            execute.assert_not_called()
            run = AgentSessionManager().get_session(self.user.id, self.scope)['run']
            run['status'] = 'running'
            AgentSessionManager().update_session(self.user.id, self.scope, run=run)
            MemoryRunEvents.claimed.discard(run_id)
            execute_workspace_run(self.user.id, self.scope, run_id)
            execute.assert_not_called()
        self.assertTrue(self.client.get(self.base).data['running'])

    def test_recreated_empty_directory_has_a_new_version(self):
        self.client.post(self.base + 'files/', {'kind': 'directory', 'path': 'empty'}, format='json')
        old = self.client.get(self.base + 'files/').data['entries'][0]['version']
        self.client.delete(self.base + 'file/', {'path': 'empty', 'expected_version': old}, format='json')
        self.client.post(self.base + 'files/', {'kind': 'directory', 'path': 'empty'}, format='json')
        self.assertEqual(self.client.delete(self.base + 'file/', {'path': 'empty', 'expected_version': old}, format='json').status_code, 409)

    def test_form_reply_is_scoped_to_owner_and_validates_payload(self):
        manager = AgentSessionManager()
        manager.update_session(self.user.id, self.scope, agent_session_id='remote_1', pending_forms=[{'id': 'f1'}])
        manager.append_message(self.user.id, self.scope, 'assistant', '', extra={
            'forms': [{'id': 'f1', 'state': {'status': 'pending'}}],
        })
        endpoint = f'/api/v1/agent/session/{self.scope}/form/f1/reply/'
        with patch('apps.agent.services.opencode_runtime.OpenCodeRuntime.request_v2') as remote:
            self.client.force_authenticate(self.other)
            self.assertEqual(self.client.post(endpoint, {'answer': {'genre': '悬疑'}}, format='json').status_code, 404)
            remote.assert_not_called()
            self.client.force_authenticate(self.user)
            for answer in (None, [], {'genre': {'invalid': True}}, {'genre': [1]}):
                self.assertEqual(self.client.post(endpoint, {'answer': answer}, format='json').status_code, 400)
            remote.assert_not_called()
            self.assertEqual(self.client.post(endpoint, {'answer': {'genre': '悬疑', 'confirm': False}}, format='json').status_code, 200)
            remote.assert_called_once_with('POST', '/api/session/remote_1/form/f1/reply', json={'answer': {'genre': '悬疑', 'confirm': False}})
        self.assertEqual(manager.get_session(self.user.id, self.scope)['pending_forms'], [])
        saved_form = self.client.get(self.base).data['messages'][-1]['extra']['forms'][0]
        self.assertEqual(saved_form['state'], {'status': 'answered', 'answer': {'genre': '悬疑', 'confirm': False}})

    def test_form_reply_reports_runtime_validation_errors(self):
        AgentSessionManager().update_session(self.user.id, self.scope, agent_session_id='remote_1')
        response = requests.Response()
        response.status_code = 400
        with patch('apps.agent.services.opencode_runtime.OpenCodeRuntime.request_v2', side_effect=requests.HTTPError(response=response)):
            result = self.client.post(f'/api/v1/agent/session/{self.scope}/form/f1/reply/', {'answer': {}}, format='json')
        self.assertEqual(result.status_code, 400)
        self.assertIn('答案', result.data['error'])

    def test_stream_persists_reasoning_tools_and_form_answers(self):
        first = self.client.post(f'/api/v1/agent/session/{self.scope}/message/', {'text': 'Create'}, format='json')
        token = str(RefreshToken.for_user(self.user).access_token)
        form = {'id': 'f1', 'title': '类型', 'fields': [{'key': 'genre', 'type': 'string'}], 'state': {'status': 'pending'}}
        events = [
            {'type': 'reasoning', 'content': '计划'},
            {'type': 'tool_call', 'tool': 'question', 'status': 'running', 'part': {'id': 't1', 'input': '类型'}},
            {'type': 'form', 'form': form},
            {'type': 'form', 'form': {'id': 'f1', 'state': {'status': 'answered', 'answer': {'genre': '悬疑'}}}},
            {'type': 'tool_call', 'tool': 'question', 'status': 'completed', 'part': {'id': 't1', 'output': '悬疑'}},
            {'type': 'message', 'content': '继续创作'},
            {'type': 'done'},
        ]
        with patch.object(AgentGateway, 'stream_response', return_value=iter(events)):
            execute_workspace_run(self.user.id, self.scope, first.data['stream_token'])
            response = self.client.get(f'/api/v1/agent/session/{self.scope}/stream/', {'access_token': token, 'stream_token': first.data['stream_token']})
            b''.join(response.streaming_content)
        detail = self.client.get(self.base).data
        extra = detail['messages'][-1]['extra']
        self.assertEqual(extra['reasoning'], '计划')
        self.assertEqual(len(extra['processParts']), 1)
        self.assertEqual(extra['processParts'][0]['input'], '类型')
        self.assertEqual(extra['processParts'][0]['status'], 'completed')
        self.assertEqual(extra['forms'][0]['fields'], form['fields'])
        self.assertEqual(extra['forms'][0]['state']['status'], 'answered')
        self.assertEqual(detail['pending_forms'], [])

    def test_project_sessions_share_files_but_not_messages(self):
        self.upload()
        response = self.client.post('/api/v1/agent/workspaces/', {'project': str(self.row.project_id)}, format='json')
        self.assertEqual(response.status_code, 201)
        other_base = f"/api/v1/agent/workspaces/{response.data['id']}/"
        self.assertEqual(self.client.get(other_base + 'file/', {'path': 'story.txt'}).data['content'], 'hello')
        AgentSessionManager().append_message(self.user.id, self.scope, 'user', 'private conversation')
        self.assertEqual(self.client.get(other_base).data['messages'], [])
        self.assertEqual(len(self.client.get('/api/v1/agent/workspaces/', {'project': str(self.row.project_id)}).data['results']), 2)
        self.row.payload = {'running': True}
        self.row.save()
        revision = self.client.get(other_base + 'file/', {'path': 'story.txt'}).data['version']
        self.assertEqual(self.client.delete(other_base + 'file/', {'path': 'story.txt', 'expected_version': revision}, format='json').status_code, 409)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post('/api/v1/agent/workspaces/', {'project': str(self.row.project_id)}, format='json').status_code, 404)
        self.assertEqual(self.client.get('/api/v1/agent/workspaces/', {'project': str(self.row.project_id)}).status_code, 404)

    def test_different_projects_do_not_share_files(self):
        self.upload()
        response = self.client.post('/api/v1/agent/workspaces/', {}, format='json')
        self.assertNotEqual(response.data['project'], str(self.row.project_id))
        self.assertEqual(self.client.get(f"/api/v1/agent/workspaces/{response.data['id']}/files/").data['entries'], [])

    def test_project_running_lock_and_invalid_project(self):
        other = self.client.post('/api/v1/agent/workspaces/', {'project': str(self.row.project_id)}, format='json').data
        manager = AgentSessionManager()
        manager.begin_workspace_run(self.user.id, self.scope, 'run-1')
        response = self.client.post(
            f"/api/v1/agent/session/{other['scope_key']}/message/", {'text': '继续创作'}, format='json',
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['active_session_id'], str(self.row.pk))
        manager.finish_workspace_run(self.user.id, self.scope, 'run-1')
        manager.begin_workspace_run(self.user.id, other['scope_key'], 'run-2')
        self.assertTrue(manager.get_session(self.user.id, other['scope_key'])['running'])
        self.assertEqual(self.client.post('/api/v1/agent/workspaces/', {'project': 'invalid'}, format='json').status_code, 400)
        self.assertEqual(self.client.get('/api/v1/agent/workspaces/', {'project': 'invalid'}).status_code, 400)

    def test_legacy_migration_preserves_files_and_conversations(self):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        legacy = WorkspaceSession.objects.create(user=self.user, payload={'messages': [{'role': 'user', 'content': 'old'}]})
        old_root = workspace_root(legacy)
        (old_root / 'old.txt').write_text('existing content')
        migrate = import_module('apps.agent.migrations.0003_workspacesession_project').attach_projects
        migrate(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        legacy.refresh_from_db()
        self.assertEqual(legacy.project_id, legacy.id)
        self.assertEqual(workspace_root(legacy), old_root)
        self.assertEqual((workspace_root(legacy) / 'old.txt').read_text(), 'existing content')
        self.assertEqual(legacy.payload['messages'][0]['content'], 'old')
        migrate(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))

    def test_project_rename_does_not_rename_workflows(self):
        from apps.workflows.models import WorkflowCanvas
        canvas = WorkflowCanvas.objects.create(project=self.row.project, created_by=self.user, name='工作流 A')
        self.assertEqual(self.client.patch(f'/api/v1/projects/projects/{self.row.project_id}/', {'name': '我的漫剧'}, format='json').status_code, 200)
        canvas.refresh_from_db()
        self.assertEqual(canvas.name, '工作流 A')
        self.assertEqual(self.client.get('/api/v1/workflows/canvases/', {'project': str(self.row.project_id)}).status_code, 200)
