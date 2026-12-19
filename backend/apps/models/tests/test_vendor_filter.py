from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.pagination import PageNumberPagination
from rest_framework.test import APITestCase

from apps.models.models import ModelProvider
from apps.models.views import ModelProviderViewSet


class OneModelPerPage(PageNumberPagination):
    page_size = 1


class ModelVendorFilterTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(get_user_model().objects.create_user('vendor-filter-user'))
        for name, config, provider_type, active in [
            ('meta-image', {'vendor': 'metaso'}, 'text2image', True),
            ('meta-video', {'vendor': 'metaso'}, 'image2video', False),
            ('ucloud', {'vendor': 'ucloud'}, 'image2video', True),
            ('custom', {}, 'llm', True),
            ('custom-null', {'vendor': None}, 'llm', True),
            ('custom-empty', {'vendor': ''}, 'llm', True),
            ('retired', {'vendor': '302ai', 'vendor_label': '302.AI'}, 'llm', True),
            ('legacy', {'vendor': 'legacy', 'vendor_label': '历史供应商'}, 'llm', True),
        ]:
            ModelProvider.objects.create(
                name=f'vendor-test-{name}', model_name=name, provider_type=provider_type,
                api_url='https://example.com/api', api_key='private-key',
                extra_config=config, is_active=active,
            )

    def test_vendor_filter_runs_before_pagination(self):
        with patch.object(ModelProviderViewSet, 'pagination_class', OneModelPerPage):
            response = self.client.get('/api/v1/models/providers/', {
                'vendor': 'metaso', 'search': 'vendor-test', 'page': 2,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 2)
        self.assertEqual(len(response.data['results']), 1)
        self.assertEqual(response.data['results'][0]['vendor'], 'metaso')
        self.assertEqual(response.data['results'][0]['vendor_label'], '秘塔 AI')
        self.assertNotIn('extra_config', response.data['results'][0])
        self.assertNotIn('api_key', response.data['results'][0])

    def test_vendor_filter_combines_with_type_and_status(self):
        response = self.client.get('/api/v1/models/providers/', {
            'vendor': 'metaso', 'provider_type': 'image2video', 'is_active': 'false',
        })
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['model_name'], 'meta-video')

    def test_custom_includes_missing_empty_and_null_vendor(self):
        response = self.client.get('/api/v1/models/providers/', {
            'vendor': 'custom', 'search': 'vendor-test',
        })
        self.assertEqual(response.data['count'], 4)
        self.assertTrue(all(row['vendor_label'] == '自定义供应商' for row in response.data['results']))

    def test_vendor_choices_include_all_pages_and_legacy_providers(self):
        with patch.object(ModelProviderViewSet, 'pagination_class', OneModelPerPage):
            response = self.client.get('/api/v1/models/providers/vendor_choices/', {'page': 2})
        self.assertEqual(response.status_code, 200)
        choices = response.data['results']
        self.assertEqual([row['key'] for row in choices[:2]], ['metaso', 'ucloud'])
        self.assertIn({'key': 'legacy', 'label': '历史供应商'}, choices)
        self.assertEqual(choices[-1], {'key': 'custom', 'label': '自定义供应商'})
        self.assertEqual(len({row['key'] for row in choices}), len(choices))
        self.assertNotIn('302ai', [row['key'] for row in choices])
        self.assertTrue(ModelProvider.objects.filter(model_name='retired').exists())
