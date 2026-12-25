from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.models.capabilities import CAPABILITIES, effective_capabilities, infer_capabilities, supports
from apps.models.models import ModelProvider
from apps.models.serializers import ModelProviderListSerializer, ModelProviderUpdateSerializer


class ModelCapabilityTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='capabilities')
        self.client.force_authenticate(self.user)
        self.provider = ModelProvider.objects.create(name='视觉模型', model_name='gpt-4o-2024-08-06',
            provider_type='llm', api_url='https://example.invalid/v1/chat/completions', api_key='secret')

    def test_conservative_inference_and_fixed_vocabulary(self):
        cases = [
            ('gpt-4o', 'llm', {'text_generation', 'image_understanding', 'multi_image_understanding'}),
            ('qwen2.5-vl-72b-instruct', 'llm', {'image_understanding', 'multi_image_understanding', 'video_understanding'}),
            ('gemini-2.5-pro', 'llm', {'image_understanding', 'video_understanding'}),
            ('claude-sonnet-4-5', 'llm', {'image_understanding'}),
            ('gpt-image-1', 'text2image', {'image_generation', 'reference_image_generation', 'image_editing'}),
            ('seedream-4-0', 'text2image', {'reference_image_generation'}),
            ('unknown-ep-123', 'llm', {'text_generation'}),
        ]
        for name, provider_type, expected in cases:
            tags = set(infer_capabilities(name, provider_type))
            self.assertTrue(expected.issubset(tags), (name, tags))
            self.assertTrue(tags.issubset(CAPABILITIES))
        self.assertNotIn('image_understanding', infer_capabilities('deepseek-chat', 'llm'))
        self.assertNotIn('reference_image_generation', infer_capabilities('unknown', 'text2image'))
        self.assertNotIn('video_understanding', infer_capabilities('veo-3', 'image2video'))
        self.assertNotIn('image_understanding', infer_capabilities('gpt-image-1', 'text2image'))
        self.assertNotIn('image_understanding', infer_capabilities('gpt-4o-mini-tts', 'llm'))
        self.assertNotIn('image_understanding', infer_capabilities('gemini-2.5-flash-image', 'text2image'))
        self.assertIn('reference_image_generation', infer_capabilities('gemini-2.5-flash-image', 'text2image'))

    def test_automatic_serialization_returns_effective_tags_with_source(self):
        data = ModelProviderListSerializer(self.provider).data
        self.assertEqual(data['capabilities_source'], 'auto')
        self.assertIn('multi_image_understanding', data['capabilities'])
        self.assertNotIn('api_key', data)

    def test_manual_override_survives_renaming_and_empty_disables_all(self):
        self.provider.capabilities = ['text_generation']
        self.provider.model_name = 'qwen3-vl-8b'
        self.provider.extra_config = {'supports_vision': True}
        self.provider.save()
        self.assertFalse(supports(self.provider, 'image_understanding'))
        self.provider.capabilities = []
        self.assertEqual(effective_capabilities(self.provider), [])
        self.provider.capabilities = None
        self.assertTrue(supports(self.provider, 'multi_image_understanding'))

    def test_legacy_flags_are_compatible_until_manual_override(self):
        self.provider.model_name = 'opaque-endpoint'
        self.provider.extra_config = {'supports_vision': True}
        self.assertTrue(supports(self.provider, 'image_understanding', 'multi_image_understanding'))
        self.provider.extra_config['supports_vision'] = False
        self.assertFalse(supports(self.provider, 'image_understanding'))
        self.provider.capabilities = ['image_understanding', 'multi_image_understanding']
        self.assertTrue(supports(self.provider, 'multi_image_understanding'))

    def test_invalid_tags_duplicates_and_wrong_types_rejected(self):
        for value in (['unknown'], ['text_generation', 'text_generation'], 'vision', [1], [True], {}):
            serializer = ModelProviderUpdateSerializer(self.provider, data={'capabilities': value}, partial=True)
            self.assertFalse(serializer.is_valid(), value)
        for value in ([], None, ['multi_image_understanding']):
            serializer = ModelProviderUpdateSerializer(self.provider, data={'capabilities': value}, partial=True)
            self.assertTrue(serializer.is_valid(), serializer.errors)

    @patch('apps.models.services.OpencodeConfigSyncService.sync')
    def test_patch_and_reset_automatic_through_existing_api(self, _sync):
        url = reverse('model-provider-detail', args=[self.provider.pk])
        response = self.client.patch(url, {'capabilities': []}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['capabilities'], [])
        self.assertEqual(response.data['capabilities_source'], 'manual')
        response = self.client.patch(url, {'capabilities': None}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIn('image_understanding', response.data['capabilities'])
        self.assertEqual(response.data['capabilities_source'], 'auto')

    @patch('apps.models.services.OpencodeConfigSyncService.sync')
    def test_create_provider_auto_and_manual(self, _sync):
        payload = {'name': '新模型', 'model_name': 'gpt-4o', 'provider_type': 'llm', 'max_tokens': 2000,
                   'api_url': 'https://example.invalid/v1/chat/completions', 'api_key': 'secret'}
        response = self.client.post(reverse('model-provider-list'), payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIn('multi_image_understanding', response.data['capabilities'])
        payload['capabilities'] = ['text_generation']
        response = self.client.post(reverse('model-provider-list'), payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['capabilities'], ['text_generation'])

    def test_all_inventory_endpoints_filter_with_and_semantics(self):
        self.provider.capabilities = ['image_understanding']
        self.provider.save()
        full = ModelProvider.objects.create(name='多图视觉', model_name='qwen3-vl', provider_type='llm',
            api_url='https://example.invalid', api_key='secret')
        for route in ('list', 'active-providers', 'simple-list'):
            response = self.client.get(reverse('model-provider-' + route),
                {'capabilities': 'image_understanding,multi_image_understanding', 'provider_type': 'llm'})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual([p['id'] for p in response.data['results']], [str(full.pk)])
        response = self.client.get(reverse('model-provider-by-type'), {'node_type': 'video_analysis'})
        self.assertEqual([p['id'] for p in response.data['llm']], [str(full.pk)])
        self.assertIn('multi_image_understanding', response.data['llm'][0]['capabilities'])

    def test_unknown_filters_rejected_options_are_fixed_and_require_authentication(self):
        for params in ({'capabilities': 'made_up'}, {'node_type': 'made_up'}):
            response = self.client.get(reverse('model-provider-simple-list'), params)
            self.assertEqual(response.status_code, 400)
        url = reverse('model-provider-capability-options')
        response = self.client.get(url, {'model_name': 'gpt-4o', 'provider_type': 'llm'})
        self.assertEqual({x['value'] for x in response.data['options']}, set(CAPABILITIES))
        self.assertIn('image_understanding', response.data['inferred'])
        response = self.client.get(url, {'model_name': 'opaque', 'provider_type': 'llm', 'supports_vision': 'true'})
        self.assertIn('multi_image_understanding', response.data['inferred'])
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_video_selection_uses_tags_manual_denial_beats_old_flag(self):
        from apps.projects.models import Project
        project = Project.objects.create(name='标签测试', user=self.user)
        url = reverse('video-analysis-providers', kwargs={'project_id': project.pk})
        self.provider.capabilities = ['text_generation']
        self.provider.extra_config = {'supports_vision': True}
        self.provider.save()
        response = self.client.get(url)
        self.assertNotIn(str(self.provider.pk), [p['id'] for p in response.data])
        self.provider.capabilities = ['image_understanding', 'multi_image_understanding']
        self.provider.save()
        response = self.client.get(url)
        self.assertIn(str(self.provider.pk), [p['id'] for p in response.data])

    def test_node_execution_rejects_explicit_model_without_required_base_capability(self):
        from apps.workflows.execution_service import _provider_snapshot
        from rest_framework.exceptions import ValidationError
        self.provider.capabilities = ['speech_recognition']
        self.provider.save()
        with self.assertRaises(ValidationError):
            _provider_snapshot('rewrite', {'model': str(self.provider.pk)}, {'upstream_nodes': []})
        self.provider.capabilities = ['text_generation']
        self.provider.save()
        result = _provider_snapshot('rewrite', {'model': str(self.provider.pk)}, {'upstream_nodes': []})
        self.assertIsNotNone(result)
