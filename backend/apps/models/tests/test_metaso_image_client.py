from unittest.mock import patch

from django.test import SimpleTestCase

from core.ai_client.metaso_image_client import MetasoImageClient
from core.ai_client.metaso_h3_client import MetasoH3Client
from core.ai_client.schemas import Text2ImageRequest


class MetasoClientTests(SimpleTestCase):
    def setUp(self):
        self.client = MetasoImageClient(
            api_url='https://metaso.cn/api/minimax/v2/image_generation',
            api_key='test-key', model_name='MiniMax-H3-Image', poll_interval=0,
        )

    @patch('core.ai_client.metaso_image_client.localize_image_item', return_value={'url': '/saved.png'})
    @patch('core.ai_client.metaso_image_client.requests.get')
    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_image_lifecycle(self, post, get, localize):
        post.return_value.json.return_value = {'task_id': '123'}
        get.return_value.json.side_effect = [
            {'task': {'status': 'running'}},
            {'task': {'status': 'succeeded', 'content': {'url': 'https://example.com/a.png', 'file_id': '456'}}},
        ]
        result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫'))
        self.assertTrue(result.success)
        self.assertEqual(result.data, [{'url': '/saved.png'}])
        self.assertEqual(result.metadata['file_id'], '456')
        self.assertEqual(post.call_args.kwargs['json'], {
            'model': 'MiniMax-H3-Image', 'prompt': '猫', 'size': '2560x1440',
        })
        self.assertTrue(post.call_args.kwargs['headers']['Idempotency-Key'])
        self.assertEqual(get.call_args.args[0], 'https://metaso.cn/api/minimax/v2/query/image_generation/123')

    @patch('core.ai_client.metaso_image_client.requests.get')
    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_image_failure_and_missing_status(self, post, get):
        post.return_value.json.return_value = {'task_id': '123'}
        for task in ({'status': 'failed', 'error_message': '余额不足'}, {}):
            get.return_value.json.return_value = {'task': task}
            self.assertFalse(self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫')).success)

    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_invalid_image_request_does_not_submit(self, post):
        for request in (Text2ImageRequest(prompt=''), Text2ImageRequest(prompt='猫', sample_count=2),
                        Text2ImageRequest(prompt='猫', width=10, height=10)):
            self.assertFalse(self.client.generate_from_text2image_request(request).success)
        post.assert_not_called()

    @patch('core.ai_client.metaso_h3_client.requests.post')
    def test_happywan_payload(self, post):
        client = MetasoH3Client(api_url='https://metaso.cn/api/minimax/v2/video_generation')
        client.create_video_task('猫', model='happywan', duration_seconds=45,
                                 image_uri='mm_file://123', generate_audio=False, seed=42)
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['resolution'], '720p')
        self.assertEqual(payload['duration'], 45)
        self.assertEqual(payload['model_parameters'], {'generate_audio': False, 'seed': 42})
        self.assertNotIn('fast_mode', payload)
        self.assertNotIn('generate_audio', payload)
        with self.assertRaises(ValueError):
            client.create_video_task('猫', model='happywan', duration_seconds=46)

    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_missing_task_id(self, post):
        post.return_value.json.return_value = {}
        result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫'))
        self.assertFalse(result.success)
        self.assertIn('task_id', result.error)

    @patch('core.ai_client.metaso_image_client.requests.get')
    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_timeout(self, post, get):
        post.return_value.json.return_value = {'task_id': '123'}
        self.client.config['max_wait_time'] = 0
        result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫'))
        self.assertFalse(result.success)
        self.assertIn('超时', result.error)
        get.assert_not_called()

    @patch('core.ai_client.metaso_h3_client.requests.post')
    def test_happywan_references_and_h3_resolution(self, post):
        client = MetasoH3Client(api_url='https://metaso.cn/api/minimax/v2/video_generation', model='happywan')
        client.create_video_task('猫', image_uris=['mm_file://1', 'https://example.com/a.png'])
        self.assertEqual([item['role'] for item in post.call_args.kwargs['json']['content'][1:]],
                         ['reference_image', 'reference_image'])
        client.create_video_task('猫', model='MiniMax-H3', resolution='1080P', image_uri='mm_file://1')
        self.assertEqual(post.call_args.kwargs['json']['resolution'], '1080p')
