from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from apps.models.capabilities import supports
from apps.projects.models import Project
from apps.projects.storyboard_state import read_storyboards
from . import media, services
from .models import VideoAnalysisJob


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def collection(request, project_id):
    project = get_object_or_404(Project, pk=project_id, user=request.user)
    if request.method == 'GET':
        return Response([{'id': str(j.pk), 'source_name': j.source_name, 'status': j.status,
                          'created_at': j.created_at.isoformat()}
                         for j in VideoAnalysisJob.objects.filter(project=project).order_by('-created_at')[:30]])
    transcribe = request.data.get('transcribe', 'false')
    if transcribe not in ('true', 'false'):
        raise ValidationError('transcribe 必须为 true 或 false。')
    normalize = request.data.get('normalize_characters', 'false')
    if normalize not in ('true', 'false'):
        raise ValidationError('normalize_characters 必须为 true 或 false。')
    job = services.create_analysis(request.user, project_id, request.FILES.get('file'),
                                   request.data.get('provider_id'), request.data.get('request_id'),
                                   transcribe=transcribe == 'true', normalize_characters=normalize == 'true')
    return Response(services.serialize(job), status=202)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def detail(request, project_id, job_id):
    job = services.owned_job(request.user, project_id, job_id)
    result = services.serialize(job)
    result['storyboard_revision'] = read_storyboards(request.user, project_id)['revision']
    result['contract'] = {'schema_version': 1, 'time_unit': 'seconds',
        'editable_candidate_fields': sorted(services.EDITABLE_FIELDS), 'rules': [
            'characters 是独立的完整可编辑角色状态：characters 列表及 reviewed 布尔；保存同样使用 base_revision 与 request_id。',
            '每个角色包含 id、name、description、replacement_description、shot_ids、confirmed、uncertainties。',
            '自动归一结果是未确认候选；整片复刻需要 reviewed=true 且每个角色 confirmed=true。',
            '镜头边界变化会取消角色确认；整片复刻任务是显式生成命令，不通过修改状态触发。',
            'candidate 是完整 shots 列表；保留全部 ID，用 selected 选择镜头。',
            'shots、facts 和 imported_shot_ids 是系统事实，不能通过候选修改。',
            '保存候选使用 base_revision；导入同时核对 analysis_revision 与 storyboard base_revision。',
            '保存及导入均需要 UUID request_id；结果不确定时重试原请求。',
            '导入只追加正式分镜，不触发媒体生成；源时长与计划时长分别保存。',
            'frames.seconds 是抽帧请求时间，非可变帧率视频的帧精确时间戳。',
        ]}
    return Response(result)


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def candidate(request, project_id, job_id):
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(services.update_candidate(request.user, project_id, job_id, request.data))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def retry(request, project_id, job_id):
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(services.retry_analysis(request.user, project_id, job_id, request.data), status=202)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def import_shots(request, project_id, job_id):
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(services.import_candidate(request.user, project_id, job_id, request.data))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def frame(request, project_id, job_id, shot_id, index):
    job = services.owned_job(request.user, project_id, job_id)
    shot = next((s for s in job.shots if s['id'] == str(shot_id)), None)
    if not shot or not 0 <= index < len(shot['frames']):
        raise ValidationError('关键帧不存在。')
    path = media.shot_directory(job, shot) / shot['frames'][index]['file']
    if not path.is_file():
        raise ValidationError('关键帧文件已不可用，请重试分析。')
    response = FileResponse(path.open('rb'), content_type='image/jpeg')
    response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def providers(request, project_id):
    from apps.models.models import ModelProvider
    get_object_or_404(Project, pk=project_id, user=request.user)
    rows = ModelProvider.objects.filter(provider_type='llm', is_active=True)
    return Response([{'id': str(p.pk), 'name': p.name, 'model_name': p.model_name}
                     for p in rows if supports(p, 'image_understanding', 'multi_image_understanding')])


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def preview(request, project_id, job_id, shot_id):
    job = services.owned_job(request.user, project_id, job_id)
    shot = next((s for s in job.shots if s['id'] == str(shot_id)), None)
    if not shot:
        raise ValidationError('镜头不存在。')
    path = media.preview(job, shot)
    response = FileResponse(path.open('rb'), content_type='video/mp4')
    response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def segmentation(request, project_id, job_id):
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(services.update_segmentation(request.user, project_id, job_id, request.data))


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def character_state(request, project_id, job_id):
    from . import characters
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(characters.save(request.user, project_id, job_id, request.data))


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def creative_runs(request, project_id, job_id):
    from . import creative
    job = services.owned_job(request.user, project_id, job_id)
    if request.method == 'GET':
        return Response([creative.present(r) for r in job.creative_runs.order_by('-created_at')[:30]])
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(creative.submit(request.user, project_id, job_id, request.data.get('kind'), request.data), status=202)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def creative_control(request, project_id, job_id, run_id):
    from . import creative
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(creative.control(request.user, project_id, job_id, run_id, request.data.get('action')))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def creative_media(request, project_id, job_id, run_id, filename):
    import re
    from . import creative, remake_media
    run = creative.owned_run(request.user, project_id, job_id, run_id)
    allowed = {e['file'] for e in run.progress.get('outputs', {}).values()}
    if run.status == 'completed' and run.progress.get('film'):
        allowed.add(run.progress['film']['file'])
    if filename not in allowed or not re.fullmatch(r'[a-zA-Z0-9-]+\.(png|mp4)', filename):
        raise ValidationError('产物尚未生成或不存在。')
    path = remake_media.directory(run) / filename
    if not path.is_file():
        raise ValidationError('产物文件不可访问。')
    response = FileResponse(path.open('rb'), content_type='image/png' if filename.endswith('.png') else 'video/mp4',
                            as_attachment=request.query_params.get('download') == '1', filename=filename)
    response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def remake_providers(request, project_id):
    from apps.models.models import ModelProvider
    from .creative import SILENT_VIDEO_EXECUTOR
    get_object_or_404(Project, pk=project_id, user=request.user)
    images, videos = [], []
    for p in ModelProvider.objects.filter(is_active=True, provider_type__in=['text2image', 'image2video']):
        config = p.extra_config if isinstance(p.extra_config, dict) else {}
        if p.provider_type == 'text2image' and supports(p, 'image_generation', 'reference_image_generation'):
            images.append({'id': str(p.pk), 'name': p.name})
        if p.provider_type == 'image2video' and supports(p, 'video_generation') and p.executor_class == SILENT_VIDEO_EXECUTOR:
            durations = config.get('supported_durations', [])
            videos.append({'id': str(p.pk), 'name': p.name,
                           'durations': [d for d in durations if type(d) is int and 1 <= d <= 30] if isinstance(durations, list) else []})
    return Response({'images': images, 'videos': videos})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def editor_targets(request, project_id):
    from .integration import editor_targets as targets
    get_object_or_404(Project, pk=project_id, user=request.user)
    return Response(targets(request.user, project_id))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def timeline(request, project_id, job_id, run_id):
    from .integration import adopt_timeline
    if not isinstance(request.data, dict):
        raise ValidationError('请求必须是对象。')
    return Response(adopt_timeline(request.user, project_id, job_id, run_id, request.data))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def character_assets(request, project_id):
    from apps.projects.asset_catalog import accessible_assets
    project = get_object_or_404(Project, pk=project_id, user=request.user)
    rows = accessible_assets(request.user).filter(project_bindings__project=project, variable_type='image').exclude(image_file='')
    return Response([{'id': str(a.pk), 'name': a.description or a.key, 'key': a.key} for a in rows])
