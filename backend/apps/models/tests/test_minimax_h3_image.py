from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.models.services import ModelProviderService


class MiniMaxH3ImageTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(
            get_user_model().objects.create_user(username="artist")
        )
        self.model = "MiniMax-H3-Image"
        self.global_url = "https://api.minimax.io/v1/images/generations"
        self.cn_url = "https://api.minimax.cn/v1/images/generations"

    def import_model(self, url, model):
        result = ModelProviderService.batch_create_vendor_models(
            {
                "vendor": "minimax",
                "capability": "text2image",
                "api_key": "example",
                "api_url": url,
                "model_names": [model],
            }
        )
        self.assertTrue(result["created"][0].validate_executor_class())

    def generate(self, **fields):
        return self.client.post(
            reverse("ai-images-generations"),
            {
                "prompt": "A garden at dawn",
                "model": self.model,
                **fields,
            },
            format="json",
        )

    @patch("core.ai_client.image_result_utils.image_storage.save_file")
    @patch("requests.get")
    @patch("requests.post")
    def test_global_generation_preserves_partial_failures(self, post, get, save):
        discovery = ModelProviderService.discover_vendor_models(
            "minimax", "text2image", "example"
        )
        self.assertEqual(discovery["api_url"], self.global_url)
        self.assertEqual(
            [model["id"] for model in discovery["models"]],
            [self.model, "MiniMax-H3-Image-Highspeed"],
        )
        get.assert_not_called()
        self.import_model(self.global_url, self.model)
        error = {"code": "1027", "message": "Output withheld"}
        post.return_value.status_code = 200
        post.return_value.json.return_value = {
            "request_id": "request-1",
            "usage": {"generated_images": 1},
            "output_format": "jpeg",
            "data": [
                {
                    "url": "https://example.org/one.jpg",
                    "size": "2720x1536",
                    "revised_prompt": "Dawn",
                },
                {"error": error},
            ],
        }
        get.return_value.content = b"image"
        get.return_value.headers = {"Content-Type": "image/jpeg"}
        save.return_value = (None, "one.jpg")

        response = self.generate(
            aspect_ratio="16:9",
            resolution="2k",
            width=1024,
            height=1024,
            n=2,
            steps=20,
            aigc_watermark=True,
        )
        self.assertEqual(response.status_code, 200)
        post.assert_called_once_with(
            self.global_url,
            headers={"Authorization": "Bearer example"},
            json={
                "model": self.model,
                "prompt": "A garden at dawn",
                "n": 2,
                "aspect_ratio": "16:9",
                "area": "2K",
            },
            timeout=600,
            allow_redirects=False,
        )
        (image,) = response.data["data"]
        self.assertEqual((image["width"], image["height"]), (2720, 1536))
        self.assertEqual(image["storage_path"], "one.jpg")
        self.assertEqual(image["revised_prompt"], "Dawn")
        self.assertEqual(response.data["metadata"]["request_id"], "request-1")
        self.assertEqual(
            response.data["metadata"]["image_errors"], [{"index": 1, **error}]
        )

    @patch("core.ai_client.image_result_utils.image_storage.save_file")
    @patch("requests.post")
    def test_cn_highspeed_generation_accepts_base64(self, post, save):
        self.model += "-Highspeed"
        self.import_model(self.cn_url, self.model)
        post.return_value.status_code = 200
        post.return_value.json.return_value = {
            "data": [{"b64_json": "YWJj", "size": "1024x1024"}]
        }
        save.return_value = (None, "two.png")
        response = self.generate(
            size="1024x1024", response_format="b64_json", aigc_watermark=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"][0]["storage_path"], "two.png")
        self.assertEqual(save.call_args.kwargs["content"], b"abc")
        self.assertEqual(post.call_args.args, (self.cn_url,))
        self.assertEqual(
            post.call_args.kwargs["json"],
            {
                "model": self.model,
                "prompt": "A garden at dawn",
                "n": 1,
                "size": "1024x1024",
                "aigc_watermark": True,
                "response_format": "b64_json",
            },
        )

    @patch("requests.post")
    def test_generation_errors_do_not_replay_the_request(self, post):
        self.import_model(self.global_url, self.model)
        post.return_value.status_code = 422
        post.return_value.json.return_value = {
            "type": "error",
            "error": {"type": "unprocessable_entity_error", "message": "No images"},
            "data": [{"error": {"code": "1027", "message": "Output withheld"}}],
        }
        response = self.generate()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["error"], "No images")
        post.assert_called_once()

        post.reset_mock()
        post.side_effect = requests.Timeout("Timed out")
        response = self.generate()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["error"], "Timed out")
        post.assert_called_once()
