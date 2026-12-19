import base64
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, override_settings

from apps.workflows.node_executors.image_input_helpers import prepare_image_inputs_for_api


class ImageInputHelpersTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.image = b'\x89PNG\r\n\x1a\nreference'
        path = self.root / 'image' / '2026-12-19' / 'director test.png'
        path.parent.mkdir(parents=True)
        path.write_bytes(self.image)
        settings = override_settings(STORAGE_ROOT=self.root, STORAGE_URL='storage/')
        settings.enable()
        self.addCleanup(settings.disable)

    def test_uploaded_and_api_storage_urls_become_data_urls(self):
        for prefix in ('/storage/image/', 'http://127.0.0.1:8010/storage/image/',
                       'http://localhost:8010/storage/image/', '/api/v1/content/storage/image/',
                       'http://127.0.0.1:8010/api/v1/content/storage/image/'):
            url = prefix + '2026-12-19/director%20test.png?download=1'
            with self.subTest(prefix=prefix):
                prepared = prepare_image_inputs_for_api([url], prefer_online_url=True)
                self.assertEqual(prepared['original_urls'], [url])
                self.assertEqual(prepared['image_mime_type'], 'image/png')
                encoded = base64.b64encode(self.image).decode()
                self.assertEqual(prepared['api_image_inputs'], [f'data:image/png;base64,{encoded}'])
                self.assertEqual(prepared['image_base64s'], [encoded])

    @override_settings(STORAGE_URL='/media/files/')
    def test_configured_storage_prefix_is_supported(self):
        prepared = prepare_image_inputs_for_api(['http://localhost:8010/media/files/image/2026-12-19/director%20test.png'])
        self.assertTrue(prepared['api_image_inputs'][0].startswith('data:image/png;base64,'))

    def test_public_urls_data_uris_and_file_ids_keep_their_protocol(self):
        sources = ['https://cdn.example.com/reference.png', 'data:image/png;base64,aW1hZ2U=', 'mm_file://123']
        self.assertEqual(prepare_image_inputs_for_api(sources)['api_image_inputs'], sources)

    def test_missing_local_image_fails_before_submitting_private_url(self):
        with self.assertRaisesRegex(RuntimeError, '本地图片不存在'):
            prepare_image_inputs_for_api(['http://127.0.0.1:8010/storage/image/missing.png'])

    def test_encoded_traversal_cannot_read_outside_image_storage(self):
        for prefix in ('/storage/image/', '/api/v1/content/storage/image/'):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(RuntimeError, '路径不合法'):
                prepare_image_inputs_for_api([prefix + '%2e%2e/private.png'])
