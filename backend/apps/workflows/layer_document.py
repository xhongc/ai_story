"""Validate the versioned input for server-side image layer rendering."""
import math
import re

from rest_framework.exceptions import ValidationError


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value


def validate_layer_document(document):
    if (not isinstance(document, dict)
            or set(document) != {'schema_version', 'width', 'height', 'layers'}
            or type(document['schema_version']) is not int or document['schema_version'] != 1):
        raise ValidationError('图层文档版本或字段无效。')
    width, height = document['width'], document['height']
    if (type(width) is not int or type(height) is not int or not 1 <= width <= 8192
            or not 1 <= height <= 8192 or width * height > 32_000_000):
        raise ValidationError('图层画布尺寸超出范围。')
    layers = document['layers']
    if not isinstance(layers, list) or len(layers) > 128:
        raise ValidationError('图层数量超出范围。')
    seen = set()
    point_count = 0
    for layer in layers:
        if not isinstance(layer, dict):
            raise ValidationError('图层必须为对象。')
        common = {'id', 'type', 'name', 'visible', 'x', 'y', 'scale'}
        kind = layer.get('type')
        if (not common <= layer.keys() or not _identifier(layer['id'])
                or layer['id'] in seen or not isinstance(layer['name'], str)
                or len(layer['name']) > 255 or type(layer['visible']) is not bool
                or not _number(layer['scale'], 0.1, 3)
                or not all(_number(layer[key], -32768, 32768) for key in ('x', 'y'))):
            raise ValidationError('图层标识或变换无效。')
        seen.add(layer['id'])
        extra = layer.keys() - common
        if kind == 'image':
            if (extra != {'asset_id', 'width', 'height'} or not _identifier(layer['asset_id'])
                    or not all(_number(layer[key], 0.01, 32768) for key in ('width', 'height'))):
                raise ValidationError('图片图层需要素材 ID 和有效尺寸。')
            continue
        color = layer.get('color')
        if (not isinstance(color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', color)
                or not _number(layer.get('size'), 0.01, 8192)):
            raise ValidationError('图层颜色或尺寸无效。')
        if kind == 'text':
            text = layer.get('text')
            weight = layer.get('fontWeight', 400)
            if (extra - {'text', 'size', 'color', 'fontWeight'} or not isinstance(text, str)
                    or not text.strip() or len(text) > 4096
                    or type(weight) is not int or weight not in (400, 700)):
                raise ValidationError('文字图层内容或字重无效。')
        elif kind in ('brush', 'arrow'):
            points = layer.get('points')
            if (extra != {'points', 'size', 'color'} or not isinstance(points, list)
                    or len(points) < 2 or point_count + len(points) > 50_000):
                raise ValidationError('图层笔迹超出范围。')
            point_count += len(points)
            if any(not isinstance(point, dict) or set(point) != {'x', 'y'}
                   or not all(_number(point[key], -32768, 32768) for key in ('x', 'y'))
                   for point in points):
                raise ValidationError('图层笔迹坐标无效。')
        else:
            raise ValidationError('不支持的图层类型。')
    return document


def layer_asset_catalog(user, canvas):
    from apps.agent.models import WorkspaceSession
    from .production_continuity import workspace_assets

    return {
        'revision': canvas.edit_revision,
        'workspace_ids': [str(pk) for pk in WorkspaceSession.objects.filter(
            user=user, project_id=canvas.project_id,
        ).order_by('id').values_list('pk', flat=True)],
        'assets': workspace_assets(canvas, kinds=('image',)),
    }


def read_layer_images(user, canvas_id, document):
    """Load image bytes from the current project's versioned workspace catalog."""
    from apps.agent.models import WorkspaceSession
    from apps.agent.services import workspace
    from .production_continuity import workspace_assets
    from .state_service import owned_canvas

    canvas = owned_canvas(user, canvas_id)
    validate_layer_document(document)
    ids = {layer['asset_id'] for layer in document['layers'] if layer['type'] == 'image'}
    if not ids:
        return {}
    sources = {asset['id']: asset['source'] for asset in workspace_assets(canvas, kinds=('image',))
               if asset['id'] in ids}
    if sources.keys() != ids:
        raise ValidationError('图片素材不在当前项目中，或引用版本已变化。')

    images = {}
    total = 0
    for asset_id, source in sources.items():
        session = WorkspaceSession.objects.filter(
            pk=source['session_id'], user=user, project_id=canvas.project_id,
        ).first()
        if session is None:
            raise ValidationError('图片素材已不可访问。')
        data, _ = workspace.read_image(session, source['id'], source['version'])
        total += len(data)
        if total > 20 * 1024 * 1024:
            raise ValidationError('图层原图总大小超过 20 MB。')
        images[asset_id] = data
    return images


def render_layer_png(user, canvas_id, document):
    """Render the authorized document to a transparent PNG."""
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont

    images = read_layer_images(user, canvas_id, document)
    width, height = document['width'], document['height']
    output = Image.new('RGBA', (width, height))
    draw = ImageDraw.Draw(output)
    for layer in document['layers']:
        if not layer['visible']:
            continue
        x, y, scale = layer['x'], layer['y'], layer['scale']
        kind = layer['type']
        if kind == 'image':
            w, h = layer['width'] * scale, layer['height'] * scale
            left, top = max(0, math.floor(x)), max(0, math.floor(y))
            right, bottom = min(width, math.ceil(x + w)), min(height, math.ceil(y + h))
            if right <= left or bottom <= top:
                continue
            try:
                with Image.open(BytesIO(images[layer['asset_id']])) as source:
                    sx, sy = source.width / w, source.height / h
                    pixels = source.convert('RGBA').transform(
                        (right - left, bottom - top), Image.Transform.AFFINE,
                        (sx, 0, (left - x) * sx, 0, sy, (top - y) * sy),
                        resample=Image.Resampling.BILINEAR,
                    )
            except OSError as exc:
                raise ValidationError('无法解码图层图片。') from exc
            output.alpha_composite(pixels, (left, top))
        elif kind == 'text':
            weight = 'Bold' if layer.get('fontWeight') == 700 else 'Regular'
            size = max(1, round(layer['size'] * scale))
            try:
                font = ImageFont.truetype(f'NotoSansCJK-{weight}.ttc', size, index=2)
            except OSError:
                font = ImageFont.load_default(size=size)
            draw.text((x, y), layer['text'].replace('\n', ' '), font=font,
                      fill=layer['color'], anchor='lt')
        else:
            points = [(x + p['x'] * scale, y + p['y'] * scale) for p in layer['points']]
            size = layer['size'] * scale
            if kind == 'arrow':
                start, end = points[0], points[-1]
                angle = math.atan2(end[1] - start[1], end[0] - start[0])
                head = [(end[0] - size * 4 * math.cos(angle + offset),
                         end[1] - size * 4 * math.sin(angle + offset))
                        for offset in (-math.pi / 6, math.pi / 6)]
                strokes = (points, [head[0], end, head[1]])
            else:
                strokes = (points,)
            radius = size / 2
            for stroke in strokes:
                draw.line(stroke, fill=layer['color'], width=max(1, round(size)), joint='curve')
                for px, py in (stroke[0], stroke[-1]):
                    draw.ellipse((px - radius, py - radius, px + radius, py + radius),
                                 fill=layer['color'])
    result = BytesIO()
    output.save(result, format='PNG')
    return result.getvalue()


def submit_layer_render(user, canvas_id, payload, *, check_authorization=None):
    from uuid import UUID
    from django.shortcuts import get_object_or_404
    from apps.agent.models import WorkspaceSession
    from apps.agent.services.workspace import commit_file
    from .state_service import check_revision, fingerprint, owned_canvas

    if not isinstance(payload, dict) or set(payload) != {
        'request_id', 'base_revision', 'workspace_id', 'document',
    }:
        raise ValidationError('图层渲染请求字段无效。')
    try:
        request_id = UUID(str(payload['request_id']))
        workspace_id = UUID(str(payload['workspace_id']))
    except ValueError as exc:
        raise ValidationError('工作区和请求 ID 必须是 UUID。') from exc
    canvas = owned_canvas(user, canvas_id)
    session = get_object_or_404(WorkspaceSession, pk=workspace_id, user=user, project_id=canvas.project_id)
    document = validate_layer_document(payload['document'])
    digest = fingerprint(['layer-render', str(canvas.pk), payload['base_revision'], document])

    def render():
        check_revision(owned_canvas(user, canvas_id), payload['base_revision'])
        return [render_layer_png(user, canvas_id, document)]

    result = commit_file(session, f'layers-{request_id}.png', render, '', request_id, digest,
                         check_authorization=check_authorization)
    return {**result, 'workspace_id': str(session.pk), 'request_id': str(request_id)}
