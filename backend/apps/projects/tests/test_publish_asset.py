import io
import shutil

from PIL import Image
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.projects.models import Project, ProjectAssetBinding
from apps.prompts.models import GlobalVariable


class ProjectAssetPublishingTests(APITestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(shutil.rmtree, self.media)
        self.user = get_user_model().objects.create_user(username='publisher', password='test')
        self.other = get_user_model().objects.create_user(username='other', password='test')
        self.client.force_authenticate(self.user)
        self.project = Project.objects.create(user=self.user, name='Project')
        self.other_project = Project.objects.create(user=self.other, name='Other')

    def publish(self, **overrides):
        payload = {
            'key': 'clip', 'variable_type': 'video', 'scope': 'system',
            'video_file': SimpleUploadedFile('clip.mp4', b'test-video', content_type='video/mp4'),
        }
        payload.update(overrides)
        return self.client.post(reverse('project-publish-asset', args=[self.project.pk]), payload, format='multipart')

    def test_video_is_owned_bound_and_returned_with_url(self):
        response = self.publish()
        self.assertEqual(response.status_code, 201, response.data)
        asset = GlobalVariable.objects.get(pk=response.data['asset']['id'])
        self.assertEqual(asset.scope, 'user')
        self.assertTrue(asset.is_active)
        listed = self.client.get(reverse('project-available-assets', args=[self.project.pk]), {'bound_only': 'true'})
        self.assertIn(str(asset.pk), {str(item['id']) for item in listed.data['results']})
        self.assertEqual(asset.created_by, self.user)
        self.assertTrue(ProjectAssetBinding.objects.filter(project=self.project, asset=asset).exists())
        self.assertTrue(response.data['asset']['video_url'].endswith('.mp4'))
        self.assertEqual(asset.get_typed_value(), asset.video_file.url)

    def test_project_filter_excludes_unbound_and_other_users_assets(self):
        bound = GlobalVariable.objects.create(key='bound', created_by=self.user)
        unbound = GlobalVariable.objects.create(key='unbound', created_by=self.user)
        private = GlobalVariable.objects.create(key='private', created_by=self.other)
        ProjectAssetBinding.objects.create(project=self.project, asset=bound)
        ProjectAssetBinding.objects.create(project=self.project, asset=private)
        url = reverse('project-available-assets', args=[self.project.pk])
        response = self.client.get(url, {'bound_only': 'true'})
        self.assertEqual({str(item['id']) for item in response.data['results']}, {str(bound.pk)})
        response = self.client.get(url)
        self.assertEqual({str(item['id']) for item in response.data['results']}, {str(bound.pk), str(unbound.pk)})

    def test_rejects_wrong_type_missing_file_and_other_project(self):
        self.assertEqual(self.publish(variable_type='string').status_code, 400)
        self.assertEqual(self.publish(video_file=SimpleUploadedFile('bad.html', b'bad', content_type='text/html')).status_code, 400)
        response = self.client.post(reverse('project-publish-asset', args=[self.project.pk]), {'key': 'none', 'variable_type': 'video'}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse('project-publish-asset', args=[self.other_project.pk]), {}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(GlobalVariable.objects.exists())

    def test_image_publishes_and_duplicate_key_does_not_create_another_asset(self):
        image = io.BytesIO()
        Image.new('RGB', (2, 2)).save(image, format='PNG')
        response = self.publish(
            key='picture', variable_type='image',
            image_file=SimpleUploadedFile('picture.png', image.getvalue(), content_type='image/png'),
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data['asset']['image_url'].endswith('.png'))
        self.assertEqual(self.publish(key='picture').status_code, 400)
        self.assertEqual(GlobalVariable.objects.count(), 1)
        self.assertEqual(ProjectAssetBinding.objects.count(), 1)

    def test_unauthenticated_publication_is_rejected(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.publish().status_code, 401)
        self.assertFalse(GlobalVariable.objects.exists())

    def test_published_asset_is_active_even_if_multipart_omits_or_disables_checkbox(self):
        response = self.publish(is_active='false')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(GlobalVariable.objects.get(pk=response.data['asset']['id']).is_active)
