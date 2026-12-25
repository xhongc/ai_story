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
            result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫'))
            self.assertFalse(result.success)
            self.assertEqual(result.metadata['task_id'], '123')
            self.assertEqual(bool(result.metadata.get('outcome_unknown')), not task)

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
        self.assertEqual(result.metadata, {'outcome_unknown': True, 'task_id': '123'})
        get.assert_not_called()

    @patch('core.ai_client.metaso_h3_client.requests.post')
    def test_happywan_references_and_h3_resolution(self, post):
        client = MetasoH3Client(api_url='https://metaso.cn/api/minimax/v2/video_generation', model='happywan')
        client.create_video_task('猫', image_uris=['mm_file://1', 'https://example.com/a.png'])
        self.assertEqual([item['role'] for item in post.call_args.kwargs['json']['content'][1:]],
                         ['reference_image', 'reference_image'])
        client.create_video_task('猫', model='MiniMax-H3', resolution='1080P', image_uri='mm_file://1')
        self.assertEqual(post.call_args.kwargs['json']['resolution'], '1080p')

    @patch('core.ai_client.metaso_h3_client.requests.post')
    def test_seedance_payload_and_limits(self, post):
        from core.ai_client.video_capabilities import video_capabilities

        executor = 'core.ai_client.metaso_h3_client.MetasoH3Client'
        for model, resolution, duration, maximum_images in (
            ('seedance-2.0-mini', '720p', 15, 9),
            ('seedance-2.0-fast', '480p', 15, 9),
            ('seedance-2.0', '4K', 15, 9),
            ('seedance-2.5', '1080p', 30, 30),
        ):
            with self.subTest(model=model):
                client = MetasoH3Client(api_url='https://metaso.cn/api/minimax/v2/video_generation', model=model)
                images = [f'mm_file://{index}' for index in range(maximum_images)]
                client.create_video_task('猫', resolution=resolution, duration_seconds=duration,
                                         image_uris=images, aspect_ratio='9:16')
                payload = post.call_args.kwargs['json']
                self.assertEqual(payload['model'], model)
                self.assertEqual(payload['resolution'], resolution.lower())
                self.assertEqual(payload['duration'], duration)
                self.assertEqual(payload['ratio'], '9:16')
                self.assertEqual(len(payload['content']), maximum_images + 1)
                self.assertTrue(all(item['role'] == 'reference_image' for item in payload['content'][1:]))
                self.assertNotIn('fast_mode', payload)
                self.assertNotIn('generate_audio', payload)
                self.assertEqual(video_capabilities(executor, model)['duration_max'], duration)
                post.reset_mock()
                for params in ({'resolution': '768P'}, {'duration_seconds': duration + 1},
                               {'duration_seconds': 3}, {'image_uris': images + ['mm_file://extra']}):
                    with self.assertRaises(ValueError):
                        client.create_video_task('猫', **({'image_uri': 'mm_file://0'} | params))
                post.assert_not_called()
                client.create_video_task('猫', image_uri='mm_file://1')
                self.assertEqual(post.call_args.kwargs['json']['resolution'], '720p')
                self.assertEqual(post.call_args.kwargs['json']['content'][1]['role'], 'first_frame')
                if model != 'seedance-2.0':
                    post.reset_mock()
                    with self.assertRaises(ValueError):
                        client.create_video_task('猫', resolution='4k', image_uri='mm_file://1')
                    post.assert_not_called()

    @patch('core.ai_client.metaso_image_client.localize_image_item', return_value={'url': '/saved.png'})
    @patch('core.ai_client.metaso_image_client.requests.get')
    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_uploaded_director_reference_reaches_metaso_as_png_data_uri(self, post, get, localize):
        import base64
        import tempfile
        from pathlib import Path
        from django.test import override_settings
        from apps.workflows.node_executors.execute_image_generation import _build_image_context

        content = b'\x89PNG\r\n\x1a\ndirector'
        with tempfile.TemporaryDirectory() as root, override_settings(STORAGE_ROOT=Path(root), STORAGE_URL='storage/'):
            path = Path(root) / 'image' / 'director.png'
            path.parent.mkdir()
            path.write_bytes(content)
            context = _build_image_context({'prompt': '用参考图构图', 'source_image_url': 'http://127.0.0.1:8010/storage/image/director.png'})
            post.return_value.json.return_value = {'task_id': 'reference-1'}
            get.return_value.json.return_value = {'task': {'status': 'succeeded', 'content': {'url': 'https://example.com/output.png'}}}
            result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt=context['prompt'], reference_images=context['reference_images']))
        self.assertTrue(result.success)
        self.assertEqual(post.call_args.kwargs['json']['images'], [
            {'image_url': 'data:image/png;base64,' + base64.b64encode(content).decode()},
        ])

    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_http_error_keeps_provider_diagnosis_and_request_id_without_credentials(self, post):
        import json
        import requests

        response = requests.Response()
        response.status_code = 400
        response.url = self.client.api_url
        response._content = json.dumps({'error': {'code': 'invalid_image_url',
            'message': '参考图不可访问 test-key https://localhost/a.png?token=private data:image/png;base64,c2VjcmV0'},
            'request_id': 'request-123'}).encode()
        post.return_value = response
        result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫'))
        self.assertFalse(result.success)
        self.assertIn('HTTP 400', result.error)
        self.assertIn('invalid_image_url', result.error)
        self.assertIn('参考图不可访问', result.error)
        for secret in ('test-key', 'token=private', 'c2VjcmV0'):
            self.assertNotIn(secret, result.error)
        self.assertEqual(result.metadata['request_id'], 'request-123')

    @patch('core.ai_client.metaso_image_client.requests.post')
    def test_non_json_http_failure_stays_a_failed_response(self, post):
        import requests

        response = requests.Response()
        response.status_code = 502
        response.url = self.client.api_url
        response._content = b'<html>proxy failure</html>'
        post.return_value = response
        result = self.client.generate_from_text2image_request(Text2ImageRequest(prompt='猫'))
        self.assertFalse(result.success)
        self.assertIn('HTTP 502', result.error)
