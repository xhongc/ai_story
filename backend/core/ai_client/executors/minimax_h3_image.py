"""Synchronous generation with the MiniMax H3 Images API."""

from urllib.parse import urlparse

import requests

from core.ai_client.base import AIResponse
from core.ai_client.executors.openai_images_generation_executor import (
    OpenAIImagesGenerationExecutor,
)
from core.ai_client.image_result_utils import localize_image_item, normalize_result_data


class MiniMaxH3ImageExecutor(OpenAIImagesGenerationExecutor):
    def _run_request(self, request, api_url=None, api_key=None, model_name=None):
        url = api_url or self.api_url
        if request.reference_images:
            return AIResponse(
                success=False, error="H3 text-to-image accepts text prompts only."
            )
        if request.extra.get("stream"):
            return AIResponse(
                success=False,
                error="This image generation endpoint returns a single JSON response.",
            )
        if not 1 <= request.sample_count <= 10:
            return AIResponse(
                success=False, error="H3 accepts between 1 and 10 images."
            )
        model = model_name or self.model_name
        payload = {
            "model": model,
            "prompt": request.prompt.strip(),
            "n": request.sample_count,
        }
        # The storyboard supplies both a ratio and fallback dimensions. H3 accepts only one.
        if request.aspect_ratio:
            payload["aspect_ratio"] = request.aspect_ratio
        elif request.width and request.height:
            payload["size"] = f"{request.width}x{request.height}"
        if "size" not in payload:
            area = request.extra.get("area") or request.extra.get("resolution")
            if area:
                payload["area"] = str(area).upper()
        for key in (
            "output_format",
            "response_format",
            "output_compression",
            "disable_prompt_enhanced",
        ):
            if request.extra.get(key) is not None:
                payload[key] = request.extra[key]
        if (
            urlparse(url).hostname == "api.minimax.cn"
            and "aigc_watermark" in request.extra
        ):
            payload["aigc_watermark"] = request.extra["aigc_watermark"]

        timeout = max(
            600, int(request.extra.get("timeout") or self.config.get("timeout") or 600)
        )
        try:
            # Generation is billable. A 307 or 308 redirect could replay the POST.
            response = requests.post(
                url,
                headers={"Authorization": f"Bearer {api_key or self.api_key}"},
                json=payload,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            return AIResponse(success=False, error=str(exc))
        try:
            result = response.json()
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}

        metadata = {
            key: result[key]
            for key in ("created", "request_id", "usage", "output_format")
            if key in result
        }
        metadata["model"] = model
        items = normalize_result_data(result.get("data"))
        errors = [
            {"index": index, **item["error"]}
            for index, item in enumerate(items)
            if isinstance(item.get("error"), dict)
        ]
        if errors:
            metadata["image_errors"] = errors
        if response.status_code != 200 or result.get("error"):
            error = result.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else str(error)
            return AIResponse(
                success=False,
                error=message or f"H3 returned HTTP {response.status_code}",
                metadata=metadata,
            )

        images = []
        for item in items:
            if item.get("error") or not (item.get("url") or item.get("b64_json")):
                continue
            try:
                width, height = map(int, item["size"].split("x"))
            except (KeyError, AttributeError, ValueError):
                width, height = request.width, request.height
            image = localize_image_item(item, width, height, timeout)
            if image.get("url"):
                if item.get("revised_prompt"):
                    image["revised_prompt"] = item["revised_prompt"]
                images.append(image)
        if not images:
            message = errors[0].get("message") if errors else None
            return AIResponse(
                success=False,
                error=message or "H3 returned no usable images.",
                metadata=metadata,
            )
        return AIResponse(
            success=True,
            text="\n".join(image["url"] for image in images),
            data=images,
            metadata=metadata,
        )
