from django.test import TestCase

from apps.models.models import ModelProvider
from apps.models.serializers import (
    ModelProviderCreateSerializer,
    ModelProviderUpdateSerializer,
    VendorModelBatchCreateSerializer,
)
from apps.models.services import ModelProviderService


class ModelProviderDefaultsTests(TestCase):
    def setUp(self):
        self.payload = {
            'name': 'Default parameters',
            'provider_type': 'llm',
            'model_name': 'test-model',
            'api_url': 'https://example.com/v1/chat/completions',
            'api_key': 'test-key',
        }

    def test_manual_creation_uses_defaults_when_parameters_omitted(self):
        serializer = ModelProviderCreateSerializer(data=self.payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        provider = serializer.save()
        provider.refresh_from_db()
        self.assertEqual(provider.max_tokens, 128000)
        self.assertEqual(provider.timeout, 180)

    def test_explicit_settings_and_partial_update_are_preserved(self):
        serializer = ModelProviderCreateSerializer(data={
            **self.payload, 'max_tokens': 256000, 'timeout': 300,
            'temperature': 0, 'top_p': 0,
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        provider = serializer.save()
        update = ModelProviderUpdateSerializer(
            provider, data={'name': 'Renamed'}, partial=True,
        )
        self.assertTrue(update.is_valid(), update.errors)
        update.save()
        provider.refresh_from_db()
        self.assertEqual(provider.max_tokens, 256000)
        self.assertEqual(provider.timeout, 300)
        self.assertEqual(provider.temperature, 0)
        self.assertEqual(provider.top_p, 0)

    def test_batch_api_and_service_use_same_defaults(self):
        payload = {
            'vendor': 'openai', 'capability': 'llm',
            'api_key': 'test-key', 'model_names': ['test-model'],
        }
        serializer = VendorModelBatchCreateSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['max_tokens'], 128000)
        self.assertEqual(serializer.validated_data['timeout'], 180)
        provider = ModelProviderService.batch_create_vendor_models(payload)['created'][0]
        self.assertEqual(provider.max_tokens, 128000)
        self.assertEqual(provider.timeout, 180)

    def test_model_creation_defaults_match_api(self):
        provider = ModelProvider.objects.create(**self.payload)
        self.assertEqual(provider.max_tokens, 128000)
        self.assertEqual(provider.timeout, 180)
