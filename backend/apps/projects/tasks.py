"""
项目相关的Celery异步任务
职责: 执行耗时的AI生成任务，通过Redis Pub/Sub推送实时进度
遵循单一职责原则(SRP)
"""

import logging
from typing import Dict, Any
from celery.exceptions import TaskRevokedError
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.redis import RedisStreamPublisher
from core.services.jianying_draft_service import JianyingDraftGenerator
from apps.content.models import GeneratedImage, GeneratedVideo, Storyboard
from apps.content.processors.llm_stage import LLMStageProcessor
from apps.content.processors.asset_extraction_stage import AssetExtractionStageProcessor
from apps.content.processors.text2image_stage import Text2ImageStageProcessor
from apps.content.processors.multi_grid_image_stage import MultiGridImageStageProcessor
from apps.content.processors.image_edit_stage import ImageEditStageProcessor
from apps.content.processors.image2video_stage import Image2VideoStageProcessor
from apps.projects.models import Project, ProjectStage
from apps.projects.queue_service import complete_episode_task_by_celery_id
from apps.projects.task_registry import update_project_task_ids
from apps.projects.utils import get_project_stage_order, get_stage_template_states, is_stage_template_enabled
from config.celery_app import app

logger = logging.getLogger(__name__)


@app.task(ignore_result=True)
def recover_project_pauses():
    from apps.projects.pause_service import finish_project_pause

    pending = Project.objects.filter(pause_requested_at__isnull=False).values_list('pk', flat=True)
    for project_id in pending.iterator(chunk_size=100):
        try:
            finish_project_pause(project_id)
        except Exception:
            logger.exception('Could not recover project pause for %s', project_id)


def _claim_manual_retry(task, project_id, stage_name, user_id):
    token = (task.request.headers or {}).get('manual_stage_retry_at')
    if token is None:
        return True
    accepted_at = parse_datetime(token)
    return bool(accepted_at and ProjectStage.objects.filter(
        project_id=project_id, project__user_id=user_id, stage_type=stage_name,
        status='processing', started_at=accepted_at,
    ).update(started_at=timezone.now()))


def _skip_stage(stage: ProjectStage, message: str) -> None:
    """将阶段标记为跳过。"""
    now = timezone.now()
    stage.status = 'skipped'
    stage.started_at = now
    stage.completed_at = now
    stage.error_message = message
    stage.save(update_fields=['status', 'started_at', 'completed_at', 'error_message'])


def _unregister_project_task(project_id: str, task_id: str) -> None:
    update_project_task_ids(project_id, worker_finished=task_id)


def _get_missing_image_storyboard_ids(
    project: Project,
    storyboard_ids=None,
    force_regenerate: bool = False,
):
    """返回需要执行图片生成的分镜ID列表。"""
    storyboards_query = Storyboard.objects.filter(project=project).order_by('sequence_number')

    if storyboard_ids is not None:
        storyboards_query = storyboards_query.filter(id__in=storyboard_ids)

    if force_regenerate:
        return [str(storyboard.id) for storyboard in storyboards_query]

    completed_storyboard_ids = set(
        GeneratedImage.objects.filter(
            storyboard__project=project,
            status='completed'
        ).values_list('storyboard_id', flat=True).distinct()
    )

    return [str(storyboard.id) for storyboard in storyboards_query if storyboard.id not in completed_storyboard_ids]


def _is_image_generation_complete(project: Project) -> bool:
    """按实际图片产出判断文生图阶段是否真正完成。"""
    total_storyboards = Storyboard.objects.filter(project=project).count()
    if total_storyboards == 0:
        return False

    completed_storyboards = GeneratedImage.objects.filter(
        storyboard__project=project,
        status='completed'
    ).values('storyboard_id').distinct().count()

    return completed_storyboards >= total_storyboards


def _get_missing_video_storyboard_ids(
    project: Project,
    storyboard_ids=None,
    force_regenerate: bool = False,
):
    """返回需要执行视频生成的分镜ID列表。"""
    storyboards_query = Storyboard.objects.filter(project=project).order_by('sequence_number')

    if storyboard_ids is not None:
        storyboards_query = storyboards_query.filter(id__in=storyboard_ids)

    if force_regenerate:
        return [str(storyboard.id) for storyboard in storyboards_query]

    completed_storyboard_ids = set(
        GeneratedVideo.objects.filter(
            storyboard__project=project,
            status='completed'
        ).values_list('storyboard_id', flat=True).distinct()
    )

    return [str(storyboard.id) for storyboard in storyboards_query if storyboard.id not in completed_storyboard_ids]


def _mark_stage_paused(project_id: str, stage_name: str) -> None:
    ProjectStage.objects.filter(
        project_id=project_id,
        stage_type=stage_name,
        status='processing'
    ).update(
        status='pending',
        completed_at=None,
        error_message=''
    )


def _is_project_paused(project_id: str) -> bool:
    return Project.objects.filter(id=project_id, status='paused').exists()


@app.task(
    bind=True,
    max_retries=0,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=600,  # 10分钟软超时
    time_limit=900  # 15分钟硬超时
)
def execute_llm_stage(
    self,
    project_id: str,
    stage_name: str,
    input_data: Dict[str, Any],
    user_id: int
) -> Dict[str, Any]:
    """
    执行LLM阶段任务 (文案改写/分镜生成/运镜生成)

    Args:
        self: Celery任务实例
        project_id: 项目ID
        stage_name: 阶段名称 (rewrite/storyboard/camera_movement)
        input_data: 输入数据
        user_id: 用户ID

    Returns:
        Dict包含: success, task_id, channel, result
    """

    task_id = self.request.id
    if not _claim_manual_retry(self, project_id, stage_name, user_id):
        return {'success': False, 'skipped': True}
    channel = f"ai_story:project:{project_id}:stage:{stage_name}"

    logger.info(f"开始执行LLM阶段任务: {stage_name}, 项目: {project_id}, 任务ID: {task_id}")

    # 初始化Redis发布器
    publisher = RedisStreamPublisher(project_id, stage_name)

    try:
        # 获取项目和阶段
        project = Project.objects.get(id=project_id, user_id=user_id)
        stage = ProjectStage.objects.get(project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            message = f'{stage.get_stage_type_display()} 对应提示词模板未开启，已跳过该阶段'
            _skip_stage(stage, message)
            publisher.publish_stage_update(status='skipped', progress=100, message=message)
            publisher.publish_stage_completed({'stage_type': stage_name, 'status': 'skipped'})
            return {
                'success': True,
                'task_id': task_id,
                'channel': channel,
                'skipped': True,
                'message': message,
            }

        # 更新阶段状态
        stage.status = 'processing'
        stage.started_at = timezone.now()
        stage.save(update_fields=['status', 'started_at'])

        # 发布开始消息
        publisher.publish_stage_update(
            status='processing',
            progress=0,
            message=f'开始执行{stage.get_stage_type_display()}'
        )

        # 创建处理器
        processor = AssetExtractionStageProcessor() if stage_name == 'asset_extraction' else LLMStageProcessor(stage_type=stage_name)

        # 执行流式处理
        full_text = ""

        for chunk in processor.process_stream(
            project_id=project_id,
            input_data=input_data
        ):
            chunk_type = chunk.get('type')

            if chunk_type == 'token':
                # 发布token消息
                content = chunk.get('content', '')
                full_text = chunk.get('full_text', full_text)
                publisher.publish_token(content, full_text)

            elif chunk_type == 'camera_generated':
                # 单个运镜生成完成，通知前端刷新
                publisher.publish_item_completed(
                    item_type='camera',
                    sequence_number=chunk.get('sequence_number', 0),
                    metadata={'sequence_number': chunk.get('sequence_number', 0)}
                )

            elif chunk_type == 'stage_update':
                # 发布阶段更新
                publisher.publish_stage_update(
                    status=chunk.get('status', 'processing'),
                    progress=chunk.get('progress'),
                    message=chunk.get('message')
                )

            elif chunk_type == 'done':
                # 处理完成
                full_text = chunk.get('full_text', full_text)
                metadata = chunk.get('metadata', {})

                # 更新阶段状态
                ProjectStage.objects.filter(id=stage.id).update(
                    completed_at=timezone.now(),
                    status='completed'
                )
                # 发布完成消息
                publisher.publish_done(full_text, metadata)
                # 发布阶段完成消息 (通知前端刷新画布)
                publisher.publish_stage_completed(metadata)

            elif chunk_type == 'error':
                # 处理错误
                error_msg = chunk.get('error', '未知错误')
                raise Exception(error_msg)

        logger.info(f"LLM阶段任务完成: {stage_name}, 项目: {project_id}")

        return {
            'success': True,
            'task_id': task_id,
            'channel': channel,
            'result': full_text
        }

    except Project.DoesNotExist:
        error_msg = f'项目不存在: {project_id}'
        logger.error(error_msg)
        publisher.publish_error(error_msg)
        queue_final_status = 'failed'
        return {'success': False, 'error': error_msg}

    except ProjectStage.DoesNotExist:
        error_msg = f'阶段不存在: {stage_name}'
        logger.error(error_msg)
        publisher.publish_error(error_msg)
        queue_final_status = 'failed'
        return {'success': False, 'error': error_msg}

    except TaskRevokedError:
        logger.info(f"LLM阶段任务已撤销: {stage_name}, 项目: {project_id}, 任务ID: {task_id}")
        _mark_stage_paused(project_id, stage_name)
        return {'success': False, 'paused': True, 'error': '任务已暂停'}

    except Exception as e:
        if _is_project_paused(project_id):
            logger.info(f"LLM阶段任务因项目暂停中断: {stage_name}, 项目: {project_id}, 任务ID: {task_id}")
            _mark_stage_paused(project_id, stage_name)
            return {'success': False, 'paused': True, 'error': '任务已暂停'}

        error_msg = f'任务执行失败: {str(e)}'
        logger.exception(error_msg)

        # 更新阶段状态
        try:
            stage = ProjectStage.objects.get(
                project_id=project_id,
                stage_type=stage_name
            )
            ProjectStage.objects.filter(pk=stage.pk).update(
                status='failed', error_message=error_msg, retry_count=F('retry_count') + 1,
            )
        except Exception:
            logger.warning('更新失败状态时出错', exc_info=True)

        # 发布错误消息
        publisher.publish_error(error_msg, retry_count=self.request.retries)

        # 重试
        if not (self.request.headers or {}).get('manual_stage_retry_at') and self.request.retries < self.max_retries:
            logger.info(f"任务将在60秒后重试 (第{self.request.retries + 1}次)")
            raise self.retry(exc=e, countdown=60)

        return {'success': False, 'error': error_msg}

    finally:
        _unregister_project_task(project_id, task_id)
        publisher.close()


@app.task(
    bind=True,
    max_retries=0,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=600,
    time_limit=900
)
def execute_text2image_stage(
    self,
    project_id: str,
    storyboard_ids: list = None,
    force_regenerate: bool = False,
    user_id: int = None
) -> Dict[str, Any]:
    """
    执行文生图阶段任务

    Args:
        self: Celery任务实例
        project_id: 项目ID
        storyboard_ids: 分镜ID列表 (可选，为空则处理所有分镜)
        force_regenerate: 是否强制重生成已完成分镜
        user_id: 用户ID

    Returns:
        Dict包含: success, task_id, channel, result
    """
    task_id = self.request.id
    stage_name = 'image_generation'
    if not _claim_manual_retry(self, project_id, stage_name, user_id):
        return {'success': False, 'skipped': True}
    channel = f"ai_story:project:{project_id}:stage:{stage_name}"

    logger.info(f"开始执行文生图任务, 项目: {project_id}, 任务ID: {task_id}")

    publisher = RedisStreamPublisher(project_id, stage_name)

    try:
        # 获取项目和阶段
        project = Project.objects.get(id=project_id)
        stage = ProjectStage.objects.get(project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            message = '文生图提示词模板未开启，已跳过该阶段'
            _skip_stage(stage, message)
            publisher.publish_stage_update(status='skipped', progress=100, message=message)
            publisher.publish_stage_completed({'stage_type': stage_name, 'status': 'skipped'})
            return {
                'success': True,
                'task_id': task_id,
                'channel': channel,
                'skipped': True,
                'message': message,
            }

        pending_storyboard_ids = _get_missing_image_storyboard_ids(
            project,
            storyboard_ids,
            force_regenerate=force_regenerate,
        )

        # 更新阶段状态
        stage.status = 'processing'
        stage.started_at = timezone.now()
        stage.save(update_fields=['status', 'started_at'])

        # 发布开始消息
        publisher.publish_stage_update(
            status='processing',
            progress=0,
            message='开始生成图片'
        )

        # 创建处理器
        processor = Text2ImageStageProcessor()

        # 执行流式处理
        for chunk in processor.process_stream(
            project_id=project_id,
            storyboard_ids=pending_storyboard_ids if storyboard_ids is not None or force_regenerate else None,
            force_regenerate=force_regenerate,
        ):
            chunk_type = chunk.get('type')

            if chunk_type == 'progress':
                # 发布进度消息
                publisher.publish_progress(
                    current=chunk.get('current', 0),
                    total=chunk.get('total', 0),
                    item_name=chunk.get('item_name', ''),
                )

            elif chunk_type == 'image_generated':
                # 单个图片生成完成，通知前端刷新
                publisher.publish_item_completed(
                    item_type='image',
                    sequence_number=chunk.get('sequence_number', 0),
                    metadata={'sequence_number': chunk.get('sequence_number', 0)}
                )

            elif chunk_type == 'stage_update':
                # 发布阶段更新
                publisher.publish_stage_update(
                    status=chunk.get('status', 'processing'),
                    progress=chunk.get('progress'),
                    message=chunk.get('message')
                )

            elif chunk_type == 'done':
                # 处理完成
                result_data = chunk.get('data', {})
                stage_data = chunk.get('stage', {})
                stage_status = stage_data.get('status', 'completed')
                error_message = '' if stage_status == 'completed' else chunk.get('message', '文生图阶段未完成')

                # 更新阶段状态
                ProjectStage.objects.filter(id=stage.id).update(
                    status=stage_status,
                    output_data=result_data,
                    completed_at=timezone.now(),
                    error_message=error_message,
                )

                if stage_status == 'completed':
                    publisher.publish_done(metadata=result_data)
                    publisher.publish_stage_completed(result_data)
                else:
                    publisher.publish_stage_update(
                        status=stage_status,
                        progress=100,
                        message=error_message
                    )

            elif chunk_type == 'error':
                # 处理错误
                error_msg = chunk.get('error', '未知错误')
                raise Exception(error_msg)

        stage.refresh_from_db()

        if stage.status != 'completed':
            logger.warning(f"文生图任务未完全完成, 项目: {project_id}, 状态: {stage.status}")
            return {
                'success': False,
                'task_id': task_id,
                'channel': channel,
                'error': stage.error_message or '文生图阶段未完成'
            }

        logger.info(f"文生图任务完成, 项目: {project_id}")

        return {
            'success': True,
            'task_id': task_id,
            'channel': channel
        }

    except TaskRevokedError:
        logger.info(f"文生图任务已撤销, 项目: {project_id}, 任务ID: {task_id}")
        _mark_stage_paused(project_id, stage_name)
        return {'success': False, 'paused': True, 'error': '任务已暂停'}

    except Exception as e:
        if _is_project_paused(project_id):
            logger.info(f"文生图任务因项目暂停中断, 项目: {project_id}, 任务ID: {task_id}")
            _mark_stage_paused(project_id, stage_name)
            return {'success': False, 'paused': True, 'error': '任务已暂停'}

        error_msg = f'文生图任务失败: {str(e)}'
        logger.exception(error_msg)

        # 更新阶段状态
        try:
            stage = ProjectStage.objects.get(
                project_id=project_id,
                stage_type=stage_name
            )
            ProjectStage.objects.filter(pk=stage.pk).update(
                status='failed', error_message=error_msg, retry_count=F('retry_count') + 1,
            )
        except Exception:
            logger.warning('更新失败状态时出错', exc_info=True)

        # 发布错误消息
        publisher.publish_error(error_msg, retry_count=self.request.retries)

        # 重试
        if not (self.request.headers or {}).get('manual_stage_retry_at') and self.request.retries < self.max_retries:
            raise self.retry(exc=e, countdown=60)

        return {'success': False, 'error': error_msg}

    finally:
        _unregister_project_task(project_id, task_id)
        publisher.close()


@app.task(
    bind=True,
    max_retries=0,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=600,
    time_limit=900
)
def execute_multi_grid_image_stage(
    self,
    project_id: str,
    storyboard_ids: list = None,
    force_regenerate: bool = False,
    user_id: int = None,
    grid_rows: int = 2,
    grid_cols: int = 2,
    tile_gap: int = 0,
    outer_padding: int = 0,
) -> Dict[str, Any]:
    """执行多宫格图片阶段任务"""
    task_id = self.request.id
    stage_name = 'multi_grid_image'
    if not _claim_manual_retry(self, project_id, stage_name, user_id):
        return {'success': False, 'skipped': True}
    channel = f"ai_story:project:{project_id}:stage:{stage_name}"

    logger.info(f"开始执行多宫格图片任务, 项目: {project_id}, 任务ID: {task_id}")
    publisher = RedisStreamPublisher(project_id, stage_name)

    try:
        project = Project.objects.get(id=project_id)
        stage = ProjectStage.objects.get(project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            message = '多宫格图片提示词模板未开启，已跳过该阶段'
            _skip_stage(stage, message)
            publisher.publish_stage_update(status='skipped', progress=100, message=message)
            publisher.publish_stage_completed({'stage_type': stage_name, 'status': 'skipped'})
            return {
                'success': True,
                'task_id': task_id,
                'channel': channel,
                'skipped': True,
                'message': message,
            }

        stage.status = 'processing'
        stage.started_at = timezone.now()
        stage.save(update_fields=['status', 'started_at'])

        publisher.publish_stage_update(status='processing', progress=0, message='开始生成多宫格图片')
        processor = MultiGridImageStageProcessor()

        for chunk in processor.process_stream(
            project_id=project_id,
            storyboard_ids=storyboard_ids,
            force_regenerate=force_regenerate,
            grid_rows=grid_rows,
            grid_cols=grid_cols,
            tile_gap=tile_gap,
            outer_padding=outer_padding,
        ):
            chunk_type = chunk.get('type')
            if chunk_type == 'progress':
                publisher.publish_progress(
                    current=chunk.get('current', 0),
                    total=chunk.get('total', 0),
                    item_name='multi_grid_image',
                )
            elif chunk_type == 'multi_grid_generated':
                publisher.publish_item_completed(
                    item_type='multi_grid_image',
                    sequence_number=chunk.get('sequence_number', 0),
                    metadata={'sequence_number': chunk.get('sequence_number', 0)}
                )
            elif chunk_type == 'stage_update':
                publisher.publish_stage_update(
                    status=chunk.get('status', 'processing'),
                    progress=chunk.get('progress'),
                    message=chunk.get('message')
                )
            elif chunk_type == 'done':
                result_data = chunk.get('data', {})
                stage_data = chunk.get('stage', {})
                stage_status = stage_data.get('status', 'completed')
                error_message = '' if stage_status == 'completed' else chunk.get('message', '多宫格图片阶段未完成')
                ProjectStage.objects.filter(id=stage.id).update(
                    status=stage_status,
                    output_data=result_data,
                    completed_at=timezone.now(),
                    error_message=error_message,
                )
                if stage_status == 'completed':
                    publisher.publish_done(metadata=result_data)
                    publisher.publish_stage_completed(result_data)
                else:
                    publisher.publish_stage_update(status=stage_status, progress=100, message=error_message)
            elif chunk_type == 'error':
                raise Exception(chunk.get('error', '未知错误'))

        stage.refresh_from_db()
        if stage.status != 'completed':
            return {
                'success': False,
                'task_id': task_id,
                'channel': channel,
                'error': stage.error_message or '多宫格图片阶段未完成'
            }

        return {
            'success': True,
            'task_id': task_id,
            'channel': channel,
            'result': stage.output_data,
        }
    except TaskRevokedError:
        logger.info(f"多宫格图片任务已撤销, 项目: {project_id}, 任务ID: {task_id}")
        _mark_stage_paused(project_id, stage_name)
        return {'success': False, 'paused': True, 'error': '任务已暂停'}
    except Exception as e:
        if _is_project_paused(project_id):
            logger.info(f"多宫格图片任务因项目暂停中断, 项目: {project_id}, 任务ID: {task_id}")
            _mark_stage_paused(project_id, stage_name)
            return {'success': False, 'paused': True, 'error': '任务已暂停'}

        error_msg = f'多宫格图片任务失败: {str(e)}'
        logger.exception(error_msg)
        try:
            stage = ProjectStage.objects.get(project_id=project_id, stage_type=stage_name)
            ProjectStage.objects.filter(pk=stage.pk).update(
                status='failed', error_message=error_msg, retry_count=F('retry_count') + 1,
            )
        except Exception:
            logger.warning('更新失败状态时出错', exc_info=True)
        publisher.publish_error(error_msg, retry_count=self.request.retries)
        return {'success': False, 'error': error_msg}
    finally:
        _unregister_project_task(project_id, task_id)
        publisher.close()



@app.task(
    bind=True,
    max_retries=0,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=900,
    time_limit=1200
)
def execute_image_edit_stage(
    self,
    project_id: str,
    storyboard_ids: list = None,
    force_regenerate: bool = False,
    user_id: int = None,
    strength: float = 0.35,
    width: int = None,
    height: int = None,
) -> Dict[str, Any]:
    """执行图片编辑阶段任务"""
    task_id = self.request.id
    stage_name = 'image_edit'
    if not _claim_manual_retry(self, project_id, stage_name, user_id):
        return {'success': False, 'skipped': True}
    channel = f"ai_story:project:{project_id}:stage:{stage_name}"

    logger.info(f"开始执行图片编辑任务, 项目: {project_id}, 任务ID: {task_id}")
    publisher = RedisStreamPublisher(project_id, stage_name)

    try:
        project = Project.objects.get(id=project_id)
        stage = ProjectStage.objects.get(project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            message = '图片编辑提示词模板未开启，已跳过该阶段'
            _skip_stage(stage, message)
            publisher.publish_stage_update(status='skipped', progress=100, message=message)
            publisher.publish_stage_completed({'stage_type': stage_name, 'status': 'skipped'})
            return {
                'success': True,
                'task_id': task_id,
                'channel': channel,
                'skipped': True,
                'message': message,
            }

        stage.status = 'processing'
        stage.started_at = timezone.now()
        stage.save(update_fields=['status', 'started_at'])

        publisher.publish_stage_update(status='processing', progress=0, message='开始执行图片编辑')
        processor = ImageEditStageProcessor()

        for chunk in processor.process_stream(
            project_id=project_id,
            storyboard_ids=storyboard_ids,
            force_regenerate=force_regenerate,
            strength=strength,
            width=width,
            height=height,
        ):
            chunk_type = chunk.get('type')
            if chunk_type == 'progress':
                publisher.publish_progress(
                    current=chunk.get('current', 0),
                    total=chunk.get('total', 0),
                    item_name='image_edit',
                )
            elif chunk_type == 'image_edited':
                publisher.publish_item_completed(
                    item_type='image_edit',
                    sequence_number=chunk.get('sequence_number', 0),
                    metadata={
                        'sequence_number': chunk.get('sequence_number', 0),
                        'tile_index': chunk.get('tile_index'),
                        'edited_image_id': chunk.get('edited_image_id'),
                    }
                )
            elif chunk_type == 'stage_update':
                publisher.publish_stage_update(
                    status=chunk.get('status', 'processing'),
                    progress=chunk.get('progress'),
                    message=chunk.get('message')
                )
            elif chunk_type == 'done':
                result_data = chunk.get('data', {})
                stage_data = chunk.get('stage', {})
                stage_status = stage_data.get('status', 'completed')
                error_message = '' if stage_status == 'completed' else chunk.get('message', '图片编辑阶段未完成')
                ProjectStage.objects.filter(id=stage.id).update(
                    status=stage_status,
                    output_data=result_data,
                    completed_at=timezone.now(),
                    error_message=error_message,
                )
                if stage_status == 'completed':
                    publisher.publish_done(metadata=result_data)
                    publisher.publish_stage_completed(result_data)
                else:
                    publisher.publish_stage_update(status=stage_status, progress=100, message=error_message)
            elif chunk_type == 'error':
                raise Exception(chunk.get('error', '未知错误'))

        stage.refresh_from_db()
        if stage.status != 'completed':
            return {
                'success': False,
                'task_id': task_id,
                'channel': channel,
                'error': stage.error_message or '图片编辑阶段未完成'
            }

        return {
            'success': True,
            'task_id': task_id,
            'channel': channel,
            'result': stage.output_data,
        }
    except TaskRevokedError:
        logger.info(f"图片编辑任务已撤销, 项目: {project_id}, 任务ID: {task_id}")
        _mark_stage_paused(project_id, stage_name)
        return {'success': False, 'paused': True, 'error': '任务已暂停'}
    except Exception as e:
        if _is_project_paused(project_id):
            logger.info(f"图片编辑任务因项目暂停中断, 项目: {project_id}, 任务ID: {task_id}")
            _mark_stage_paused(project_id, stage_name)
            return {'success': False, 'paused': True, 'error': '任务已暂停'}

        error_msg = f'图片编辑任务失败: {str(e)}'
        logger.exception(error_msg)
        try:
            stage = ProjectStage.objects.get(project_id=project_id, stage_type=stage_name)
            ProjectStage.objects.filter(pk=stage.pk).update(
                status='failed', error_message=error_msg, retry_count=F('retry_count') + 1,
            )
        except Exception:
            logger.warning('更新失败状态时出错', exc_info=True)
        publisher.publish_error(error_msg, retry_count=self.request.retries)
        return {'success': False, 'error': error_msg}
    finally:
        _unregister_project_task(project_id, task_id)
        publisher.close()


@app.task(
    bind=True,
    max_retries=0,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=1200,  # 20分钟软超时 (视频生成较慢)
    time_limit=1500  # 25分钟硬超时
)
def execute_image2video_stage(
    self,
    project_id: str,
    storyboard_ids: list = None,
    force_regenerate: bool = False,
    user_id: int = None
) -> Dict[str, Any]:
    """
    执行图生视频阶段任务

    Args:
        self: Celery任务实例
        project_id: 项目ID
        storyboard_ids: 分镜ID列表 (可选，为空则处理所有分镜)
        force_regenerate: 是否强制重生成已完成分镜视频
        user_id: 用户ID

    Returns:
        Dict包含: success, task_id, channel, result
    """
    task_id = self.request.id
    stage_name = 'video_generation'
    if not _claim_manual_retry(self, project_id, stage_name, user_id):
        return {'success': False, 'skipped': True}
    channel = f"ai_story:project:{project_id}:stage:{stage_name}"

    logger.info(f"开始执行图生视频任务, 项目: {project_id}, 任务ID: {task_id}")

    publisher = RedisStreamPublisher(project_id, stage_name)

    try:
        # 获取项目和阶段
        project = Project.objects.get(id=project_id)
        stage = ProjectStage.objects.get(project=project, stage_type=stage_name)

        if not is_stage_template_enabled(project, stage_name):
            message = '图生视频提示词模板未开启，已跳过该阶段'
            _skip_stage(stage, message)
            publisher.publish_stage_update(status='skipped', progress=100, message=message)
            publisher.publish_stage_completed({'stage_type': stage_name, 'status': 'skipped'})
            return {
                'success': True,
                'task_id': task_id,
                'channel': channel,
                'skipped': True,
                'message': message,
            }

        pending_storyboard_ids = _get_missing_video_storyboard_ids(
            project,
            storyboard_ids,
            force_regenerate=force_regenerate,
        )

        # 更新阶段状态
        stage.status = 'processing'
        stage.started_at = timezone.now()
        stage.save(update_fields=['status', 'started_at'])

        # 发布开始消息
        publisher.publish_stage_update(
            status='processing',
            progress=0,
            message='开始生成视频'
        )

        # 创建处理器
        processor = Image2VideoStageProcessor()

        # 执行流式处理
        for chunk in processor.process_stream(
            project_id=project_id,
            storyboard_ids=pending_storyboard_ids if storyboard_ids is not None or force_regenerate else None,
            force_regenerate=force_regenerate,
        ):
            chunk_type = chunk.get('type')

            if chunk_type == 'progress':
                # 发布进度消息
                publisher.publish_progress(
                    current=chunk.get('current', 0),
                    total=chunk.get('total', 0),
                    item_name=chunk.get('item_name', '')
                )

            elif chunk_type == 'video_generated':
                # 单个视频生成完成，通知前端刷新
                publisher.publish_item_completed(
                    item_type='video',
                    sequence_number=chunk.get('scene_number', 0),
                    metadata={'scene_number': chunk.get('scene_number', 0)}
                )

            elif chunk_type == 'stage_update':
                # 发布阶段更新
                publisher.publish_stage_update(
                    status=chunk.get('status', 'processing'),
                    progress=chunk.get('progress'),
                    message=chunk.get('message')
                )

            elif chunk_type == 'done':
                # 处理完成
                metadata = chunk.get('metadata', {})
                # 发布完成消息
                publisher.publish_done(metadata=metadata)
                # 发布阶段完成消息 (通知前端刷新画布)
                publisher.publish_stage_completed(metadata)

            elif chunk_type == 'error':
                # 处理错误
                error_msg = chunk.get('error', '未知错误')
                raise Exception(error_msg)

        logger.info(f"图生视频任务完成, 项目: {project_id}")

        return {
            'success': True,
            'task_id': task_id,
            'channel': channel
        }

    except TaskRevokedError:
        logger.info(f"图生视频任务已撤销, 项目: {project_id}, 任务ID: {task_id}")
        _mark_stage_paused(project_id, stage_name)
        return {'success': False, 'paused': True, 'error': '任务已暂停'}

    except Exception as e:
        if _is_project_paused(project_id):
            logger.info(f"图生视频任务因项目暂停中断, 项目: {project_id}, 任务ID: {task_id}")
            _mark_stage_paused(project_id, stage_name)
            return {'success': False, 'paused': True, 'error': '任务已暂停'}

        error_msg = f'图生视频任务失败: {str(e)}'
        logger.exception(error_msg)

        # 更新阶段状态
        try:
            stage = ProjectStage.objects.get(
                project_id=project_id,
                stage_type=stage_name
            )
            ProjectStage.objects.filter(pk=stage.pk).update(
                status='failed', error_message=error_msg, retry_count=F('retry_count') + 1,
            )
        except Exception:
            logger.warning('更新失败状态时出错', exc_info=True)

        # 发布错误消息
        publisher.publish_error(error_msg, retry_count=self.request.retries)

        # 重试
        if not (self.request.headers or {}).get('manual_stage_retry_at') and self.request.retries < self.max_retries:
            raise self.retry(exc=e, countdown=60)

        return {'success': False, 'error': error_msg}

    finally:
        _unregister_project_task(project_id, task_id)
        publisher.close()


@app.task(
    bind=True,
    max_retries=2,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=300,  # 5分钟软超时
    time_limit=600  # 10分钟硬超时
)
def generate_jianying_draft(
    self,
    project_id: str,
    user_id: int = None,
    background_music: str = None,
    **options
) -> Dict[str, Any]:
    """
    生成剪映草稿任务

    Args:
        self: Celery任务实例
        project_id: 项目ID
        user_id: 用户ID
        background_music: 背景音乐文件路径（可选）
        **options: 其他可选参数
            - draft_folder_path: 草稿保存路径
            - music_volume: 背景音乐音量
            - add_intro_animation: 是否添加入场动画
            等等...

    Returns:
        Dict包含: success, draft_path, error
    """
    task_id = self.request.id
    channel = f"ai_story:project:{project_id}:jianying_draft"

    logger.info(f"开始生成剪映草稿, 项目: {project_id}, 任务ID: {task_id}")


    try:
        # 获取项目
        project = Project.objects.get(id=project_id)
        storyboards = list(
            Storyboard.objects.filter(project=project).order_by('sequence_number')
        )

        if not storyboards:
            raise ValueError('没有找到分镜数据，无法生成剪映草稿')

        storyboard_ids = [storyboard.id for storyboard in storyboards]
        generated_videos = GeneratedVideo.objects.filter(
            storyboard_id__in=storyboard_ids,
            status='completed'
        ).select_related('storyboard').order_by('storyboard__sequence_number', '-created_at')

        videos_by_storyboard = {}
        for video in generated_videos:
            videos_by_storyboard.setdefault(video.storyboard_id, []).append(video)

        valid_scenes = []
        for storyboard in storyboards:
            storyboard_videos = videos_by_storyboard.get(storyboard.id, [])
            if not storyboard_videos:
                continue

            valid_scenes.append({
                'scene_number': storyboard.sequence_number,
                'video_urls': [video.video_url for video in storyboard_videos if video.video_url],
                'narration': storyboard.narration_text,
                'narration_text': storyboard.narration_text,
            })

        if not valid_scenes:
            raise ValueError('没有找到已生成的视频')

        logger.info(f"找到 {len(valid_scenes)} 个有效视频场景")


        # 创建剪映草稿生成器
        draft_folder_path = options.pop('draft_folder_path', None)
        generator = JianyingDraftGenerator(draft_folder_path=draft_folder_path)

        # 生成草稿
        draft_path = generator.generate_from_project_data(
            project_name=f"{project.name}_{project.id}",
            scenes=valid_scenes,
            background_music=background_music,
            **options
        )

        logger.info(f"剪映草稿生成成功: {draft_path}")

        # 更新项目的剪映草稿路径
        project.jianying_draft_path = draft_path
        project.save(update_fields=['jianying_draft_path'])


        return {
            'success': True,
            'task_id': task_id,
            'channel': channel,
            'draft_path': draft_path
        }

    except Project.DoesNotExist:
        error_msg = f'项目不存在: {project_id}'
        logger.error(error_msg)
        return {'success': False, 'error': error_msg}

    except ValueError as e:
        error_msg = str(e)
        logger.error(f'参数错误: {error_msg}')
        return {'success': False, 'error': error_msg}

    except Exception as e:
        error_msg = f'生成剪映草稿失败: {str(e)}'
        logger.exception(error_msg)

        # 发布错误消息

        # 重试
        if self.request.retries < self.max_retries:
            logger.info(f"任务将在60秒后重试 (第{self.request.retries + 1}次)")
            raise self.retry(exc=e, countdown=60)

        return {'success': False, 'error': error_msg}

    finally:
        pass


@app.task(
    bind=True,
    max_retries=0,
    default_retry_delay=60,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=3600,  # 60分钟软超时（完整流程较长）
    time_limit=4200  # 70分钟硬超时
)
def run_full_pipeline_task(
    self,
    project_id: str,
    user_id: int
) -> Dict[str, Any]:
    """
    运行完整工作流任务（智能跳过已完成阶段）

    Args:
        self: Celery任务实例
        project_id: 项目ID
        user_id: 用户ID

    Returns:
        Dict包含: success, completed_stages, skipped_stages, error
    """
    task_id = self.request.id
    channel = f"ai_story:project:{project_id}:pipeline"

    logger.info(f"开始运行完整工作流, 项目: {project_id}, 任务ID: {task_id}")

    # 初始化Redis发布器
    publisher = RedisStreamPublisher(project_id, 'pipeline')

    # 定义阶段顺序
    project = Project.objects.get(id=project_id, user_id=user_id)
    stage_order = get_project_stage_order(get_stage_template_states(project))

    completed_stages = []
    skipped_stages = []
    queue_final_status = 'failed'

    try:
        # 项目已提前获取并用于推导实际阶段顺序

        # 更新项目状态
        project.status = 'processing'
        project.save()

        # 发布开始消息
        publisher.publish_stage_update(
            status='processing',
            progress=0,
            message='开始执行完整工作流'
        )

        # 遍历所有阶段
        for index, stage_name in enumerate(stage_order):
            try:
                # 获取阶段
                stage = ProjectStage.objects.get(project=project, stage_type=stage_name)

                if not is_stage_template_enabled(project, stage_name):
                    message = f'阶段 {stage.get_stage_type_display()} 的提示词模板未开启，自动跳过'
                    logger.info(message)
                    _skip_stage(stage, message)
                    skipped_stages.append(stage_name)
                    publisher.publish_stage_update(
                        status='skipped',
                        progress=int((index + 1) / len(stage_order) * 100),
                        message=message
                    )
                    continue

                # 检查阶段是否已完成
                if stage.status == 'completed':
                    if stage_name == 'image_generation' and not _is_image_generation_complete(project):
                        logger.warning(f"阶段 {stage_name} 状态异常，检测到仍有未生成图片，自动继续补跑")
                        stage.status = 'failed'
                        stage.error_message = '检测到仍有分镜图片未生成完成，自动继续补跑'
                        stage.save(update_fields=['status', 'error_message'])
                    else:
                        logger.info(f"阶段 {stage_name} 已完成，跳过")
                        skipped_stages.append(stage_name)

                        # 发布跳过消息
                        publisher.publish_stage_update(
                            status='processing',
                            progress=int((index + 1) / len(stage_order) * 100),
                            message=f'阶段 {stage.get_stage_type_display()} 已完成，跳过'
                        )
                        continue

                # 执行阶段
                logger.info(f"开始执行阶段: {stage_name}")

                # 发布阶段开始消息
                publisher.publish_stage_update(
                    status='processing',
                    progress=int(index / len(stage_order) * 100),
                    message=f'开始执行阶段: {stage.get_stage_type_display()}'
                )

                # 根据阶段类型调用对应的任务
                if stage_name in ['rewrite', 'asset_extraction', 'storyboard', 'camera_movement']:
                    # LLM类阶段
                    input_data = stage.input_data or {}
                    result = execute_llm_stage(
                        project_id=project_id,
                        stage_name=stage_name,
                        input_data=input_data,
                        user_id=user_id
                    )

                elif stage_name == 'image_generation':
                    # 文生图阶段
                    result = execute_text2image_stage(
                        project_id=project_id,
                        storyboard_ids=None,  # 处理所有分镜
                        user_id=user_id
                    )

                elif stage_name == 'multi_grid_image':
                    result = execute_multi_grid_image_stage(
                        project_id=project_id,
                        storyboard_ids=None,
                        user_id=user_id,
                    )

                elif stage_name == 'image_edit':
                    result = execute_image_edit_stage(
                        project_id=project_id,
                        storyboard_ids=None,
                        user_id=user_id,
                    )

                elif stage_name == 'video_generation':
                    # 图生视频阶段
                    result = execute_image2video_stage(
                        project_id=project_id,
                        storyboard_ids=None,  # 处理所有分镜
                        user_id=user_id
                    )

                # 检查执行结果
                if result.get('paused'):
                    logger.info(f"阶段 {stage_name} 因项目暂停中断")
                    return {
                        'success': False,
                        'paused': True,
                        'task_id': task_id,
                        'channel': channel,
                        'completed_stages': completed_stages,
                        'skipped_stages': skipped_stages
                    }
                if result.get('success'):
                    completed_stages.append(stage_name)
                    logger.info(f"阶段 {stage_name} 执行成功")
                else:
                    error_msg = result.get('error', '未知错误')
                    raise Exception(f"阶段 {stage_name} 执行失败: {error_msg}")

            except ProjectStage.DoesNotExist:
                error_msg = f'阶段不存在: {stage_name}'
                logger.error(error_msg)
                raise Exception(error_msg)

        # 所有阶段完成
        project.status = 'completed'
        project.save()

        # 发布完成消息
        publisher.publish_done(
            metadata={
                'completed_stages': completed_stages,
                'skipped_stages': skipped_stages,
                'total_stages': len(stage_order)
            }
        )

        # 发布流程完成消息 (用于全阶段订阅的结束信号)
        publisher.publish_pipeline_done(
            metadata={
                'completed_stages': completed_stages,
                'skipped_stages': skipped_stages,
                'total_stages': len(stage_order)
            }
        )

        logger.info(f"完整工作流执行完成, 项目: {project_id}")
        queue_final_status = 'completed'

        return {
            'success': True,
            'task_id': task_id,
            'channel': channel,
            'completed_stages': completed_stages,
            'skipped_stages': skipped_stages
        }

    except Project.DoesNotExist:
        error_msg = f'项目不存在: {project_id}'
        logger.error(error_msg)
        publisher.publish_error(error_msg)
        queue_final_status = 'failed'
        return {'success': False, 'error': error_msg}

    except TaskRevokedError:
        logger.info(f"完整工作流任务已撤销, 项目: {project_id}, 任务ID: {task_id}")
        queue_final_status = 'cancelled'
        return {
            'success': False,
            'paused': True,
            'task_id': task_id,
            'channel': channel,
            'completed_stages': completed_stages,
            'skipped_stages': skipped_stages
        }

    except Exception as e:
        if _is_project_paused(project_id):
            logger.info(f"完整工作流因项目暂停结束, 项目: {project_id}, 任务ID: {task_id}")
            queue_final_status = 'cancelled'
            return {
                'success': False,
                'paused': True,
                'task_id': task_id,
                'channel': channel,
                'completed_stages': completed_stages,
                'skipped_stages': skipped_stages
            }

        error_msg = f'工作流执行失败: {str(e)}'
        logger.exception(error_msg)

        # 更新项目状态
        try:
            project = Project.objects.get(id=project_id)
            project.status = 'failed'
            project.save()
        except Exception:
            logger.warning('更新失败状态时出错', exc_info=True)

        # 发布错误消息
        publisher.publish_error(error_msg)

        # 发布流程错误消息 (用于全阶段订阅的结束信号)
        publisher.publish_pipeline_error(error_msg)
        queue_final_status = 'failed'

        return {'success': False, 'error': error_msg}

    finally:
        if task_id:
            complete_episode_task_by_celery_id(task_id, queue_final_status)
        _unregister_project_task(project_id, task_id)
        publisher.close()


@app.task(ignore_result=True, soft_time_limit=55, time_limit=60)
def reconcile_asset_previews():
    from .asset_preview import reconcile_pending_previews

    reconcile_pending_previews()
