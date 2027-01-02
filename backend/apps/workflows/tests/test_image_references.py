from types import SimpleNamespace
from urllib.parse import quote

from django.test import SimpleTestCase

from apps.workflows.node_schema_runtime import prepare_node_run_input_payload


def mention(node_id, name='人物'):
    return f'@[{quote(name, safe="")}](image:{node_id})'


def image(node_id, url, **config):
    return {
        'id': node_id, 'node_type': 'image_generation',
        'latest_output': {'image_url': url} if url else {}, 'config_data': config,
    }


class ImageReferenceTests(SimpleTestCase):
    def prepare(self, prompt, nodes, kind='image_generation', **inputs):
        return prepare_node_run_input_payload(SimpleNamespace(
            node_type=kind, node_id='target', canvas_id='canvas', workflow_run_id=None,
            execution_context={
                'schema_version': 1, 'upstream_nodes': nodes,
                'node_config': {}, 'batch_node_ids': [],
            },
            input_payload={'prompt': prompt, **inputs},
        ))

    def test_repeated_mentions_follow_actual_image_order(self):
        payload = self.prepare(
            f'{mention("a")}穿上{mention("b", "衣服")}，保留{mention("a")}的脸',
            [image('a', 'https://a'), image('b', 'https://b')],
            source_image_url='https://b',
        )
        self.assertTrue(payload['prompt'].startswith('参考图2穿上参考图1，保留参考图2的脸'))
        self.assertEqual(payload['source_images'], ['https://b', 'https://a'])

    def test_rename_and_duplicate_names_use_ids(self):
        payload = self.prepare(
            f'{mention("b", "同名")}在{mention("a", "同名")}旁边',
            [image('a', 'https://a', label='已改名'), image('b', 'https://b')],
        )
        self.assertTrue(payload['prompt'].startswith('参考图2在参考图1旁边'))
        self.assertNotIn('image:', payload['prompt'])

    def test_disconnected_or_other_canvas_id_is_rejected(self):
        for nodes in ([], [image('other', 'https://a')]):
            with self.subTest(nodes=nodes), self.assertRaisesRegex(ValueError, '未连接'):
                self.prepare(mention('foreign'), nodes, source_images=['https://a'])

    def test_connected_but_unavailable_image_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '没有可用图片'):
            self.prepare(mention('a'), [image('a', '')])

    def test_uploaded_reference_in_config(self):
        payload = self.prepare(mention('a'), [image('a', '', imageUrl='https://upload')])
        self.assertEqual(payload['source_images'], ['https://upload'])
        self.assertTrue(payload['prompt'].startswith('参考图1'))

    def test_original_and_local_urls_are_deduplicated(self):
        node = image('a', '/media/a.png')
        node['latest_output']['original_url'] = 'https://cdn/a.png'
        payload = self.prepare(mention('a'), [node], source_image_url='/media/a.png')
        self.assertEqual(payload['source_images'], ['https://cdn/a.png'])
        self.assertEqual(payload['source_image_url'], 'https://cdn/a.png')

    def test_video_preserves_first_last_frame_order_and_aliases(self):
        payload = self.prepare(
            f'从{mention("b")}过渡到{mention("a")}',
            [image('a', 'https://a'), image('b', 'https://b')],
            kind='video_generation', image_urls=['https://b', 'https://a'],
            images=['https://a'], image_url='https://b',
        )
        self.assertEqual(payload['image_urls'], ['https://b', 'https://a'])
        self.assertEqual(payload['source_images'], payload['image_urls'])
        self.assertEqual(payload['images'], payload['image_urls'])
        self.assertEqual(payload['image_url'], 'https://b')
        self.assertTrue(payload['prompt'].startswith('从参考图1过渡到参考图2'))

    def test_plain_prompts_are_unchanged(self):
        payload = self.prepare('普通提示词 @人物', [])
        self.assertEqual(payload['prompt'], '普通提示词 @人物')
        self.assertNotIn('source_images', payload)

    def test_same_image_referenced_by_two_nodes_gets_one_number(self):
        payload = self.prepare(
            f'{mention("a")}和{mention("b")}',
            [image('a', 'https://same'), image('b', 'https://same')],
        )
        self.assertEqual(payload['source_images'], ['https://same'])
        self.assertTrue(payload['prompt'].startswith('参考图1和参考图1'))

    def test_multiple_outputs_on_one_node_are_not_collapsed(self):
        node = image('a', 'https://first')
        node['latest_output']['data'] = [
            {'image_url': 'https://first'}, {'image_url': 'https://second'},
        ]
        payload = self.prepare(mention('a'), [node])
        self.assertEqual(payload['source_images'], ['https://first', 'https://second'])
        self.assertTrue(payload['prompt'].startswith('参考图1'))

    def test_task_uses_frozen_images_after_live_source_changes(self):
        from copy import deepcopy
        original = image('a', 'https://submitted')
        frozen = deepcopy(original)
        original['latest_output']['image_url'] = 'https://later'
        payload = self.prepare(mention('a'), [frozen])
        self.assertEqual(payload['source_images'], ['https://submitted'])
        self.assertNotIn('https://later', str(payload))
