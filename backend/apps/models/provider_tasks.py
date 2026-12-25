"""Refresh supplier facts attached to a durable model call."""
import re

from django.db import transaction
from requests import RequestException
from rest_framework.exceptions import APIException, ValidationError

from core.ai_client.volcengine_image2video_client import VolcengineImage2VideoClient
from core.ai_client.metaso_image_client import MetasoImageClient

from .audit import sanitize, usage_values
from .models import ModelUsageLog
from .token_utils import create_ai_client_for_user

_TERMINAL = {
    'succeeded': 'succeeded', 'success': 'succeeded', 'completed': 'succeeded',
    'failed': 'failed', 'error': 'failed',
    'cancelled': 'cancelled', 'canceled': 'cancelled',
    'expired': 'expired',
}


class ProviderTaskUnavailable(APIException):
    status_code = 502
    default_detail = '供应商任务暂时无法查询，已保留上次记录。'


_EXECUTORS = {
    'image2video': VolcengineImage2VideoClient,
    'text2image': MetasoImageClient,
}


def can_refresh_provider_task(log):
    metadata = log.response_data.get('metadata') if isinstance(log.response_data, dict) else None
    if not isinstance(metadata, dict):
        return False
    task_id = metadata.get('task_id')
    provider = log.model_provider
    executor = _EXECUTORS.get(log.provider_type)
    return bool(
        isinstance(task_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,255}', task_id)
        and metadata.get('request_url') and provider and executor
        and provider.executor_class == f'{executor.__module__}.{executor.__name__}'
    )


def refresh_provider_task(log):
    if not can_refresh_provider_task(log):
        raise ValidationError('此调用没有可复查的供应商任务。')
    metadata = log.response_data['metadata']
    task_id = metadata['task_id']
    provider = log.model_provider
    client = create_ai_client_for_user(provider, user_id=log.user_id)
    if not isinstance(client, _EXECUTORS[log.provider_type]):
        raise ValidationError('供应商执行器已变化，无法复查原任务。')
    is_image = isinstance(client, MetasoImageClient)
    request_url = client.api_url.rstrip('/') if is_image else client._build_create_task_url()
    if metadata.get('request_url') != request_url:
        raise ValidationError('供应商接入地址已变化，无法复查原任务。')
    try:
        result = client.get_image_task(task_id, timeout=10) if is_image else client._get_volc_task(task_id, timeout=10)
    except (RequestException, ValueError) as exc:
        raise ProviderTaskUnavailable() from exc
    if not isinstance(result, dict) or any(
        field in result and result[field] != task_id for field in ('id', 'task_id')
    ):
        raise ProviderTaskUnavailable()
    state = result.get('status')
    if not isinstance(state, str) or not re.fullmatch(r'[a-zA-Z_-]{1,32}', state):
        raise ProviderTaskUnavailable()
    state = state.lower()
    state = _TERMINAL.get(state, state)

    with transaction.atomic():
        row = ModelUsageLog.objects.select_for_update().get(pk=log.pk)
        current = row.response_data.get('metadata') or {}
        if (row.model_provider_id != log.model_provider_id or row.user_id != log.user_id
                or current.get('task_id') != task_id
                or current.get('request_url') != metadata['request_url']):
            return row
        previous_terminal = _TERMINAL.get(str(current.get('provider_status')).lower())
        if previous_terminal and state != previous_terminal:
            return row
        refreshed = {**current, 'provider_status': state, 'provider_status_confirmed': state in _TERMINAL}
        if state in _TERMINAL:
            refreshed.pop('outcome_unknown', None)
        row.response_data = {**row.response_data, 'metadata': refreshed}
        fields = ['response_data']
        if state in _TERMINAL:
            usage, tokens, cost, unit = usage_values({'usage': result.get('usage') or {}})
            if usage:
                row.usage = {**row.usage, **sanitize(usage, provider.api_key)}
                row.tokens_used = max(row.tokens_used, tokens)
                fields += ['usage', 'tokens_used']
            if cost is not None:
                row.cost, row.cost_unit, row.cost_source = cost, unit, 'reported'
                fields += ['cost', 'cost_unit', 'cost_source']
        row.save(update_fields=fields)
        if is_image and state in _TERMINAL and (row.status in {'failed', 'running'} or state == 'succeeded'):
            from apps.projects.asset_preview import reconcile_preview

            reconcile_preview(row, state, result)
        return row
