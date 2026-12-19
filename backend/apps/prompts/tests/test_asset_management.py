from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.projects.models import Project, ProjectAssetBinding
from apps.prompts.models import GlobalVariable


class AssetManagementTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='asset-owner')
        self.other = get_user_model().objects.create_user(username='other-owner')
        self.client.force_authenticate(self.user)
        self.project = Project.objects.create(user=self.user, name='Project')
        self.asset = GlobalVariable.objects.create(key='Original', created_by=self.user, variable_type='video', value='/clip.mp4')
        ProjectAssetBinding.objects.create(project=self.project, asset=self.asset)
        self.url = reverse('globalvariable-detail', args=[self.asset.pk])

    def test_rename_keeps_binding_and_media(self):
        response = self.client.patch(self.url, {'key': ' Renamed '}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.key, 'Renamed')
        self.assertEqual(self.asset.value, '/clip.mp4')
        self.assertTrue(self.project.asset_bindings.filter(asset=self.asset).exists())

    def test_empty_and_duplicate_names_are_rejected(self):
        GlobalVariable.objects.create(key='Taken', created_by=self.user)
        for name in (' ', 'Taken'):
            self.assertEqual(self.client.patch(self.url, {'key': name}, format='json').status_code, 400)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.key, 'Original')

    def test_delete_removes_project_bindings(self):
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(GlobalVariable.objects.filter(pk=self.asset.pk).exists())
        self.assertFalse(self.project.asset_bindings.exists())

    def test_other_users_cannot_modify_or_delete_assets(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.patch(self.url, {'key': 'Changed'}, format='json').status_code, 404)
        self.assertEqual(self.client.delete(self.url).status_code, 404)

    def test_system_asset_requires_admin_for_changes_and_reports_permissions(self):
        self.asset.scope = 'system'
        self.asset.save()
        self.assertEqual(self.client.patch(self.url, {'key': 'Changed'}, format='json').status_code, 403)
        self.assertEqual(self.client.delete(self.url).status_code, 403)
        response = self.client.get(reverse('project-available-assets', args=[self.project.pk]))
        self.assertFalse(response.data['results'][0]['can_edit'])
        self.user.is_staff = True
        self.user.save()
        response = self.client.patch(self.url, {'key': 'System renamed'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
