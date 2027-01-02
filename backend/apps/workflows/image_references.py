"""Compile v1 inline image mentions to the existing ordered model image inputs.

Storage format: @[URI-encoded display name](image:URI-encoded canvas node ID).
Only the connected nodes supplied by the authorized execution snapshot may resolve
an ID. Display names are snapshots, never resource identifiers or URLs.
"""

import re
from urllib.parse import unquote

IMAGE_MENTION = re.compile(r"@\[([^\]\n]*)\]\(image:([^\s)]+)\)")


def compile_image_references(input_payload, upstream_nodes, resolve_payload, extract_urls):
    """Mutate an effective execution payload; leave legacy prompts untouched."""
    fields = [key for key in ('prompt', 'text') if isinstance(input_payload.get(key), str)]
    if not any(IMAGE_MENTION.search(input_payload[key]) for key in fields):
        return

    sources = {}
    aliases = {}
    for node in upstream_nodes:
        output = resolve_payload(node) or node.latest_output or {}
        urls = extract_urls(output, prefer_online_url=True)
        if not urls:
            urls = extract_urls(node.config_data, prefer_online_url=True)
        if not urls:
            continue
        canonical = urls[0]
        sources[str(node.id)] = canonical
        for payload in (output, node.latest_output, node.config_data):
            for prefer_online in (False, True):
                for url in extract_urls(payload, prefer_online_url=prefer_online):
                    aliases[url] = canonical if len(urls) == 1 else url

    # Preserve caller image order (notably video first/last frames). Normalize
    # local/original URL aliases before numbering, so one image has one number.
    images = []
    for key in ('image_urls', 'image', 'images', 'source_images', 'source_image_url', 'image_url'):
        values = input_payload.get(key) or []
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, str) and value:
                canonical = aliases.get(value, value)
                if canonical not in images:
                    images.append(canonical)
    for canonical in sources.values():
        if canonical not in images:
            images.append(canonical)

    def replace(match):
        node_id = unquote(match[2])
        label = unquote(match[1]) or '图片'
        image = sources.get(node_id)
        if not image:
            raise ValueError(f'引用图片“{label}”未连接或没有可用图片，请重新引用后生成')
        return f'参考图{images.index(image) + 1}'

    for key in fields:
        input_payload[key] = IMAGE_MENTION.sub(replace, input_payload[key])
    if images:
        # All existing executor aliases must agree; do not let a higher-priority
        # legacy image/images field override the newly numbered source list.
        input_payload['source_images'] = images
        if 'image_urls' in input_payload:
            input_payload['image_urls'] = images
        for key in ('image', 'images'):
            if key in input_payload:
                input_payload[key] = images
        for key in ('image_url', 'source_image_url'):
            if key in input_payload:
                input_payload[key] = images[0]
        input_payload['prompt'] = (
            input_payload.get('prompt', '')
            + '\n\n（参考图编号对应随请求发送的图片顺序，从1开始。）'
        )
