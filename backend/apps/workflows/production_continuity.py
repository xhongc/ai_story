"""Read-only production provenance and delivery checks over authoritative records.

No generation, remote media downloads, or adoption occurs in these helpers.
"""
from urllib.parse import quote

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.projects.storyboard_state import snapshot, validate_candidate
from .models import WorkflowComposition
from .state_service import StateConflict, fingerprint, owned_canvas


def storyboard_version(row):
    """Content version intentionally excludes order and timestamps."""
    return fingerprint({key: row[key] for key in (
        'id', 'scene_description', 'narration_text', 'image_prompt', 'duration_seconds')})


def source_reference(kind, identity, version, storyboard=None):
    result = {'schema_version': 1, 'type': kind, 'id': str(identity), 'version': str(version)}
    if storyboard:
        result.update(storyboard_id=storyboard['id'], storyboard_version=storyboard_version(storyboard))
    return result


def project_assets(canvas):
    """Immutable source descriptors; record duration is not a probed media fact."""
    from apps.content.models import GeneratedVideo
    from .composition_service import validate_document

    stories = {s['id']: s for s in snapshot(canvas.project)['document']['storyboards']}
    result = []
    for video in GeneratedVideo.objects.filter(
            storyboard__project_id=canvas.project_id, status='completed').select_related('storyboard'):
        row = stories.get(str(video.storyboard_id))
        source = source_reference('project_video', video.pk,
                                  fingerprint([video.video_url, video.updated_at.isoformat()]), row)
        # Existing rows do not establish the storyboard version used at generation.
        # Only a stored input snapshot can do so; current content is not evidence.
        source.pop('storyboard_version', None)
        asset = {'id': f"project-video:{video.pk}:{source['version'][:24]}", 'kind': 'video',
                 'label': f'分镜 {video.storyboard.sequence_number}', 'url': video.video_url,
                 'availability': 'ready', 'source': source}
        try:
            validate_document({'name': 'catalog', 'portrait': False, 'tracks': [],
                               'clips': [], 'assets': [asset]})
        except ValidationError:
            continue
        result.append(asset)
    return result


def workspace_assets(canvas, *, kinds=('video', 'audio')):
    from apps.agent.models import WorkspaceSession, WorkspaceGeneration
    from apps.agent.services import workspace

    # Sessions of one project share the same filesystem. Pick a stable authorized
    # route rather than returning the same file once for each conversation.
    session = WorkspaceSession.objects.filter(
        project_id=canvas.project_id, user_id=canvas.created_by_id).order_by('id').first()
    if session is None:
        return []
    generated = {}
    for job in WorkspaceGeneration.objects.filter(session__project_id=canvas.project_id,
            session__user_id=canvas.created_by_id, status='succeeded').order_by('created_at'):
        if job.result.get('path') and job.result.get('version'):
            generated[(job.result['path'], job.result['version'])] = job
    shot_ids = {str(pk) for pk in canvas.project.storyboards.values_list('pk', flat=True)}
    assets = []
    for entry in workspace.list_entries(session):
        mime = entry.get('mime', '')
        kind = mime.partition('/')[0]
        if kind not in kinds:
            continue
        source = source_reference('workspace_file', entry['path'], entry['version'])
        source['session_id'] = str(session.pk)
        source['size_bytes'] = entry['size']
        job = generated.get((entry['path'], entry['version']))
        if job:
            source['generation_id'] = str(job.pk)
            shot = job.payload.get('input_snapshot', {}).get('storyboard', {})
            if shot.get('id') in shot_ids and shot.get('content_version'):
                source.update(storyboard_id=shot['id'], storyboard_version=shot['content_version'])
        identity = fingerprint([str(canvas.project_id), entry['path'], entry['version'], source])
        assets.append({'id': f'workspace:{identity}', 'kind': kind, 'label': entry['name'],
            'availability': 'ready', 'source': source,
            'url': f'/api/v1/agent/workspaces/{session.pk}/file/?path={quote(entry["path"], safe="")}'
                   f'&download=1&expected_version={quote(entry["version"], safe="")}'})
    return assets


def validate_storyboard_links(canvas, document):
    """UI may link existing shots; it cannot link shots from another project."""
    from apps.projects.storyboard_state import owned_project

    project = owned_project(canvas.created_by, canvas.project_id)
    ids = {str(i) for i in project.storyboards.values_list('id', flat=True)}
    for clip in document['clips']:
        shot_id = clip.get('storyboardId')
        if shot_id is not None and shot_id not in ids:
            raise ValidationError('片段只能关联当前项目已有的分镜')


def storyboard_impact(user, canvas_id, payload):
    """Preview field dependencies only. Unknown generation inputs stay unknown."""
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        from apps.projects.storyboard_state import owned_project
        canvas.project = owned_project(user, canvas.project_id)
        current = validate_candidate(canvas.project, payload)
        before = {row['id']: row for row in current['document']['storyboards']}
        from apps.projects.production_catalog import build_shot_catalog
        catalog = build_shot_catalog(canvas, current['document']['storyboards'])
        related = {row['storyboard_id']: row for row in catalog['storyboards']}
        changes = []
        for row in payload['document']['storyboards']:
            previous = before.get(row['id'], {})
            fields = [key for key in row if key != 'id' and row[key] != previous.get(key)]
            if not fields:
                continue
            reasons = []
            if 'sequence_number' in fields:
                reasons.append({'scope': 'composition', 'reason': '镜头顺序改变，需要检查编排'})
            if 'narration_text' in fields:
                reasons.append({'scope': 'audio_subtitles', 'reason': '台词改变，需要检查音频与字幕'})
            if any(key in fields for key in ('scene_description', 'image_prompt')):
                reasons.append({'scope': 'image_video', 'reason': '画面描述改变，需要检查图像与视频'})
            if 'duration_seconds' in fields:
                reasons.append({'scope': 'timing', 'reason': '计划时长改变，需要检查剪辑与音画节奏'})
            dependencies = related.get(row['id'], {'media': [], 'compositions': [], 'renders': []})
            clips = [clip['id'] for timeline in dependencies['compositions'] for clip in timeline['clips']]
            changes.append({'storyboard_id': row['id'], 'changed_fields': fields,
                            'status': 'needs_review', 'impacts': reasons, 'clip_ids': clips,
                            'media': dependencies['media'],
                            'compositions': dependencies['compositions'],
                            'renders': dependencies['renders'],
                            'candidate_content_version': storyboard_version(row)})
        return {'schema_version': 1, 'base_revision': current['revision'],
                'composition_revision': catalog['composition_revision'],
                'changes': changes, 'generation_submitted': False,
                'coverage': catalog['coverage'], 'unlinked_clip_ids': catalog['unlinked_clip_ids'],
                'rules': ['影响预览不自动生成，不推断未记录的素材依赖。']}


def delivery_manifest(user, canvas_id, base_revision):
    """Build a sanitized manifest; this is not a render/export success receipt."""
    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        from .models import WorkflowCanvas
        canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=canvas.pk,
                                  project__user=user, created_by=user)
        from apps.projects.storyboard_state import owned_project
        canvas.project = owned_project(user, canvas.project_id)
        composition = WorkflowComposition.objects.select_for_update().filter(canvas=canvas).first()
        if not composition or type(base_revision) is not int or base_revision != composition.revision:
            raise StateConflict('请保存并重新读取当前剪辑版本后构建交付清单')
        document = composition.document
        shots = snapshot(canvas.project)
        shot_map = {row['id']: row for row in shots['document']['storyboards']}
        used = {clip.get('assetId') for clip in document['clips'] if clip['kind'] != 'text'}
        blockers = []
        warnings = []
        if not document['clips']:
            blockers.append({'code': 'empty_composition'})
        for clip in document['clips']:
            if clip.get('pendingSequence') or 'out' not in clip:
                blockers.append({'code': 'unknown_clip_range', 'clip_id': clip['id']})
        assets = []
        from .media_facts import verified_asset_facts
        facts_by_asset = verified_asset_facts(canvas, document['assets'])
        for asset in document['assets']:
            if asset['id'] not in used:
                continue
            if asset['availability'] != 'ready':
                blockers.append({'code': 'missing_asset', 'asset_id': asset['id']})
            # Omit all playback URLs: even ordinary URLs may contain credentials.
            source = asset.get('source', {})
            shot_id = source.get('storyboard_id')
            if shot_id and source.get('storyboard_version'):
                if shot_id not in shot_map:
                    warnings.append({'code': 'source_storyboard_missing', 'asset_id': asset['id']})
                elif storyboard_version(shot_map[shot_id]) != source['storyboard_version']:
                    warnings.append({'code': 'source_input_outdated', 'asset_id': asset['id']})
            elif shot_id:
                warnings.append({'code': 'source_input_version_unknown', 'asset_id': asset['id']})
            assets.append({'id': asset['id'], 'kind': asset['kind'],
                'availability': asset['availability'],
                'source': {key: source[key] for key in ('type', 'version', 'generation_id', 'storyboard_id', 'storyboard_version')
                           if key in source},
                'metadata_trust': 'server_verified' if asset['id'] in facts_by_asset else 'recorded_unverified',
                'verified_metadata': facts_by_asset.get(asset['id']),
                'recorded_duration': asset.get('duration')})
        linked = {clip['storyboardId'] for clip in document['clips'] if clip.get('storyboardId')}
        linked.update(asset.get('source', {}).get('storyboard_id') for asset in document['assets'] if asset['id'] in used)
        return {'schema_version': 1, 'canvas_id': str(canvas.pk),
                'composition_revision': composition.revision, 'storyboards_revision': shots['revision'],
                'state': 'manifest_built', 'rendered': False, 'exported': False,
                'assets': assets, 'clips': [{key: clip[key] for key in (
                    'id', 'assetId', 'storyboardId', 'kind', 'trackId', 'start', 'in', 'out', 'text') if key in clip}
                    for clip in document['clips']],
                'storyboards': [{'id': row['id'], 'content_version': storyboard_version(row)}
                                for row in shots['document']['storyboards'] if row['id'] in linked],
                'blockers': blockers, 'warnings': warnings,
                'checks_pending': ['media_access', 'verified_metadata', 'render', 'export_playback']}
