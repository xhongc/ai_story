"""Versioned director contract, exported from the frontend catalog."""
import json
import math
import re
from pathlib import Path

from rest_framework.exceptions import ValidationError

CONTRACT = json.loads((Path(__file__).parent / 'contracts/director-v2.json').read_text())


def validate_value(value, schema, path='scene'):
    def fail(message):
        raise ValidationError({path: message})
    if 'const' in schema and (value != schema['const'] or isinstance(value, bool) != isinstance(schema['const'], bool)):
        fail('固定值不匹配')
    if 'enum' in schema and value not in schema['enum']:
        fail('不支持的值')
    kind = schema.get('type')
    checks = {'object': lambda: isinstance(value, dict), 'array': lambda: isinstance(value, list),
              'string': lambda: isinstance(value, str), 'boolean': lambda: type(value) is bool,
              'integer': lambda: type(value) is int,
              'number': lambda: type(value) is int or (type(value) is float and math.isfinite(value))}
    if kind in checks and not checks[kind]():
        fail('数据类型无效')
    if kind == 'object':
        for key in schema.get('required', []):
            if key not in value:
                fail(f'缺少字段 {key}')
        for key, item in value.items():
            child = schema.get('properties', {}).get(key)
            if child is None and schema.get('additionalProperties') is False:
                fail(f'不支持字段 {key}')
            if child is not None:
                validate_value(item, child, f'{path}.{key}')
    elif kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', float('inf')):
            fail('数组长度无效')
        for index, item in enumerate(value):
            validate_value(item, schema['items'], f'{path}[{index}]')
    elif kind == 'string':
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', float('inf')):
            fail('字符串长度无效')
        if schema.get('pattern') and not re.fullmatch(schema['pattern'], value):
            fail('格式无效')
    elif kind in ('number', 'integer') and not schema.get('minimum', -float('inf')) <= value <= schema.get('maximum', float('inf')):
        fail('数值超出范围')


def validate_scene(scene):
    try:
        encoded = json.dumps(scene, allow_nan=False, ensure_ascii=False)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValidationError('场景必须是有效 JSON') from exc
    if len(encoded.encode()) > 1024 * 1024:
        raise ValidationError('场景不能超过 1 MB')
    validate_value(scene, CONTRACT['schema'])
    ids = [item['id'] for item in scene['objects'] + scene['cameras']]
    if len(set(ids)) != len(ids):
        raise ValidationError('对象和机位 ID 必须唯一')
    if scene['activeCameraId'] not in {item['id'] for item in scene['cameras']}:
        raise ValidationError('当前机位不存在')
    assets = {item['id']: item for item in CONTRACT['assets']}
    for obj in scene['objects']:
        asset = assets[obj['assetId']]
        for key in ('type', 'category'):
            if key in obj and obj[key] != asset[key]:
                raise ValidationError('资产类型不匹配')
        if 'pose' in obj and asset['type'] not in ('actor', 'child'):
            raise ValidationError('只有角色支持骨骼姿态')
    return scene
