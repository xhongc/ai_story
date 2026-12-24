from unittest.mock import AsyncMock, patch

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase


class MockAPITestCase(APITestCase):
    """Integration-style tests for the mock API HTTP endpoints."""

    def setUp(self):
        super().setUp()
        # Simulated network latency is not part of these HTTP behavior assertions.
        for target, replacement in [
            ('core.ai_client.mock_llm_client.time.sleep', None),
            ('core.ai_client.mock_text2image_client.time.sleep', None),
            ('core.ai_client.mock_image2video_client.asyncio.sleep', AsyncMock()),
        ]:
            mock = patch(target, new=replacement) if replacement is not None else patch(target)
            mock.start()
            self.addCleanup(mock.stop)

    def test_root_endpoint_lists_available_services(self):
        response = self.client.get(reverse('mock_api:root'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('endpoints', response.data)
        self.assertIn('llm', response.data['endpoints'])

    def test_root_endpoint_allows_post(self):
        response = self.client.post(reverse('mock_api:root'), {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('service', response.data)

    def test_llm_endpoint_returns_mock_text(self):
        response = self.client.post(
            reverse('mock_api:llm_generate'),
            {'prompt': '请改写这个故事'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['success'])
        self.assertGreater(len(response.data['text']), 0)
        self.assertTrue(response.data['metadata'].get('is_mock'))

    def test_llm_endpoint_streaming_mode(self):
        response = self.client.post(
            reverse('mock_api:llm_generate'),
            {'prompt': '请改写这个故事', 'stream': True},
            format='json',
            HTTP_ACCEPT='text/event-stream',
            stream=True,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        content = b''.join(response.streaming_content)
        response.close()
        self.assertIn(b'data: {', content)
        self.assertIn(b'[DONE]', content)

    def test_text2image_endpoint_returns_urls(self):
        response = self.client.post(
            reverse('mock_api:text2image_generate'),
            {'prompt': 'A cute cat', 'sample_count': 2},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['data']), 2)
        self.assertTrue(all(item['url'] for item in response.data['data']))
        self.assertTrue(response.data['metadata'].get('is_mock'))

    def test_image2video_endpoint_returns_video_payload(self):
        response = self.client.post(
            reverse('mock_api:image2video_generate'),
            {'image_url': 'https://example.com/sample.png'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['data']), 1)
        self.assertIn('url', response.data['data'][0])
        self.assertTrue(response.data['metadata'].get('is_mock'))

    def test_missing_prompt_returns_validation_error(self):
        response = self.client.post(
            reverse('mock_api:llm_generate'),
            {},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data['success'])
        self.assertIn('error', response.data)

    def test_whitespace_prompt_is_rejected(self):
        response = self.client.post(reverse('mock_api:llm_generate'), {'prompt': '   '}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_video_parameters_survive_the_http_and_client_adapters(self):
        movement = {'movement_type': 'pan', 'description': 'test'}
        response = self.client.post(reverse('mock_api:image2video_generate'), {
            'image_url': 'https://example.com/sample.png', 'camera_movement': movement,
            'duration': 4, 'fps': 30, 'width': 640, 'height': 360,
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data'][0]['camera_movement'], movement)
        self.assertEqual(response.data['data'][0]['duration'], 4)
        self.assertEqual(response.data['data'][0]['fps'], 30)
        self.assertEqual(response.data['data'][0]['width'], 640)
        self.assertEqual(response.data['data'][0]['height'], 360)
