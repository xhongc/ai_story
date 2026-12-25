import logging
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

from django.utils import timezone

from apps.workflows.state_service import fingerprint, json_snapshot

from .models import Project, ProjectAssetBindingChange, ProjectStage
from .serializers import ProjectStageSerializer

logger = logging.getLogger(__name__)


def pending_preview_receipts(call):
    if call.source != 'api' or call.stage_type != 'asset_extraction' or not call.project_id:
        return ProjectAssetBindingChange.objects.none()
    context = call.request_data.get('context') or {}
    try:
        request_id = UUID(str(context.get('request_id')))
    except ValueError:
        return ProjectAssetBindingChange.objects.none()
    return ProjectAssetBindingChange.objects.filter(
        project_id=call.project_id, request_id=request_id, result={},
    )


def schedule_preview_check(call):
    pending_preview_receipts(call).update(preview_check_at=timezone.now() + timedelta(minutes=5))


def reconcile_pending_previews():
    from rest_framework.exceptions import APIException

    from apps.models.models import ModelUsageLog
    from apps.models.provider_tasks import can_refresh_provider_task, refresh_provider_task

    now = timezone.now()
    pending = ProjectAssetBindingChange.objects.filter(preview_check_at__lte=now, result={})
    for receipt in list(pending.order_by('preview_check_at', 'pk')[:5]):
        next_check = now + timedelta(minutes=5)
        claimed = pending.filter(pk=receipt.pk).update(preview_check_at=next_check)
        if not claimed:
            continue
        claimed_receipt = ProjectAssetBindingChange.objects.filter(
            pk=receipt.pk, result={}, preview_check_at=next_check,
        )
        baseline = receipt.preview_context
        if not Project.objects.filter(
            pk=receipt.project_id, user_id=baseline.get('user_id'), user__is_active=True,
        ).exists():
            claimed_receipt.update(preview_check_at=None)
            continue
        call = ModelUsageLog.objects.select_related('model_provider').filter(
            project_id=receipt.project_id, source='api', stage_type='asset_extraction',
            status__in=('failed', 'running', 'success'), provider_type='text2image', user_id=baseline['user_id'],
            model_provider_id=baseline['provider_id'],
            request_data__context__request_id=str(receipt.request_id),
        ).order_by('-created_at', '-pk').first()
        if not call or not (call.response_data.get('metadata') or {}).get('task_id'):
            claimed_receipt.update(preview_check_at=None)
            continue
        if can_refresh_provider_task(call):
            try:
                refresh_provider_task(call)
            except APIException:
                logger.warning('Asset preview supplier refresh deferred for receipt %s', receipt.pk)


def extract_item(stage, temp_id):
    output = stage.output_data or {}
    items = output.get('items') or []
    for index, item in enumerate(items):
        if item.get('temp_id') == temp_id:
            return output, items, index, dict(item)
    return output, items, -1, None


def persist_item(stage, output, items, index, item):
    items[index] = item
    output['items'] = items
    output['updated_at'] = timezone.now().isoformat()
    stage.output_data = output
    stage.save(update_fields=['output_data'])


def save_preview(stage, target, image, prompt, provider):
    output, items, index, item = target
    preview = {
        **image, 'prompt': prompt, 'provider': provider,
        'created_at': timezone.now().isoformat(),
    }
    item.update(generated_image_preview=preview, generation_prompt=prompt)
    persist_item(stage, output, items, index, item)
    return {
        'message': '图片预览已生成', 'preview': preview, 'item': item,
        'stage': ProjectStageSerializer(stage).data,
    }


def reconcile_preview(call, state, supplier_task):
    pending = pending_preview_receipts(call)
    if not call.user_id or not pending.exists():
        return
    project = Project.objects.select_for_update().filter(pk=call.project_id).first()
    if project is None or project.user_id != call.user_id or not project.user.is_active:
        return
    if state != 'succeeded':
        pending.update(preview_check_at=None, result={
            'http_status': 400,
            'body': {'error': '供应商已确认图片生成未完成。', 'provider_status': state},
        })
        return

    content = supplier_task.get('content')
    url = content.get('url') if isinstance(content, dict) else None
    if not isinstance(url, str):
        return
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None:
            return
    except ValueError:
        return

    receipt = pending.first()
    baseline = receipt.preview_context if receipt else {}
    if (not baseline or baseline['user_id'] != str(call.user_id)
            or baseline['provider_id'] != str(call.model_provider_id)):
        return
    stage = ProjectStage.objects.select_for_update().filter(
        pk=baseline['stage_id'], project_id=call.project_id, stage_type='asset_extraction',
    ).first()
    receipt = pending.select_for_update().first()
    if receipt is None:
        return
    if stage is not None:
        completed_at = stage.completed_at.isoformat() if stage.completed_at else None
        target = extract_item(stage, baseline['temp_id'])
        if (completed_at == baseline['stage_completed_at'] and target[3] is not None
                and fingerprint(target[3]) == baseline['item_fingerprint']):
            receipt.result = json_snapshot(save_preview(stage, target, {'url': url}, baseline['prompt'], {
                'id': str(call.model_provider_id), 'name': call.provider_name, 'model_name': call.model_name,
            }))
            receipt.preview_check_at = None
            receipt.save(update_fields=['result', 'preview_check_at'])
            return
    receipt.result = {
        'http_status': 409,
        'body': {'error': '图片已生成，但抽取项或阶段已修改。请刷新后核对。', 'provider_status': state},
    }
    receipt.preview_check_at = None
    receipt.save(update_fields=['result', 'preview_check_at'])
