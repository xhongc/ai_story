from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase
from apps.agent.models import WorkspaceSession
from apps.projects.models import Project
from apps.workflows.models import WorkflowCanvas, WorkflowNodeRun


class ProjectDeletionTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('delete-user')
        self.client.force_authenticate(self.user)
        self.project = Project.objects.create(user=self.user, name='Delete project', original_topic='')
        self.canvas = WorkflowCanvas.objects.create(project=self.project, created_by=self.user, name='Delete workflow')

    def test_delete_project_removes_workflows_and_sessions(self):
        session = WorkspaceSession.objects.create(user=self.user, project=self.project)
        response = self.client.delete(f'/api/v1/projects/projects/{self.project.pk}/')
        self.assertEqual(response.status_code, 204)
        self.assertFalse(WorkflowCanvas.objects.filter(pk=self.canvas.pk).exists())
        self.assertFalse(WorkspaceSession.objects.filter(pk=session.pk).exists())

    def test_running_agent_prevents_project_deletion(self):
        WorkspaceSession.objects.create(user=self.user, project=self.project, payload={'running': True})
        response = self.client.delete(f'/api/v1/projects/projects/{self.project.pk}/')
        self.assertEqual(response.status_code, 409)
        self.assertIn('漫剧会话', str(response.data))
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())

    def test_workflow_delete_and_running_guard(self):
        run = WorkflowNodeRun.objects.create(canvas=self.canvas, node_type='image_generation', status='running')
        endpoint = f'/api/v1/workflows/canvases/{self.canvas.pk}/'
        self.assertEqual(self.client.delete(endpoint).status_code, 409)
        self.assertEqual(self.client.delete(f'/api/v1/projects/projects/{self.project.pk}/').status_code, 409)
        run.status = 'completed'
        run.save()
        self.assertEqual(self.client.delete(endpoint).status_code, 204)

    def test_cannot_delete_other_users_project_or_workflow(self):
        self.client.force_authenticate(get_user_model().objects.create_user('other-delete-user'))
        self.assertEqual(self.client.delete(f'/api/v1/projects/projects/{self.project.pk}/').status_code, 404)
        self.assertEqual(self.client.delete(f'/api/v1/workflows/canvases/{self.canvas.pk}/').status_code, 404)

    def test_running_other_project_does_not_block_deletion(self):
        other = Project.objects.create(user=self.user, name='Current busy project', original_topic='')
        WorkspaceSession.objects.create(user=self.user, project=other, payload={'running': True})
        response = self.client.delete(f'/api/v1/projects/projects/{self.project.pk}/')
        self.assertEqual(response.status_code, 204)
        self.assertTrue(Project.objects.filter(pk=other.pk).exists())
