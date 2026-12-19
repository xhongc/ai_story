from django.test import SimpleTestCase

from apps.workflows.node_executors.execute_video_generation import _resolve_video_prompt


class VideoPromptTests(SimpleTestCase):
    def test_prompt_resolution_keeps_real_instructions_without_placeholders(self):
        cases = [
            ({'text': '角色转身', 'prompt': '生成视频'}, '角色转身'),
            ({'text': '角色转身', 'prompt': '图生视频'}, '角色转身'),
            ({'text': '角色转身', 'prompt': '角色转身'}, '角色转身'),
            ({'text': '角色转身', 'prompt': ' 镜头前推 '}, '角色转身\n镜头前推'),
            ({'prompt': '镜头前推'}, '镜头前推'),
            ({'text': '角色转身'}, '角色转身'),
            ({'prompt': '生成视频'}, '生成视频'),
            ({}, ''),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(_resolve_video_prompt(payload), expected)
