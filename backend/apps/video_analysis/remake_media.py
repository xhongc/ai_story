"""Materialize only outputs of the current authorized generation run."""
import base64
import ipaddress
import json
import math
import shutil
import socket
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from django.conf import settings
from rest_framework.exceptions import ValidationError

from . import media


def directory(run):
    path = media.root() / str(run.job_id) / 'creative' / str(run.pk)
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_uri(path):
    return 'data:image/png;base64,' + base64.b64encode(Path(path).read_bytes()).decode()


def fetch_output(url, destination, max_bytes):
    """User input never supplies output URLs. Local copies stay under storage roots."""
    if not isinstance(url, str):
        raise ValidationError('生成结果缺少媒体地址。')
    if url.startswith('data:image/'):
        data = base64.b64decode(url.split(',', 1)[1], validate=True)
        if len(data) > max_bytes:
            raise ValidationError('生成媒体超过大小限制。')
        destination.write_bytes(data)
        return
    parsed = urlparse(url)
    if not parsed.scheme:
        mapping = [('/api/v1/content/storage/image/', Path(settings.STORAGE_ROOT) / 'image'),
                   ('/api/v1/content/storage/video/', Path(settings.STORAGE_ROOT) / 'video'),
                   ('/storage/', Path(settings.STORAGE_ROOT))]
        for prefix, root in mapping:
            if parsed.path.startswith(prefix):
                path = (root / unquote(parsed.path[len(prefix):])).resolve()
                if not path.is_relative_to(root.resolve()) or path.stat().st_size > max_bytes:
                    raise ValidationError('生成媒体路径或大小无效。')
                shutil.copyfile(path, destination)
                return
        raise ValidationError('生成结果不是受支持的本地素材地址。')
    if parsed.scheme != 'https' or parsed.username or parsed.password or not parsed.hostname:
        raise ValidationError('生成媒体需要 HTTPS 地址。')
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(info[4][0]).is_global for info in addresses):
            raise ValueError()
    except (OSError, ValueError) as exc:
        raise ValidationError('生成媒体地址不可访问。') from exc
    with requests.get(url, stream=True, allow_redirects=False, timeout=(10, 60)) as response:
        if response.status_code != 200:
            raise ValidationError('生成媒体下载失败，原结果已保留，不自动重新生成。')
        size = 0
        with destination.open('wb') as handle:
            for chunk in response.iter_content(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise ValidationError('生成媒体超过大小限制。')
                handle.write(chunk)


def image_file(run, url, name):
    from PIL import Image
    root = directory(run)
    raw, output = root / (name + '.raw'), root / (name + '.png')
    fetch_output(url, raw, 20 * 1024 * 1024)
    try:
        with Image.open(raw) as image:
            if image.width * image.height > 20000000:
                raise ValidationError('生成图片分辨率超过限制。')
            image.convert('RGB').save(output, format='PNG')
    finally:
        raw.unlink(missing_ok=True)
    return output


def probe(path):
    data = json.loads(media.run([media.executable('ffprobe'), '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-show_format', '-show_streams', '-of', 'json', str(path)], timeout=30))
    video = next(s for s in data['streams'] if s['codec_type'] == 'video')
    duration = float(data['format']['duration'])
    if not math.isfinite(duration) or not 0 < duration <= 600:
        raise ValidationError('生成视频时长无效。')
    return {'duration': duration, 'width': int(video['width']), 'height': int(video['height']),
            'has_audio': any(s['codec_type'] == 'audio' for s in data['streams'])}


def video_file(run, url, name):
    path = directory(run) / (name + '.mp4')
    fetch_output(url, path, 200 * 1024 * 1024)
    facts = probe(path)
    if facts['has_audio']:
        raise ValidationError('视频模型返回了音轨，已停止成片；请核对供应商关闭音轨的配置。')
    return path, facts


def render(run, checkpoint):
    root = directory(run)
    portrait = run.snapshot['aspect_ratio'] == '9:16'
    width, height = (720, 1280) if portrait else (1280, 720)
    clips = []
    for index, row in enumerate(run.snapshot['storyboards']):
        checkpoint()
        entry = run.progress['outputs']['video:' + row['id']]
        source = root / entry['file']
        facts = probe(source)
        if facts['has_audio']:
            raise ValidationError('素材含意外音轨，无法静音复刻生成。')
        target = root / f'clip-{index:04d}.mp4'
        duration = row['duration_seconds']
        media.run([media.executable('ffmpeg'), '-nostdin', '-v', 'error', '-y', '-threads', '1',
            '-protocol_whitelist', 'file,pipe', '-i', str(source), '-an', '-sn', '-map', '0:v:0',
            '-vf', f'setpts={duration / facts["duration"]}*(PTS-STARTPTS),fps=25,'
                   f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
                   f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1',
            '-t', str(duration), '-c:v', 'libx264', '-preset', 'fast', '-pix_fmt', 'yuv420p',
            '-threads', '1', str(target)], timeout=240)
        clips.append(target)
    concat = root / 'concat.txt'
    concat.write_text('\n'.join("file '" + p.name + "'" for p in clips))
    temporary, output = root / 'rendering.mp4', root / 'film.mp4'
    media.run([media.executable('ffmpeg'), '-nostdin', '-v', 'error', '-y', '-protocol_whitelist', 'file,pipe',
        '-f', 'concat', '-safe', '1', '-i', str(concat), '-map', '0:v:0', '-an', '-c:v', 'copy',
        '-movflags', '+faststart', str(temporary)], timeout=180)
    facts = probe(temporary)
    expected = sum(r['duration_seconds'] for r in run.snapshot['storyboards'])
    if facts['has_audio'] or abs(facts['duration'] - expected) > max(0.2, len(clips) / 25 + 0.05):
        raise ValidationError('成片时长核验未通过。')
    if temporary.stat().st_size > 500 * 1024 * 1024:
        raise ValidationError('成片超过 500 MB。')
    checkpoint()
    temporary.replace(output)
    return {'file': output.name, 'duration_seconds': facts['duration'], 'width': facts['width'],
            'height': facts['height'], 'has_audio': False, 'retiming': '按计划时长调整每镜头播放速度'}
