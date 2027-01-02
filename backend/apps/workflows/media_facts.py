"""Bounded, local-only media inspection. Never follows a catalog URL."""
import json
import math
import os
import shutil
import subprocess
import wave
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from rest_framework.exceptions import ValidationError

from apps.agent.models import WorkspaceSession
from apps.agent.services import workspace
from .composition_service import composition_assets
from .state_service import owned_canvas
from .models import WorkflowMediaInspection


def inspection_result(row):
    return {'asset_id': row.asset_id, 'source_version': row.source_version, 'verified': True,
            'method': row.method, 'verified_at': row.verified_at.isoformat(), 'facts': row.facts}


def verified_asset_facts(canvas, assets):
    versions = {asset['id']: asset.get('source', {}).get('version') for asset in assets}
    return {row.asset_id: inspection_result(row) for row in canvas.media_inspections.filter(asset_id__in=versions)
            if versions[row.asset_id] == row.source_version}


def validate_verified_ranges(canvas, document):
    facts = verified_asset_facts(canvas, document['assets'])
    for clip in document['clips']:
        verified = facts.get(clip.get('assetId'))
        if verified and clip.get('out', 0) > verified['facts']['duration'] + 1e-6:
            raise ValidationError('裁剪范围超过服务端已核验的素材时长')


@contextmanager
def open_workspace_media(user, canvas_id, asset_id):
    canvas = owned_canvas(user, canvas_id)
    asset = next((a for a in composition_assets(canvas) if a['id'] == asset_id), None)
    source = asset.get('source', {}) if asset else {}
    if source.get('type') != 'workspace_file':
        raise ValidationError('当前仅核验授权工作区的本地媒体；远端 URL 不会被下载或探测')
    session = WorkspaceSession.objects.filter(pk=source['session_id'], user=user,
                                              project_id=canvas.project_id).first()
    if session is None:
        raise ValidationError('素材来源已不可访问，请重新关联')
    handle, revision = workspace.open_file(session, source['id'])
    with handle:
        if revision != source['version']:
            raise workspace.WorkspaceConflict('素材文件已变化，请重新关联当前版本')
        if os.fstat(handle.fileno()).st_size > 500 * 1024 * 1024:
            raise ValidationError('媒体核验仅支持不超过 500 MB 的本地文件')
        yield canvas, asset, handle, revision


def extract_workspace_frame(user, canvas_id, asset_id, seconds):
    with open_workspace_media(user, canvas_id, asset_id) as (_, asset, handle, revision):
        if asset['kind'] != 'video':
            raise ValidationError('当前素材没有可抽取的视频画面。')
        return extract_frame_handle(handle, revision, seconds)


def extract_frame_handle(handle, revision, seconds):
    from io import BytesIO
    from PIL import Image
    if type(seconds) not in (int, float) or not 0 <= seconds <= 600:
        raise ValidationError('抽帧时间必须在 0 到 600 秒之间。')
    executable = getattr(settings, 'MEDIA_FFMPEG_EXECUTABLE', '') or shutil.which('ffmpeg')
    if not executable:
        raise ValidationError('当前环境未配置视频抽帧工具。')
    try:
        result = subprocess.run([
            executable, '-nostdin', '-v', 'error', '-max_alloc', '33554432',
            '-protocol_whitelist', 'pipe', '-format_whitelist', 'mov,matroska,webm',
            '-threads', '1', '-i', f'pipe:{handle.fileno()}',
            '-ss', str(seconds), '-map', '0:v:0', '-frames:v', '1',
            '-vf', 'scale=w=min(960\\,iw):h=min(960\\,ih):force_original_aspect_ratio=decrease',
            '-threads', '1', '-f', 'image2pipe', '-c:v', 'png', 'pipe:1',
        ], pass_fds=(handle.fileno(),), capture_output=True, timeout=15, check=True)
        if not 0 < len(result.stdout) <= 4 * 1024 * 1024:
            raise ValueError('Invalid frame size')
        with Image.open(BytesIO(result.stdout), formats=['PNG']) as frame:
            if max(frame.size) > 960:
                raise ValueError('Invalid frame dimensions')
            frame.verify()
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError, Image.DecompressionBombError) as exc:
        raise ValidationError('抽帧失败或该时间点没有画面。') from exc
    if workspace.version(os.fstat(handle.fileno())) != revision:
        raise workspace.WorkspaceConflict('抽帧期间文件变化，请重新读取素材版本')
    return result.stdout, revision

def transcribe_workspace_media(user, canvas_id, asset_id):
    with open_workspace_media(user, canvas_id, asset_id) as (_, asset, handle, revision):
        ffmpeg = settings.MEDIA_FFMPEG_EXECUTABLE or shutil.which('ffmpeg')
        whisper = settings.MEDIA_WHISPER_EXECUTABLE
        model = settings.MEDIA_WHISPER_MODEL
        if not ffmpeg or not whisper or not model:
            raise ValidationError('当前环境未配置本地语音转录。')
        try:
            with TemporaryDirectory(prefix='workspace-transcript-') as directory:
                audio = Path(directory) / 'audio.wav'
                output = Path(directory) / 'transcript'
                subprocess.run([
                    ffmpeg, '-nostdin', '-v', 'error', '-max_alloc', '33554432',
                    '-protocol_whitelist', 'pipe',
                    '-format_whitelist', 'mov,matroska,webm,wav,mp3,ogg,flac',
                    '-i', f'pipe:{handle.fileno()}', '-map', '0:a:0', '-t', '60',
                    '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(audio),
                ], pass_fds=(handle.fileno(),), stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, check=True, timeout=20)
                subprocess.run([
                    whisper, '-m', model, '-f', str(audio), '-l', 'auto',
                    '-otxt', '-of', str(output),
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=120)
                with output.with_suffix('.txt').open('rb') as transcript:
                    data = transcript.read(65537)
                if len(data) > 65536:
                    raise ValueError('Transcript exceeds size limit')
                text = data.decode('utf-8').strip()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValidationError('语音转录失败、超时或素材没有可读取的音轨。') from exc
        if workspace.version(os.fstat(handle.fileno())) != revision:
            raise workspace.WorkspaceConflict('转录期间文件变化，请重新读取素材版本')
        return {'asset_id': asset['id'], 'source_version': revision, 'text': text,
                'method': 'whisper_cpp', 'max_input_seconds': 60}


def inspect_workspace_media(user, canvas_id, asset_id):
    with open_workspace_media(user, canvas_id, asset_id) as (canvas, asset, handle, revision):
        source = asset['source']
        previous = WorkflowMediaInspection.objects.filter(canvas=canvas, asset_id=asset_id,
                                                          source_version=revision).first()
        if previous:
            return inspection_result(previous)
        result = inspect_media_handle(handle, revision, source['id'], asset['kind'])
        if not result['verified']:
            return {'asset_id': asset_id, **result}
        method, facts = result['method'], result['facts']
        row, _ = WorkflowMediaInspection.objects.get_or_create(canvas=canvas, asset_id=asset_id,
            source_version=revision, defaults={'method': method, 'facts': facts})
        return inspection_result(row)


def inspect_media_handle(handle, revision, path, kind):
    if path.lower().endswith('.wav'):
        try:
            with wave.open(handle, 'rb') as audio:
                rate = audio.getframerate()
                expected = audio.getnframes() * audio.getnchannels() * audio.getsampwidth()
                actual = 0
                while True:
                    chunk = audio.readframes(16384)
                    if not chunk:
                        break
                    actual += len(chunk)
                if actual != expected:
                    raise wave.Error('truncated audio data')
                facts = {'duration': audio.getnframes() / rate, 'sample_rate': rate,
                         'channels': audio.getnchannels(), 'codec': 'pcm'}
            method = 'python_wave'
        except (wave.Error, EOFError, ZeroDivisionError) as exc:
            raise ValidationError('无法核验 WAV 媒体，请检查文件是否完整') from exc
    else:
        executable = getattr(settings, 'MEDIA_FFPROBE_EXECUTABLE', '') or shutil.which('ffprobe')
        if not executable:
            return {'source_version': revision, 'verified': False,
                    'reason': 'ffprobe_unavailable', 'facts': {}}
        try:
            completed = subprocess.run([
                executable, '-v', 'error', '-max_alloc', '16777216',
                '-probesize', '1048576', '-analyzeduration', '2000000',
                '-protocol_whitelist', 'pipe',
                '-format_whitelist', 'mov,matroska,webm,wav,mp3,ogg,flac',
                '-select_streams', 'v:0' if kind == 'video' else 'a:0',
                '-show_entries', 'format=duration:stream=codec_type,codec_name,width,height,duration',
                '-of', 'json', f'pipe:{handle.fileno()}',
            ], pass_fds=(handle.fileno(),), capture_output=True, timeout=10, check=True)
            if len(completed.stdout) > 65536:
                raise ValueError('probe response too large')
            output = json.loads(completed.stdout)
            stream = next((s for s in output.get('streams', []) if s.get('codec_type') == kind), {})
            if not stream:
                raise ValueError('Requested media stream is absent')
            duration = float(output.get('format', {}).get('duration') or stream.get('duration') or 0)
            facts = {'duration': duration}
            for key in ('width', 'height'):
                if type(stream.get(key)) is int and 0 < stream[key] <= 32768:
                    facts[key] = stream[key]
            if isinstance(stream.get('codec_name'), str):
                facts['codec'] = stream['codec_name'][:100]
            method = 'ffprobe_local_pipe'
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            raise ValidationError('本地媒体核验失败或超时；未修改素材或剪辑') from exc
    if not math.isfinite(facts['duration']) or not 0 < facts['duration'] <= 86400:
        raise ValidationError('媒体时长未知或超出支持范围')
    if workspace.version(os.fstat(handle.fileno())) != revision:
        raise workspace.WorkspaceConflict('核验期间文件变化，请重新读取素材版本')
    return {'verified': True, 'source_version': revision, 'method': method, 'facts': facts}
