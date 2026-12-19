from django.core.exceptions import ValidationError
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Advertisement


class AdvertisementTests(TestCase):
    def test_public_api_only_returns_latest_enabled_advertisement(self):
        client = APIClient()
        url = '/api/v1/content/advertisement/'
        self.assertEqual(client.get(url).status_code, 204)
        Advertisement.objects.create(content='旧广告', is_active=True)
        current = Advertisement.objects.create(
            content='新广告', is_active=True, show_after_close=True,
            button_text='查看', target_url='https://example.com/',
        )
        Advertisement.objects.create(content='未发布')
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {
            'id': current.id, 'content': '新广告', 'show_after_close': True,
            'button_text': '查看', 'target_url': 'https://example.com/',
        })
        current.is_active = False
        current.save()
        self.assertEqual(client.get(url).data['content'], '旧广告')

    def test_unsafe_target_url_is_rejected(self):
        with self.assertRaises(ValidationError):
            Advertisement(content='广告', target_url='javascript:alert(1)').full_clean()
