from base64 import b64encode
from dataclasses import dataclass


@dataclass(frozen=True)
class ToolImage:
    data: bytes
    mime_type: str
    metadata: dict

    def payload(self):
        result = tool_text_payload(self.metadata)
        result['content'].append({'type': 'image', 'mimeType': self.mime_type,
                                  'data': b64encode(self.data).decode('ascii')})
        return result


def mask_secret(value, visible=4):
    text = (value or '').strip()
    if not text:
        return ''
    if len(text) <= visible:
        return '*' * len(text)
    return '*' * (len(text) - visible) + text[-visible:]


def tool_text_payload(data, is_error=False):
    import json
    from django.core.serializers.json import DjangoJSONEncoder

    # DRF serializer.data may still contain UUID/Decimal/date values. Normalize
    # both representations so the wire response matches structuredContent.
    data = json.loads(json.dumps(data, cls=DjangoJSONEncoder, ensure_ascii=False))
    return {
        'content': [
            {
                'type': 'text',
                'text': json.dumps(data, ensure_ascii=False, indent=2),
            }
        ],
        'structuredContent': data,
        'isError': is_error,
    }

