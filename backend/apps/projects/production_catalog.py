"""Read-only shot provenance over existing domain records; never fetch media."""
from apps.agent.models import WorkspaceGeneration
from apps.content.models import GeneratedImage, GeneratedVideo
from apps.workflows.models import CompositionRender, WorkflowComposition
from apps.workflows.state_service import fingerprint


def input_status(recorded_version, current_version):
    if not recorded_version:
        return 'unknown'
    return 'current' if recorded_version == current_version else 'outdated'


def linked_clips(document, shot_id):
    """An explicit clip link and a frozen asset source are separate evidence."""
    assets = {asset['id']: asset for asset in document.get('assets', [])}
    result = []
    for clip in document.get('clips', []):
        source = assets.get(clip.get('assetId'), {}).get('source', {})
        evidence = []
        if clip.get('storyboardId') == shot_id:
            evidence.append('clip_storyboard_link')
        if source.get('storyboard_id') == shot_id:
            evidence.append('asset_input_snapshot')
        if evidence:
            result.append({
                'id': clip['id'], 'kind': clip['kind'], 'start': clip['start'],
                'end': (clip['start'] + clip['out'] - clip['in']
                        if 'out' in clip and not clip.get('pendingSequence') else None),
                'asset_id': clip.get('assetId'), 'evidence': evidence,
            })
    return result


def build_shot_catalog(canvas, rows):
    """Caller must lock/authorize the project and canvas before reading.

    Related project media are records, not proof that a file is still readable.
    Timeline and render references stay within the authorized canvas.
    """
    from apps.workflows.production_continuity import storyboard_version

    shots = {row['id']: {
        'storyboard_id': row['id'], 'sequence_number': row['sequence_number'],
        'content_version': storyboard_version(row), 'media': [], 'compositions': [], 'renders': [],
    } for row in rows}
    for model, kind in ((GeneratedImage, 'image'), (GeneratedVideo, 'video')):
        for identity, shot_id, status, updated in model.objects.filter(
                storyboard__project_id=canvas.project_id,
        ).order_by('created_at', 'pk').values_list('pk', 'storyboard_id', 'status', 'updated_at'):
            shot = shots.get(str(shot_id))
            if shot is None:
                continue
            shot['media'].append({
                'id': str(identity), 'type': 'project_' + kind, 'kind': kind,
                'status': status, 'input_version': None, 'input_status': 'unknown',
                'record_version': fingerprint([str(identity), updated.isoformat()]),
                'media_check': 'not_checked',
            })
    for job in WorkspaceGeneration.objects.filter(
            session__project_id=canvas.project_id, session__user_id=canvas.created_by_id,
    ).order_by('created_at', 'pk').only('id', 'kind', 'status', 'payload', 'result'):
        source = job.payload.get('input_snapshot', {}).get('storyboard', {})
        shot = shots.get(source.get('id'))
        if shot is None:
            continue
        version = source.get('content_version')
        shot['media'].append({
            'id': str(job.pk), 'type': 'workspace_generation',
            'kind': 'image' if job.kind == 'text2image' else 'video', 'status': job.status,
            'input_version': version, 'input_status': input_status(version, shot['content_version']),
            'record_version': job.result.get('version'), 'media_check': 'not_checked',
        })
    composition = WorkflowComposition.objects.filter(canvas=canvas).first()
    unlinked = []
    if composition:
        linked = set()
        for identity, shot in shots.items():
            clips = linked_clips(composition.document, identity)
            linked.update(clip['id'] for clip in clips)
            if clips:
                shot['compositions'].append({
                    'canvas_id': str(canvas.pk), 'name': canvas.name,
                    'revision': composition.revision, 'clips': clips,
                })
        unlinked = [clip['id'] for clip in composition.document.get('clips', [])
                    if clip['id'] not in linked]
    for render in CompositionRender.objects.filter(
            canvas=canvas, workspace__project_id=canvas.project_id,
            workspace__user_id=canvas.created_by_id,
    ).order_by('pk').only('id', 'status', 'snapshot', 'result'):
        for identity, shot in shots.items():
            clips = linked_clips(render.snapshot.get('document', {}), identity)
            if clips:
                shot['renders'].append({
                    'id': str(render.pk), 'status': render.status,
                    'composition_revision': render.snapshot.get('composition_revision'),
                    'artifact_version': render.result.get('version'),
                    'clip_ids': [clip['id'] for clip in clips],
                })
    return {
        'schema_version': 1, 'project_id': str(canvas.project_id), 'canvas_id': str(canvas.pk),
        'composition_revision': composition.revision if composition else 0,
        'storyboards': list(shots.values()),
        'unlinked_clip_ids': unlinked,
        'coverage': {
            'scope': 'project_media_and_current_canvas', 'complete': False,
            'limitations': ['unrecorded_dependencies', 'node_outputs_not_indexed',
                            'media_availability_not_checked', 'other_canvases_not_included'],
        },
    }


def read_production_catalog(user, canvas_id):
    from django.db import transaction
    from apps.projects.storyboard_state import owned_project, snapshot
    from apps.workflows.state_service import owned_canvas

    with transaction.atomic():
        canvas = owned_canvas(user, canvas_id)
        canvas.project = owned_project(user, canvas.project_id)
        state = snapshot(canvas.project)
        return {**build_shot_catalog(canvas, state['document']['storyboards']),
                'storyboards_revision': state['revision']}
