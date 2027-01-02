"""Adopt generated shots into the existing workspace and versioned editor, explicitly."""
import hashlib
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from apps.agent.models import WorkspaceSession
from apps.agent.services import workspace
from apps.projects.storyboard_state import owned_project
from apps.workflows.composition_service import read_composition, save_composition
from apps.workflows.models import WorkflowCanvas
from apps.workflows.production_continuity import workspace_assets
from apps.workflows.state_service import fingerprint, StateConflict
from . import creative, remake_media, services
from .models import VideoIntegrationReceipt


def editor_targets(user, project_id):
    return [{'id': str(canvas.pk), 'name': canvas.name,
             'revision': read_composition(user, canvas.pk)['revision']}
            for canvas in WorkflowCanvas.objects.filter(project_id=project_id, project__user=user, created_by=user)]


def adopt_timeline(user, project_id, job_id, run_id, payload):
    identity = services.request_uuid(payload.get('request_id'))
    digest = fingerprint(payload)
    with transaction.atomic():
        owned_project(user, project_id)
        run = creative.owned_run(user, project_id, job_id, run_id)
        previous = VideoIntegrationReceipt.objects.filter(run=run, request_id=identity).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('请求 ID 已用于其他剪辑导入。')
            return previous.result
        if run.kind != 'remake' or run.status != 'completed' or not run.progress.get('film'):
            raise ValidationError('请等待全部镜头生成完成后送入剪辑。')
        canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(), pk=services.request_uuid(payload.get('canvas_id')),
                                  project_id=project_id, project__user=user, created_by=user)
        state = read_composition(user, canvas.pk)
        base = payload.get('base_revision')
        if type(base) is not int or base != state['revision']:
            raise StateConflict('剪辑已更新，请保留草稿并重新读取，不能覆盖新版本。')
        # Fixed session ID makes orphaned file commits recoverable after a DB rollback.
        session, _ = WorkspaceSession.objects.get_or_create(pk=uuid.uuid5(run.pk, 'editor-workspace'),
            defaults={'user': user, 'project_id': project_id, 'title': '参考视频复刻素材'})
        if session.user_id != user.pk or str(session.project_id) != str(project_id):
            raise ValidationError('工作区来源不可访问。')
        root = remake_media.directory(run)
        paths = []
        for index, row in enumerate(run.snapshot['storyboards']):
            path = root / f'clip-{index:04d}.mp4'
            if not path.is_file():
                raise ValidationError('镜头片段不可访问，请先恢复生成任务。')
            filename = f'remake-{run.pk.hex}-{index:04d}.mp4'
            if path.stat().st_size > workspace.FILE_LIMIT:
                raise ValidationError('单镜头超过工作区 64 MB 限制，请先缩短片段或降低分辨率。')
            content_hash = hashlib.sha256(path.read_bytes()).hexdigest()
            def chunks(path=path):
                with path.open('rb') as handle:
                    yield from iter(lambda: handle.read(1024 * 1024), b'')
            expected = ''
            existing = workspace.entry_metadata(session, filename)
            if existing:
                handle, version = workspace.open_file(session, filename)
                with handle:
                    actual = hashlib.sha256()
                    for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                        actual.update(chunk)
                if actual.hexdigest() != content_hash:
                    raise StateConflict('已发布的复刻片段被修改，请保留素材并核对，不能覆盖。')
                expected = version
            workspace.commit_file(session, filename, chunks, expected,
                uuid.uuid5(run.pk, 'editor:' + str(index)), fingerprint([filename, content_hash]))
            paths.append(filename)
        catalog = {a['source']['id']: a for a in workspace_assets(canvas)}
        document = state.get('document') or {'name': '参考视频复刻', 'portrait': run.snapshot['aspect_ratio'] == '9:16',
                                            'tracks': [], 'assets': [], 'clips': []}
        track_id = 'remake-' + str(run.pk)
        if any(t['id'] == track_id for t in document['tracks']):
            raise StateConflict('此任务的镜头已在时间线中，请直接进入剪辑。')
        document['tracks'].append({'id': track_id, 'type': 'video', 'name': '参考视频复刻', 'muted': True})
        position = max([c['start'] + c.get('out', 0) - c['in'] for c in document['clips']] or [0])
        for index, (filename, row) in enumerate(zip(paths, run.snapshot['storyboards'])):
            asset = catalog.get(filename)
            if not asset:
                raise ValidationError('工作区素材尚未可见，请用原请求重试。')
            if not any(a['id'] == asset['id'] for a in document['assets']):
                document['assets'].append(asset)
            duration = row['duration_seconds']
            document['clips'].append({'id': str(uuid.uuid5(run.pk, 'clip:' + str(index))), 'kind': 'video',
                'trackId': track_id, 'assetId': asset['id'], 'label': f'分镜 {row["sequence_number"]}',
                'storyboardId': row['id'], 'start': position, 'in': 0, 'out': duration, 'volume': 0})
            position += duration
        result = save_composition(user, canvas.pk, {'schema_version': 1, 'request_id': 'remake:' + str(identity),
            'base_revision': base, 'document': document}, creating=base == 0)
        receipt = {'saved': True, 'canvas_id': str(canvas.pk), 'revision': result['revision'],
                   'message': '已追加到剪辑时间线，原有片段已保留。', 'clip_count': len(paths)}
        VideoIntegrationReceipt.objects.create(run=run, request_id=identity, fingerprint=digest, result=receipt)
        return receipt
