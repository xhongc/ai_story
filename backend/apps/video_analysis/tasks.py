import uuid
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import media
from .models import VideoAnalysisJob


def safe_error(exc):
    if isinstance(exc, ValidationError):
        return str(exc.detail)[:500]
    return '分析失败，请检查媒体依赖和模型配置后重试。'


def persist(job, token, **fields):
    """A superseded worker can never publish over a retry or a user candidate."""
    fields['updated_at'] = timezone.now()
    fields['lease_until'] = timezone.now() + timedelta(minutes=30)
    if not VideoAnalysisJob.objects.filter(pk=job.pk, run_token=token, status='running').update(**fields):
        raise RuntimeError('analysis_run_superseded')


@shared_task(soft_time_limit=1440, time_limit=1500, ignore_result=True)
def analyze_video(job_id):
    token = uuid.uuid4()
    with transaction.atomic():
        job = VideoAnalysisJob.objects.select_for_update().get(pk=job_id)
        if job.status != 'queued':
            return
        job.run_token, job.status = token, 'running'
        job.lease_until = timezone.now() + timedelta(minutes=30)
        job.save(update_fields=['run_token', 'status', 'lease_until', 'updated_at'])
    try:
        persist(job, token, phase='inspection')
        if not job.facts:
            job.facts = media.inspect(job)
            persist(job, token, facts=job.facts)
        else:
            media.verify_source(job)
        if job.options.get('transcribe') and job.facts.get('transcription', {}).get('status') == 'not_requested':
            persist(job, token, phase='transcription')
            job.facts['transcription'] = media.transcribe(job)
            persist(job, token, facts=job.facts)
        if not job.shots:
            persist(job, token, phase='detection')
            job.shots = media.detect_shots(job)
            persist(job, token, shots=job.shots)
        segments = job.facts.get('transcription', {}).get('segments', [])
        for shot in job.shots:
            shot['transcript_ids'] = [s['id'] for s in segments
                if s['start_seconds'] < shot['end_seconds'] and s['end_seconds'] > shot['start_seconds']]
        persist(job, token, phase='understanding')
        for shot in job.shots:
            if shot['status'] != 'pending':
                continue
            try:
                if not shot['frames']:
                    shot['frames'] = media.extract_frames(job, shot)
                persist(job, token, shots=job.shots)
                shot['analysis'] = media.analyze_shot(job, shot)
                shot['status'], shot['error'] = 'completed', ''
            except Exception as exc:
                shot['status'], shot['error'] = 'failed', safe_error(exc)
            persist(job, token, shots=job.shots)
        # Preserve all previously saved edits; only add newly successful defaults.
        existing = {r['id']: r for r in job.candidate.get('shots', [])}
        rows = []
        for shot in job.shots:
            analysis = shot['analysis'] or {}
            row = existing.get(shot['id'])
            if row is None:
                row = {'id': shot['id'], 'selected': shot['status'] == 'completed',
                       'scene_description': analysis.get('scene_description', ''),
                       'narration_text': '\n'.join(s['text'] for s in segments
                           if shot['start_seconds'] <= s['start_seconds'] < shot['end_seconds']),
                       'image_prompt': analysis.get('image_prompt', ''),
                       'duration_seconds': max(0.1, shot['end_seconds'] - shot['start_seconds'])}
            elif shot['status'] == 'completed' and not row['scene_description'] and not row['image_prompt']:
                row = {**row, 'scene_description': analysis.get('scene_description', ''),
                       'image_prompt': analysis.get('image_prompt', '')}
            rows.append(row)
        persist(job, token, phase='review', candidate={'shots': rows},
                status='partial' if any(s['status'] == 'failed' for s in job.shots) else 'completed', error='')
        if job.options.get('normalize_characters') and not job.characters:
            from . import creative, services
            job.refresh_from_db()
            creative.submit(job.project.user, job.project_id, job.pk, 'characters', {
                'request_id': str(uuid.uuid5(job.pk, 'auto-characters')), 'base_revision': services.revision(job),
            })
    except Exception as exc:
        VideoAnalysisJob.objects.filter(pk=job.pk, run_token=token, status='running').update(
            status='failed', error=safe_error(exc), updated_at=timezone.now())
