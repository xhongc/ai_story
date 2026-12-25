import copy
import hashlib
import math
import shutil
import uuid
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.models.capabilities import supports
from apps.projects.storyboard_state import commit_storyboards, owned_project, read_storyboards
from apps.workflows.state_service import StateConflict, fingerprint
from . import media
from .models import VideoAnalysisJob, VideoCandidateReceipt, VideoImportReceipt, VideoStoryboardSource


def request_uuid(value, field='request_id'):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError(f'{field} 必须是 UUID。') from exc


def owned_job(user, project_id, job_id, lock=False):
    qs = VideoAnalysisJob.objects.select_related('project', 'provider')
    if lock:
        qs = qs.select_for_update()
    return get_object_or_404(qs, pk=job_id, project_id=project_id, project__user=user)


def revision(job):
    return fingerprint({'shots': job.shots, 'candidate': job.candidate, 'source_hash': job.source_hash,
                        'characters': job.characters})


def serialize(job):
    return {'id': str(job.pk), 'project_id': str(job.project_id), 'schema_version': 1,
            'source_name': job.source_name, 'source_hash': job.source_hash,
            'provider_id': str(job.provider_id), 'status': job.status, 'phase': job.phase,
            'options': job.options,
            'facts': job.facts, 'shots': job.shots, 'candidate': job.candidate,
            'characters': job.characters,
            'revision': revision(job), 'error': job.error,
            'imported_shot_ids': [str(x) for x in job.imported_shots.values_list('shot_id', flat=True)],
            'created_at': job.created_at.isoformat(), 'updated_at': job.updated_at.isoformat()}


def dispatch(job_id):
    from .tasks import analyze_video
    try:
        # Explicitly asynchronous even when development enables eager Celery tasks.
        analyze_video.apply_async(args=[str(job_id)], queue='video_analysis')
    except Exception:
        VideoAnalysisJob.objects.filter(pk=job_id, status='queued').update(
            status='failed', error='分析任务未能送达队列，请启动 Celery 后重试。')


def create_analysis(user, project_id, upload, provider_id, request_id, *, transcribe=False, normalize_characters=False):
    from apps.models.models import ModelProvider
    identity = request_uuid(request_id)
    if type(transcribe) is not bool:
        raise ValidationError('transcribe 必须是布尔值。')
    if type(normalize_characters) is not bool:
        raise ValidationError('normalize_characters 必须是布尔值。')
    if upload is None or not 0 < upload.size <= settings.VIDEO_ANALYSIS_MAX_BYTES:
        raise ValidationError('请上传不超过 500 MB 的视频。')
    extension = Path(upload.name).suffix.lower()
    if extension not in {'.mp4', '.mov', '.mkv', '.webm'}:
        raise ValidationError('支持 MP4、MOV、MKV 和 WebM 视频。')
    provider = get_object_or_404(ModelProvider, pk=request_uuid(provider_id, 'provider_id'), provider_type='llm', is_active=True)
    if not supports(provider, 'image_understanding', 'multi_image_understanding'):
        raise ValidationError('请选择带有“图片理解”和“多图理解”能力标签的模型。')
    # A temporary private directory is published only after the DB job is created.
    directory = media.root() / ('upload-' + uuid.uuid4().hex)
    directory.mkdir(parents=True, exist_ok=False)
    digest, size = hashlib.sha256(), 0
    try:
        temporary = directory / ('source' + extension)
        with temporary.open('wb') as handle:
            for chunk in upload.chunks():
                size += len(chunk)
                if size > settings.VIDEO_ANALYSIS_MAX_BYTES:
                    raise ValidationError('视频超过大小限制。')
                digest.update(chunk)
                handle.write(chunk)
        with transaction.atomic():
            project = owned_project(user, project_id)
            previous = VideoAnalysisJob.objects.filter(project=project, request_id=identity).first()
            if previous:
                if (previous.source_hash != digest.hexdigest() or previous.provider_id != provider.pk
                        or previous.source_extension != extension or bool(previous.options.get('transcribe')) != transcribe
                        or bool(previous.options.get('normalize_characters')) != normalize_characters):
                    raise StateConflict('request_id 已用于其他视频或模型。')
                return previous
            from datetime import timedelta
            job = VideoAnalysisJob.objects.create(project=project, provider=provider, request_id=identity,
                source_name=Path(upload.name).name[:255], source_hash=digest.hexdigest(),
                source_extension=extension, source_size=size,
                options={'transcribe': transcribe, 'normalize_characters': normalize_characters},
                lease_until=timezone.now() + timedelta(minutes=30))
            destination = media.root() / str(job.pk)
            directory.rename(destination)
            transaction.on_commit(lambda: dispatch(job.pk))
        job.refresh_from_db()
        return job
    finally:
        if directory.exists():
            shutil.rmtree(directory)


EDITABLE_FIELDS = {'id', 'selected', 'scene_description', 'narration_text', 'image_prompt', 'duration_seconds'}


def validate_document(job, document):
    if not isinstance(document, dict) or set(document) != {'shots'} or not isinstance(document['shots'], list):
        raise ValidationError('候选状态需要 shots 列表。')
    source = {shot['id']: shot for shot in job.shots}
    rows = document['shots']
    if len(rows) != len(source):
        raise ValidationError('候选必须保留全部镜头 ID，使用 selected 选择要导入的镜头。')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != EDITABLE_FIELDS:
            raise ValidationError('候选包含未知字段或缺少字段。')
        if not isinstance(row['id'], str) or row['id'] not in source or row['id'] in seen:
            raise ValidationError('镜头 ID 无效或重复。')
        seen.add(row['id'])
        if type(row['selected']) is not bool:
            raise ValidationError('selected 必须是布尔值。')
        for key in ('scene_description', 'narration_text', 'image_prompt'):
            if not isinstance(row[key], str) or len(row[key]) > 20000:
                raise ValidationError('分镜文本必须是最多 20000 字的字符串。')
        duration = row['duration_seconds']
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0.1 <= duration <= 86400:
            raise ValidationError('计划时长必须为 0.1～86400 秒。')
        if row['selected'] and (not row['scene_description'].strip() or not row['image_prompt'].strip()):
            raise ValidationError('选中的镜头必须填写画面描述和图片提示词。')
    fingerprint(document)
    return document


def update_candidate(user, project_id, job_id, payload):
    with transaction.atomic():
        owned_project(user, project_id)
        job = owned_job(user, project_id, job_id, lock=True)
        identity = request_uuid(payload.get('request_id'))
        digest = fingerprint(payload)
        previous = VideoCandidateReceipt.objects.filter(job=job, request_id=identity).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('request_id 已用于其他候选内容。')
            return previous.result
        if job.status not in ('completed', 'partial'):
            raise ValidationError('请等待分析结束再编辑候选。')
        if payload.get('schema_version') != 1 or type(payload.get('schema_version')) is not int:
            raise ValidationError('不支持的候选版本。')
        if payload.get('base_revision') != revision(job):
            raise StateConflict('分析候选已变化，请重新读取并核对，保留本地草稿。')
        job.candidate = copy.deepcopy(validate_document(job, payload.get('document')))
        job.save(update_fields=['candidate', 'updated_at'])
        result = serialize(job)
        VideoCandidateReceipt.objects.create(job=job, request_id=identity, fingerprint=digest, result=result)
        return result


def retry_analysis(user, project_id, job_id, payload):
    with transaction.atomic():
        owned_project(user, project_id)
        job = owned_job(user, project_id, job_id, lock=True)
        if job.status in ('running', 'queued') and (job.lease_until is None or job.lease_until > timezone.now()):
            raise StateConflict('任务仍在执行或等待队列。')
        if payload.get('base_revision') != revision(job):
            raise StateConflict('分析结果已变化，请重新读取。')
        if job.candidate and job.status == 'completed':
            raise ValidationError('分析已完成，无需重试。')
        target = payload.get('shot_id')
        if target:
            shot = next((s for s in job.shots if s['id'] == target and s['status'] == 'failed'), None)
            if not shot:
                raise ValidationError('只能重试失败的镜头。')
            shot['status'], shot['error'] = 'pending', ''
        else:
            for shot in job.shots:
                if shot['status'] == 'failed':
                    shot['status'], shot['error'] = 'pending', ''
        job.status, job.phase, job.error, job.run_token = 'queued', 'queued', '', None
        from datetime import timedelta
        job.lease_until = timezone.now() + timedelta(minutes=30)
        job.save()
        transaction.on_commit(lambda: dispatch(job.pk))
        return serialize(job)


def update_segmentation(user, project_id, job_id, payload):
    """Commit a complete segmentation state; inference requires a separate explicit retry command."""
    with transaction.atomic():
        owned_project(user, project_id)
        job = owned_job(user, project_id, job_id, lock=True)
        identity = request_uuid(payload.get('request_id'))
        digest = fingerprint({'surface': 'segmentation', 'payload': payload})
        previous = VideoCandidateReceipt.objects.filter(job=job, request_id=identity).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('request_id 已用于其他状态。')
            return previous.result
        if job.status not in ('completed', 'partial'):
            raise ValidationError('请等待分析结束再校正镜头边界。')
        if payload.get('base_revision') != revision(job):
            raise StateConflict('镜头列表已变化，请重新读取并核对。')
        if type(payload.get('schema_version')) is not int or payload['schema_version'] != 1:
            raise ValidationError('不支持的镜头状态版本。')
        document = payload.get('document')
        if not isinstance(document, dict) or set(document) != {'shots'}:
            raise ValidationError('需要完整的 shots 列表。')
        rows = document['shots']
        if not isinstance(rows, list) or not 1 <= len(rows) <= settings.VIDEO_ANALYSIS_MAX_SHOTS:
            raise ValidationError('镜头数量无效。')
        source = {s['id']: s for s in job.shots}
        imported = {str(x) for x in job.imported_shots.values_list('shot_id', flat=True)}
        seen, expected = set(), 0.0
        result_shots, candidates = [], []
        candidate_by_id = {r['id']: r for r in job.candidate.get('shots', [])}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'id', 'start_seconds', 'end_seconds'}:
                raise ValidationError('镜头边界只允许 id、start_seconds、end_seconds。')
            sid = str(request_uuid(row['id'], 'shot.id'))
            start, end = row['start_seconds'], row['end_seconds']
            if (sid != row['id'] or sid in seen or type(start) not in (int, float) or type(end) not in (int, float)
                    or not math.isfinite(start) or not math.isfinite(end) or abs(start - expected) > 1e-6
                    or end - start < 0.1 or end > job.facts['duration_seconds'] + 1e-6):
                raise ValidationError('镜头必须从 0 开始连续覆盖视频，不能重叠或留空，每镜至少 0.1 秒，ID 不得重复。')
            seen.add(sid)
            expected = end
            old = source.get(sid)
            unchanged = old is not None and old['start_seconds'] == start and old['end_seconds'] == end
            if sid in imported and not unchanged:
                raise ValidationError('已导入镜头的来源边界不可修改，请创建新的分析任务。')
            if unchanged:
                shot = old
                candidate = candidate_by_id[sid]
            else:
                shot = {**row, 'status': 'pending', 'frames': [], 'analysis': None, 'error': '',
                        'transcript_ids': [s['id'] for s in job.facts.get('transcription', {}).get('segments', [])
                            if s['start_seconds'] < end and s['end_seconds'] > start]}
                candidate = {'id': sid, 'selected': False, 'scene_description': '', 'image_prompt': '',
                             'narration_text': '\n'.join(s['text'] for s in job.facts.get('transcription', {}).get('segments', [])
                                 if start <= s['start_seconds'] < end), 'duration_seconds': end - start}
            result_shots.append(shot)
            candidates.append(candidate)
        if abs(expected - job.facts['duration_seconds']) > 1e-6 or not imported.issubset(seen):
            raise ValidationError('必须覆盖完整视频并保留已导入镜头。')
        job.shots, job.candidate = result_shots, {'shots': candidates}
        job.status = 'partial' if any(s['status'] != 'completed' for s in result_shots) else 'completed'
        job.phase = 'review'
        job.facts['segmentation_method'] = 'user_candidate'
        if job.characters:
            job.characters['reviewed'] = False
            for character in job.characters.get('characters', []):
                character['shot_ids'] = [sid for sid in character['shot_ids'] if sid in seen]
                character['confirmed'] = False
            job.characters['characters'] = [c for c in job.characters.get('characters', []) if c['shot_ids']]
        job.save(update_fields=['shots', 'candidate', 'status', 'phase', 'facts', 'characters', 'updated_at'])
        result = serialize(job)
        VideoCandidateReceipt.objects.create(job=job, request_id=identity, fingerprint=digest, result=result)
        return result


def import_candidate(user, project_id, job_id, payload):
    with transaction.atomic():
        project = owned_project(user, project_id)
        job = owned_job(user, project_id, job_id, lock=True)
        identity = request_uuid(payload.get('request_id'))
        digest = fingerprint({'job_id': str(job_id), 'payload': payload})
        previous = VideoImportReceipt.objects.filter(project=project, actor=user, request_id=identity).first()
        if previous:
            if previous.fingerprint != digest:
                raise StateConflict('request_id 已用于其他导入内容。')
            return previous.result
        if job.status not in ('completed', 'partial'):
            raise ValidationError('分析尚未结束。')
        media.verify_source(job)
        if payload.get('analysis_revision') != revision(job):
            raise StateConflict('候选已变化，请重新读取并核对。')
        if payload.get('schema_version') != 1 or type(payload.get('schema_version')) is not int:
            raise ValidationError('不支持的候选版本。')
        document = validate_document(job, payload.get('document'))
        selected = [r for r in document['shots'] if r['selected']]
        if not selected:
            raise ValidationError('请至少选择一个镜头。')
        imported = {str(x) for x in job.imported_shots.values_list('shot_id', flat=True)}
        if imported.intersection(row['id'] for row in selected):
            raise StateConflict('选中镜头已经导入，请取消选择；不确定提交结果时重试原请求。')
        state = read_storyboards(user, project_id)
        rows = state['document']['storyboards']
        next_sequence = max([r['sequence_number'] for r in rows] or [0]) + 1
        sources = {s['id']: s for s in job.shots}
        ids = []
        for index, row in enumerate(selected):
            sid = str(uuid.uuid5(job.pk, 'storyboard:' + row['id']))
            ids.append(sid)
            rows.append({'id': sid, 'sequence_number': next_sequence + index,
                         **{key: row[key] for key in ('scene_description', 'narration_text', 'image_prompt', 'duration_seconds')}})
        result = commit_storyboards(user, project_id, {
            'schema_version': 1, 'base_revision': payload.get('base_revision'),
            'request_id': 'video-import:' + str(identity), 'document': {'storyboards': rows},
        }, source='ui')
        for row, sid in zip(selected, ids):
            shot = sources[row['id']]
            VideoStoryboardSource.objects.create(storyboard_id=sid, job=job, shot_id=row['id'],
                source_hash=job.source_hash, start_seconds=shot['start_seconds'], end_seconds=shot['end_seconds'],
                evidence={'frames': shot['frames'], 'analysis': shot['analysis'], 'provider_id': str(job.provider_id),
                          'transcript_segments': [s for s in job.facts.get('transcription', {}).get('segments', [])
                              if s['id'] in shot.get('transcript_ids', [])],
                          'prompt_version': 1, 'analysis_revision': revision(job)})
        result = {'saved': True, 'revision': result['revision'], 'storyboard_ids': ids,
                  'message': '分镜已保存；尚未生成图片或视频。'}
        VideoImportReceipt.objects.create(project=project, actor=user, request_id=identity,
                                          fingerprint=digest, result=result)
        return result
