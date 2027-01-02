"""Versioned timeline documents. Rendering and media generation remain separate."""
import json
from urllib.parse import urlsplit

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from .director_contract import validate_value
from .models import WorkflowCanvas, WorkflowCanvasEvent, WorkflowComposition, WorkflowCompositionChange
from .state_service import StateConflict, fingerprint, owned_canvas

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
ID = {'type': 'string', 'minLength': 1, 'maxLength': 200}
SOURCE = {'type': 'object', 'additionalProperties': False,
    'required': ['schema_version', 'type', 'id', 'version'],
    'properties': {'schema_version': {'type': 'integer', 'enum': [1]},
        'type': {'enum': ['project_video', 'workspace_file']},
        'id': {'type': 'string', 'minLength': 1, 'maxLength': 1024}, 'version': ID,
        'session_id': ID, 'generation_id': ID, 'storyboard_id': ID, 'storyboard_version': ID}}
SOURCE['properties']['size_bytes'] = {'type': 'integer', 'minimum': 0}
NUMBER = {'type': 'number', 'minimum': 0, 'maximum': 86400}
PROPERTIES = {
    'id': ID, 'kind': {'enum': ['video', 'audio', 'text']}, 'trackId': ID,
    'assetId': ID, 'label': {'type': 'string', 'maxLength': 2000},
    'start': NUMBER, 'in': NUMBER, 'out': NUMBER, 'duration': NUMBER,
    'text': {'type': 'string', 'maxLength': 2000},
    'fontSize': {'type': 'number', 'minimum': 12, 'maximum': 120},
    'color': {'type': 'string', 'pattern': '^#[0-9a-fA-F]{6}$'},
    'volume': {'type': 'number', 'minimum': 0, 'maximum': 1},
    'opacity': {'type': 'number', 'minimum': 0, 'maximum': 1},
    'scale': {'type': 'number', 'minimum': 0.1, 'maximum': 2},
    'x': {'type': 'number', 'minimum': 0, 'maximum': 1},
    'y': {'type': 'number', 'minimum': 0, 'maximum': 1},
    'transition': {'enum': ['none', 'fade', 'dissolve']},
    'transitionDuration': NUMBER, 'pendingSequence': {'type': 'boolean'},
    'storyboardId': ID,
}
SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['name', 'portrait', 'tracks', 'clips', 'assets'],
    'properties': {
        'name': {'type': 'string', 'minLength': 1, 'maxLength': 255},
        'portrait': {'type': 'boolean'},
        'tracks': {'type': 'array', 'maxItems': 100, 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'name', 'type', 'muted'],
            'properties': {'id': ID, 'name': {'type': 'string', 'minLength': 1, 'maxLength': 100},
                           'type': {'enum': ['video', 'audio', 'text']}, 'muted': {'type': 'boolean'}},
        }},
        'assets': {'type': 'array', 'maxItems': 2000, 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['id', 'kind', 'label', 'url', 'availability'],
            'properties': {'id': ID, 'kind': {'enum': ['video', 'audio']},
                'label': {'type': 'string', 'maxLength': 2000},
                'url': {'type': 'string', 'maxLength': 8192}, 'duration': NUMBER,
                'availability': {'enum': ['ready', 'missing']}, 'sourceNodeId': ID,
                'source': SOURCE,
                'missingReason': {'type': 'string', 'maxLength': 255}},
        }},
        'clips': {'type': 'array', 'maxItems': 2000, 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['id', 'kind', 'trackId', 'start', 'in'], 'properties': PROPERTIES,
        }},
    },
}


def validate_document(document):
    try:
        encoded = json.dumps(document, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError('剪辑文档必须是有效 JSON') from exc
    if len(encoded.encode('utf-8')) > MAX_DOCUMENT_BYTES:
        raise ValidationError('剪辑文档不能超过 2 MB')
    validate_value(document, SCHEMA, 'document')
    if not document['name'].strip():
        raise ValidationError('成片名称不能为空')
    maps = {}
    for field in ('tracks', 'assets', 'clips'):
        values = document[field]
        maps[field] = {item['id']: item for item in values}
        if len(maps[field]) != len(values):
            raise ValidationError(f'{field} 中的 ID 必须唯一')
    for asset in document['assets']:
        url = asset['url']
        if asset['availability'] == 'missing':
            if url:
                raise ValidationError('待重新关联的素材不能包含播放地址')
        else:
            try:
                parsed = urlsplit(url)
            except ValueError as exc:
                raise ValidationError('素材地址无效') from exc
            if not url or url.startswith('//') or '\\' in url or any(ord(c) < 32 for c in url):
                raise ValidationError('素材地址无效')
            if parsed.scheme:
                if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
                    raise ValidationError('素材地址只支持 HTTP(S) 或站内路径')
            elif not url.startswith(('/storage/', '/media/', '/api/v1/')) and not url.startswith(('storage/', 'media/')):
                raise ValidationError('素材地址必须是可持久访问的地址')
    for clip in document['clips']:
        track = maps['tracks'].get(clip['trackId'])
        if not track or track['type'] != clip['kind']:
            raise ValidationError('片段类型与轨道不匹配')
        if clip['kind'] == 'text':
            if not clip.get('text', '').strip() or 'out' not in clip:
                raise ValidationError('字幕需要内容和有效时长')
            asset = None
        else:
            asset = maps['assets'].get(clip.get('assetId'))
            if not asset or asset['kind'] != clip['kind']:
                raise ValidationError('媒体片段必须引用同类型的文档素材')
        if 'out' not in clip:
            # Old assemblies can lack duration until their media is relinked/read.
            # Keep that uncertainty explicit instead of inventing a source range.
            if not asset or not clip.get('pendingSequence') or asset.get('duration', 0) > 0:
                raise ValidationError('未知片段时长须显式标记待解析')
        else:
            if clip['out'] - clip['in'] < 0.1 - 1e-8:
                raise ValidationError('片段至少保留 0.1 秒')
            duration = asset.get('duration') if asset else None
            if duration is not None and clip['out'] > duration + 0.1:
                raise ValidationError('裁剪范围超过记录的素材时长')
        if clip.get('transition') == 'dissolve':
            if clip['kind'] != 'video' or not any(
                previous['trackId'] == clip['trackId'] and previous['start'] < clip['start']
                for previous in document['clips']
            ):
                raise ValidationError('交叉叠化需要同一视频轨道的前一片段')
    return document


def present(composition, *, document=None, revision=None):
    return {'exists': True, 'id': str(composition.id), 'canvas_id': str(composition.canvas_id),
            'schema_version': composition.schema_version,
            'revision': composition.revision if revision is None else revision,
            'document': composition.document if document is None else document}


def read_composition(user, canvas_id):
    canvas = owned_canvas(user, canvas_id)
    composition = WorkflowComposition.objects.filter(canvas=canvas).first()
    return present(composition) if composition else {'exists': False, 'revision': 0, 'schema_version': 1}


def read_composition_history(user, canvas_id, *, saved_only=False):
    canvas = owned_canvas(user, canvas_id)
    changes = WorkflowCompositionChange.objects.filter(composition__canvas=canvas)
    if saved_only:
        changes = changes.filter(origin='version')
    return [{'revision': change.revision, 'base_revision': change.base_revision,
             'origin': change.origin, 'created_at': change.created_at.isoformat().replace('+00:00', 'Z'),
             'clip_count': len(change.document.get('clips', []))}
            for change in (changes.order_by('-revision') if saved_only else changes.order_by('-revision')[:50])]


def read_composition_version(user, canvas_id, revision):
    canvas = owned_canvas(user, canvas_id)
    change = get_object_or_404(
        WorkflowCompositionChange.objects.select_related('composition'),
        composition__canvas=canvas, revision=revision, origin='version',
    )
    return present(change.composition, document=change.document, revision=change.revision)


def save_composition(user, canvas_id, payload, *, creating=False, source="ui", include_project_sources=True):
    if source == "agent":
        payload = {**payload, "origin": "agent"}
    owned_canvas(user, canvas_id)
    request_id = payload.get('request_id')
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 100:
        raise ValidationError('需要 1 到 100 字符的 request_id')
    if payload.get('schema_version') != 1 or type(payload.get('schema_version')) is not int:
        raise ValidationError('不支持的剪辑文档版本')
    origin = payload.get('origin', 'ui')
    if origin not in (('agent',) if source == 'agent' else ('ui', 'legacy_import', 'version')):
        raise ValidationError('无效的修改来源')
    digest = fingerprint({'creating': creating, **payload})
    with transaction.atomic():
        canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=canvas_id,
                                  project__user=user, created_by=user)
        composition = WorkflowComposition.objects.select_for_update().filter(canvas=canvas).first()
        if composition:
            previous = composition.changes.filter(actor=user, request_id=request_id).first()
            if previous:
                if previous.fingerprint != digest:
                    raise StateConflict('request_id 已用于其他剪辑内容')
                return present(composition, document=previous.document, revision=previous.revision)
        current = composition.revision if composition else 0
        base = payload.get('base_revision')
        if type(base) is not int or base != current or creating == bool(composition):
            raise StateConflict({'code': 'composition_conflict', 'current_revision': current,
                                 'detail': '云端剪辑已变化，请先保留本地草稿并重新读取。'})
        document = validate_document(payload.get('document'))
        from .production_continuity import validate_storyboard_links
        validate_storyboard_links(canvas, document)
        validate_source_assets(canvas, document, composition)
        from .media_facts import validate_verified_ranges
        validate_verified_ranges(canvas, document)
        if source == 'agent':
            validate_agent_assets(canvas, document, composition, include_project_sources=include_project_sources)
        if not composition:
            composition = WorkflowComposition.objects.create(canvas=canvas, document=document)
        else:
            composition.document = document
            composition.revision += 1
            composition.save(update_fields=['document', 'revision', 'updated_at'])
        change = WorkflowCompositionChange.objects.create(composition=composition, actor=user,
            request_id=request_id, fingerprint=digest, base_revision=base, revision=composition.revision,
            origin=origin, document=document)
        WorkflowCanvasEvent.objects.create(canvas=canvas, kind='composition',
                                           revision=composition.revision, change_id=change.id)
        return present(composition)


def composition_assets(canvas, composition=None, *, include_project_sources=True):
    """Authorized source snapshots; no remote fetch and no media generation."""
    import hashlib
    if composition is None:
        composition = WorkflowComposition.objects.filter(canvas=canvas).first()
    assets = {a['id']: a for a in (composition.document['assets'] if composition else [])}
    for node in canvas.nodes.filter(status='completed'):
        output = node.latest_output or {}
        if not isinstance(output, dict):
            continue
        for kind in ('video', 'audio'):
            url = output.get(kind + '_url') or output.get(kind + 'Url')
            if not isinstance(url, str) or not url:
                continue
            identity = hashlib.sha256(url.encode()).hexdigest()[:24]
            asset = {'id': f'node:{node.id}:{kind}:{identity}', 'kind': kind,
                     'label': node.title, 'url': url, 'availability': 'ready',
                     'sourceNodeId': str(node.id)}
            try:
                validate_document({'name': 'assets', 'portrait': False, 'tracks': [],
                                   'clips': [], 'assets': [asset]})
            except ValidationError:
                continue
            assets.setdefault(asset['id'], asset)
    if include_project_sources:
        from .production_continuity import project_assets, workspace_assets
        for asset in [*project_assets(canvas), *workspace_assets(canvas)]:
            assets.setdefault(asset['id'], asset)
    return list(assets.values())


def validate_source_assets(canvas, document, composition=None):
    """Source descriptors are server facts even for ordinary HTTP clients."""
    previous = {a['id']: a for a in (composition.document['assets'] if composition else [])
                if 'source' in a}
    for asset in document['assets']:
        old = previous.get(asset['id'])
        if old and old['url'] == asset['url'] and 'source' not in asset:
            raise ValidationError('不能丢弃已有素材来源，请升级客户端；重新关联素材时须提供新的媒体地址')
    sourced = [asset for asset in document['assets'] if 'source' in asset]
    if not sourced:
        return
    # Retaining a snapshot must not require its source to still exist. New or
    # altered source descriptors must match a currently authorized catalog row.
    def identity(asset):
        return {key: asset.get(key) for key in ('id', 'kind', 'url', 'source')}

    changed = [asset for asset in sourced if identity(asset) != identity(previous.get(asset['id'], {}))]
    if changed:
        allowed = {a['id']: a for a in composition_assets(canvas, composition)
                   if a['id'] not in previous}
        for asset in changed:
            if identity(asset) != identity(allowed.get(asset['id'], {})):
                raise ValidationError('来源记录必须原样引用当前素材目录，不能编造或修改来源事实')


def validate_agent_assets(canvas, document, composition=None, *, include_project_sources=True):
    allowed = {asset['id']: asset for asset in composition_assets(
        canvas, composition, include_project_sources=include_project_sources)}
    for asset in document['assets']:
        if asset != allowed.get(asset['id']):
            raise ValidationError('Agent 只能引用素材目录中的原始记录，不能编造或修改素材地址、状态和时长')
    from .media_facts import validate_verified_ranges
    validate_verified_ranges(canvas, document)
