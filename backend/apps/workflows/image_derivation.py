"""Versioned image batches and tile publication through the shared graph service."""
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from itertools import islice
import json
from uuid import NAMESPACE_URL, UUID, uuid5

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import BooleanField, Case, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from .execution_service import submit_execution, submit_selection
from .graph_state import document_for, save_graph_document
from .models import WorkflowCanvas, WorkflowExecutionRequest, WorkflowNodeDispatch, WorkflowNodeRun, WorkflowStateChange
from .node_capabilities import canonical_type
from .state_service import StateConflict, edit_transaction, fingerprint


def vacant_position(nodes, x, y, width, height):
    """Place new outputs without moving existing canvas objects."""
    for _ in range(len(nodes) + 1):
        collisions = [node for node in nodes
                      if node.get('node_type') != 'group'
                      and x < node['position_x'] + node['width'] + 32
                      and x + width + 32 > node['position_x']
                      and y < node['position_y'] + node['height'] + 32
                      and y + height + 32 > node['position_y']]
        if not collisions:
            return x, y
        y = max(node['position_y'] + node['height'] + 48 for node in collisions)
    return x, y


def agent_batch_approval_available(user_id, grant):
    from django.core.cache import cache
    from apps.agent.models import CanvasAgentRun
    from .state_auth import execution_grant_live, grant_key

    if cache.get(grant_key(user_id, grant['scope_key'])) != grant['run_id']:
        return False
    run = CanvasAgentRun.objects.filter(
        pk=grant['run_id'], user_id=user_id, scope_key=grant['scope_key'],
    ).first()
    if run and run.dismissed:
        return False
    if run and run.status == 'completed':
        return True
    return (not run or run.status == 'running') and execution_grant_live(user_id, grant)


def _reported_workflow_calls(user_id, project_id, run_ids):
    from apps.models.models import ModelUsageLog

    calls = defaultdict(list)
    for run_id, cost, unit, source, status, confirmed in ModelUsageLog.objects.filter(
        user_id=user_id, project_id=project_id, source='workflow',
        request_data__context__node_run_id__in=run_ids,
    ).annotate(provider_confirmed=Case(
        When(response_data__metadata__provider_status_confirmed=True, then=Value(True)),
        default=Value(False), output_field=BooleanField(),
    )).values_list('request_data__context__node_run_id', 'cost', 'cost_unit', 'cost_source', 'status',
                   'provider_confirmed'):
        calls[run_id].append((cost, unit, source, status != 'running' or confirmed))
    return calls


def workflow_execution_settlement(command, runs=None, calls_by_run=None):
    budget = command.payload.get('image_batch_budget') or command.payload.get('node_execution_budget')
    if not budget:
        return {}
    estimates = budget.get('run_estimates')
    budget = {key: value for key, value in budget.items() if key != 'run_estimates'}
    if runs is None:
        runs = list(command.canvas.node_runs.filter(pk__in=command.run_ids))
    if len(runs) != len(command.run_ids) or not runs:
        return {**budget, 'state': 'unknown'}
    if calls_by_run is None:
        calls_by_run = _reported_workflow_calls(command.actor_id, command.canvas.project_id, command.run_ids)
    estimate = Decimal(budget['amount']) / len(runs)
    amount = Decimal(0)
    active = unknown = billable = False
    for run in runs:
        run_estimate = Decimal(estimates.get(str(run.pk), '0')) if estimates is not None else estimate
        if not run_estimate:
            continue
        calls = calls_by_run.get(str(run.pk), [])
        if run.status == 'cancelled' and run.started_at is None and not calls:
            continue
        billable = True
        terminal = run.status in ('completed', 'failed', 'cancelled')
        reported = [cost for cost, unit, source, confirmed in calls
                    if cost is not None and unit == budget['unit'] and source == 'reported' and confirmed]
        if terminal and calls and len(reported) == len(calls):
            amount += sum(reported)
        else:
            amount += max(run_estimate, sum(reported))
            active |= not terminal
            unknown |= terminal
    state = 'released' if not billable else 'unknown' if unknown else 'reserved' if active else 'settled'
    if state == 'reserved' and amount == Decimal(budget['amount']):
        return budget
    return {**budget, 'state': state, 'amount': str(amount), 'reserved_amount': budget['amount']}


image_batch_settlement = workflow_execution_settlement


def _daily_settlements(canvas, commands):
    rows = iter(commands.order_by('pk').iterator(chunk_size=32))
    while batch := list(islice(rows, 32)):
        run_ids = {run_id for command in batch for run_id in command.run_ids}
        runs = {
            str(run.pk): run
            for run in canvas.node_runs.filter(pk__in=run_ids).only('canvas_id', 'status', 'started_at')
        }
        ids_by_actor = defaultdict(set)
        for command in batch:
            ids_by_actor[command.actor_id].update(command.run_ids)
        calls = {
            actor_id: _reported_workflow_calls(actor_id, canvas.project_id, ids)
            for actor_id, ids in ids_by_actor.items() if ids
        }
        for command in batch:
            yield workflow_execution_settlement(
                command, [runs[run_id] for run_id in command.run_ids if run_id in runs],
                calls.get(command.actor_id, {}),
            )


NODE_EXECUTION_APPROVAL_SALT = 'workflow-node-budget-v1'


def read_node_execution_approval(token, binding):
    expired = False
    try:
        try:
            approval = signing.loads(token, salt=NODE_EXECUTION_APPROVAL_SALT, max_age=300)
        except signing.SignatureExpired:
            approval = signing.loads(token, salt=NODE_EXECUTION_APPROVAL_SALT)
            expired = True
        if approval['binding'] != binding:
            raise signing.BadSignature
    except signing.BadSignature as exc:
        raise ValidationError('节点执行确认无效或请求已变化。') from exc
    return approval, expired


def reserve_node_execution_budget(canvas, runs, *, approval=None, binding=None):
    raw = settings.WORKFLOW_NODE_EXECUTION_BUDGET
    if not raw:
        if approval:
            raise ValidationError('节点执行报价已变化，请重新提交。')
        return None
    providers = [(str(run.pk), run.execution_context['provider']) for run in runs
                 if run.execution_context.get('provider') is not None]
    if not providers:
        if approval:
            raise ValidationError('节点执行报价已变化，请重新提交。')
        return None
    try:
        config = json.loads(raw)
        unit = config['unit']
        limit = Decimal(str(config['limit']))
        daily_limit = Decimal(str(config['daily_limit']))
        prices = {kind: Decimal(str(value)) for kind, value in config['per_provider_type'].items()}
        if (not isinstance(unit, str) or not unit.strip() or len(unit) > 20 or not prices
                or any(not value.is_finite() or not 0 < value <= 10**12
                       or value.as_tuple().exponent < -8
                       for value in (limit, daily_limit, *prices.values()))):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValidationError('节点执行预算配置无效，未提交任务。') from exc

    estimates = {}
    for run_id, provider in providers:
        price = prices.get(provider['provider_type'])
        if price is None:
            raise ValidationError('供应商类型缺少节点执行报价，未提交任务。')
        estimates[run_id] = str(price)
    amount = sum(Decimal(value) for value in estimates.values())
    quote = {
        'binding': binding, 'unit': unit, 'amount': str(amount),
        'execution': fingerprint([canvas.edit_revision, [
            [str(run.node_id), run.input_payload,
             {key: value for key, value in run.execution_context.items() if key != 'agent_grant'},
             estimates.get(str(run.pk))]
            for run in runs
        ]]),
    }
    if approval and approval != quote:
        raise ValidationError('节点执行报价或执行参数已变化，请重新提交。')
    used = Decimal(0)
    if amount <= limit:
        today = timezone.localdate()
        start = timezone.make_aware(datetime.combine(today, time.min))
        end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
        commands = canvas.execution_requests.filter(
            created_at__gte=start, created_at__lt=end, payload__node_execution_budget__isnull=False,
        ).select_related('canvas')
        for budget in _daily_settlements(canvas, commands):
            if budget['unit'] != unit:
                raise ValidationError('画布当天已有不同单位的节点执行预占，请先核对费用。')
            used += Decimal(budget['amount'])
    if not approval and (amount > limit or used + amount > daily_limit):
        detail = {
            'code': 'node_execution_budget_exceeded',
            'detail': '预计费用超过节点执行预算，未提交任务。',
            'budget': {'unit': unit, 'amount': str(amount), 'used': str(used),
                       'limit': str(limit if amount > limit else daily_limit)},
        }
        if binding:
            detail['budget_approval'] = signing.dumps(quote, salt=NODE_EXECUTION_APPROVAL_SALT)
            detail['request_id'] = binding[2]
        raise ValidationError(detail)
    return {'unit': unit, 'amount': str(amount), 'state': 'reserved', 'run_estimates': estimates}


def check_image_batch_budget(canvas, count, *, approved_quote=None):
    raw = settings.WORKFLOW_IMAGE_BATCH_BUDGET
    if not raw:
        if approved_quote is not None:
            raise ValidationError('图片批次报价已变化，请重新获取报价。')
        return
    try:
        config = json.loads(raw)
        unit = config['unit']
        limit, per_image = (Decimal(str(config[key])) for key in ('limit', 'per_image'))
        daily_limit = Decimal(str(config.get('daily_limit', limit)))
        if (not isinstance(unit, str) or not unit.strip() or len(unit) > 20
                or any(not value.is_finite() or not 0 < value <= 10**12
                       or value.as_tuple().exponent < -8 for value in (limit, per_image, daily_limit))):
            raise ValueError
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValidationError('图片批次预算配置无效，未提交任务。') from exc
    amount = count * per_image
    if approved_quote is not None and approved_quote != {'unit': unit, 'amount': str(amount)}:
        raise ValidationError('图片批次报价已变化，请重新获取报价。')
    if amount > limit and approved_quote != {'unit': unit, 'amount': str(amount)}:
        raise ValidationError({
            'detail': f'预计费用超过单批预算（{limit} {unit}），未提交任务。',
            'code': 'image_batch_budget_exceeded',
            'budget': {'scope': 'batch', 'unit': unit, 'amount': str(amount), 'limit': str(limit)},
        })
    if 'daily_limit' in config:
        today = timezone.localdate()
        start = timezone.make_aware(datetime.combine(today, time.min))
        end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
        requests = canvas.execution_requests.filter(created_at__gte=start, created_at__lt=end)
        total = Decimal(0)
        commands = requests.filter(payload__image_batch_budget__isnull=False)
        for budget in _daily_settlements(canvas, commands):
            if budget['unit'] != unit:
                raise ValidationError('画布当天已有不同单位的图片批次预占，请先核对费用。')
            total += Decimal(budget['amount'])
        if total + amount > daily_limit and approved_quote != {'unit': unit, 'amount': str(amount)}:
            raise ValidationError({
                'detail': f'预计费用超过画布每日图片批次预算（{daily_limit} {unit}），未提交任务。',
                'code': 'image_batch_budget_exceeded',
                'budget': {'scope': 'canvas_daily', 'unit': unit, 'amount': str(amount),
                           'limit': str(daily_limit), 'used': str(total)},
            })
    return {'unit': unit, 'amount': str(amount), 'state': 'reserved'}


@transaction.atomic
def retry_batch_image(user, canvas_id, run_id):
    if not user or not user.is_authenticated or not user.is_active:
        raise PermissionDenied('需要有效用户授权')
    canvas = get_object_or_404(
        WorkflowCanvas.objects.select_for_update(), pk=canvas_id,
        created_by=user, project__user=user,
    )
    failed = get_object_or_404(WorkflowNodeRun, pk=run_id, canvas=canvas)
    original_key = failed.execution_context.get('request_id', '')
    if not original_key.startswith(('image-batch:', 'image-retry:')):
        raise ValidationError('该任务不属于可重试的图片批次')
    original = get_object_or_404(canvas.execution_requests, actor=user, request_id=original_key)
    if original_key.startswith('image-batch:'):
        batch = canvas.state_changes.filter(
            actor=user, request_id=original_key.removeprefix('image-batch:'),
            result__execution_request_id=original_key, result__operation='batch',
        ).exists()
    else:
        batch = original_key == f"image-retry:{original.payload.get('retry_of')}"
    if not batch:
        raise ValidationError('找不到图片批次来源')
    if str(failed.pk) not in original.run_ids:
        raise ValidationError('任务不属于原批次回执')
    key = f'image-retry:{failed.pk}'
    previous = WorkflowExecutionRequest.objects.filter(canvas=canvas, actor=user, request_id=key).first()
    if previous:
        if previous.payload.get('retry_of') != str(failed.pk):
            raise StateConflict('重试请求标识已被占用')
        return get_object_or_404(canvas.node_runs, pk=previous.run_ids[0])
    if failed.status != 'failed' or not failed.node_id:
        raise StateConflict('仅可重试仍在画布上的失败任务')
    if not WorkflowNodeDispatch.objects.filter(node_run=failed, status='sent').exists():
        raise StateConflict('原任务投递状态未确认')
    if canvas.node_runs.filter(node_id=failed.node_id, sequence__gt=failed.sequence).exists():
        raise StateConflict('该节点已有更新的任务')
    provider = failed.execution_context.get('provider')
    if not provider:
        raise ValidationError('原任务缺少模型记录')
    budget = check_image_batch_budget(canvas, 1)
    runs, replayed = submit_selection(user, canvas.pk, {
        'request_id': key, 'base_revision': canvas.edit_revision,
        'nodes': [{'node_id': str(failed.node_id),
                   'input_payload': {**failed.input_payload, 'model': provider['id']},
                   'upstream_snapshot': failed.upstream_snapshot}],
    }, image_batch_budget=budget)
    retry_context = runs[0].execution_context
    if replayed or retry_context.get('provider') != provider:
        raise StateConflict('原模型配置已变化，请重新发起生成')
    if any(retry_context.get(field) != failed.execution_context.get(field)
           for field in ('node_config', 'upstream_nodes', 'node_schema')):
        raise StateConflict('节点配置或上游结果已变化，请重新发起生成')
    command = canvas.execution_requests.get(actor=user, request_id=key)
    command.payload = {**command.payload, 'retry_of': str(failed.pk)}
    command.save(update_fields=['payload'])
    return runs[0]


def _child(source, identity, title, x, y, config):
    return {
        **source, 'id': identity, 'node_key': 'derived:' + identity,
        'title': title, 'position_x': x, 'position_y': y,
        'config_data': {**config, 'type': 'image', 'label': title},
        'input_mapping': {}, 'output_schema': {}, 'is_enabled': True,
    }


IMAGE_BATCH_APPROVAL_SALT = 'workflow.image-batch-approval.v1'


def derive_images(user, canvas_id, payload, *, batch_grant=None, approval_quote=None, approval_expired=False):
    if not user or not user.is_authenticated or not user.is_active:
        raise PermissionDenied('需要有效用户授权')
    if not isinstance(payload, dict):
        raise ValidationError('请求必须是对象')
    mode = payload.get('operation')
    extra = {'count', 'input_payload', 'upstream_snapshot'} if mode == 'batch' else {'run_id'}
    if mode not in ('batch', 'tiles') or set(payload) - (
        {'operation', 'node_id', 'base_revision', 'request_id'} | extra
    ):
        raise ValidationError('图片派生参数无效')
    key = payload.get('request_id')
    if not isinstance(key, str) or not key.strip() or len(key) > 100:
        raise ValidationError('需要有效的 request_id')
    try:
        node_id = str(UUID(payload.get('node_id', '')))
        run_id = UUID(payload['run_id']) if mode == 'tiles' else None
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise ValidationError('节点或任务 ID 无效') from exc
    intent = payload
    if batch_grant:
        from .state_auth import execution_grant_live
        if (mode != 'batch' or node_id != batch_grant['node_id']
                or payload.get('count') != batch_grant['count']
                or payload.get('base_revision') != batch_grant['base_revision']
                or {'input_payload', 'upstream_snapshot'} & payload.keys()):
            raise PermissionDenied('批次参数超出本轮授权')
        intent = {**payload, 'agent_run_id': batch_grant['run_id']}
        key = 'agent-batch:' + fingerprint(batch_grant['run_id'])
    if run_id:
        key = 'image-tiles:' + str(run_id)
        intent = {'operation': mode, 'node_id': node_id, 'run_id': str(run_id)}

    with transaction.atomic():
        # Finish graph validation/history before creating active execution rows.
        with edit_transaction(
            canvas_id, actor=user, base_revision=payload.get('base_revision'),
            request_id=key, payload={'image_derivation': intent}, kind='graph',
        ) as (canvas, receipt):
            human_approved = batch_grant is not None and approval_quote is not None
            if human_approved and isinstance(receipt, WorkflowStateChange):
                return receipt.result
            if human_approved and not agent_batch_approval_available(user.pk, batch_grant):
                raise PermissionDenied('待审批的图片批次已失效')
            if batch_grant and not human_approved and not execution_grant_live(user.pk, batch_grant):
                raise PermissionDenied('图片批次授权已结束')
            if isinstance(receipt, WorkflowStateChange):
                return receipt.result
            if approval_expired:
                raise ValidationError('预算确认已过期，请重新获取报价。')
            if not canvas.state_revision_enforced or canvas.status == 'archived':
                raise ValidationError('当前画布无法提交派生节点')
            document = document_for(canvas)
            source = next((node for node in document['nodes'] if node['id'] == node_id), None)
            if not source or canonical_type(source['node_type']) != 'image_generation' or not source['is_enabled']:
                raise ValidationError('请选择当前画布中可用的图片节点')
            ids, specs = [], []
            x = source['position_x'] + source['width'] + 48
            y = source['position_y']
            step_x, step_y = source['width'] + 48, source['height'] + 36
            if mode == 'tiles':
                run = get_object_or_404(WorkflowNodeRun, pk=run_id, canvas=canvas,
                                        node_id=node_id, status='completed')
                if run.input_payload.get('operation') != 'grid_split':
                    raise ValidationError('任务不是已完成的宫格拆图')
                tiles = run.normalized_output.get('tiles') or []
                if not isinstance(tiles, list) or not tiles or len(tiles) > 256:
                    raise ValidationError('任务没有有效切片')
                positions = set()
                for tile in tiles:
                    if not isinstance(tile, dict):
                        raise ValidationError('切片记录无效')
                    row, col = tile.get('row_index'), tile.get('col_index')
                    url = tile.get('tile_image_url') or tile.get('image_url')
                    if (type(row) is not int or type(col) is not int or
                        not 0 <= row < 16 or not 0 <= col < 16 or
                        (row, col) in positions or not isinstance(url, str) or not url):
                        raise ValidationError('切片位置或地址无效')
                    positions.add((row, col))
                    identity = str(uuid5(NAMESPACE_URL, f'workflow-tile:{run.pk}:{row}:{col}'))
                    ids.append(identity)
                    document['nodes'].append(_child(
                        source, identity, f'切片 {row + 1}-{col + 1}', x + col * step_x,
                        y + row * step_y, {'imageUrl': url, 'sourceSplitRunId': str(run.pk)},
                    ))
            else:
                count = payload.get('count')
                inputs = batch_grant['inputs'] if batch_grant else payload.get('input_payload', {})
                if type(count) is not int or not 1 <= count <= 4 or not isinstance(inputs, dict) or inputs.get('operation'):
                    raise ValidationError('批量生成需要 1 到 4 张图片及有效生成参数')
                budget = check_image_batch_budget(canvas, count, approved_quote=approval_quote)
                for index in range(count):
                    identity = str(uuid5(NAMESPACE_URL, f'workflow-image-batch:{canvas.pk}:{key}:{index}'))
                    ids.append(identity)
                    config = {field: deepcopy(source['config_data'][field])
                              for field in ('prompt', 'model', 'aspectRatio', 'resolution', 'parentId', 'extent', 'style')
                              if field in source['config_data']}
                    config.update(generationMode='batch', batchIndex=index + 1,
                                  batchTotal=count, batchParentNodeId=node_id)
                    child_x, child_y = vacant_position(
                        document['nodes'], x + index % 2 * step_x,
                        y + index // 2 * step_y, source['width'], source['height'])
                    document['nodes'].append(_child(
                        source, identity, f'图片 {index + 1}', child_x, child_y, config,
                    ))
                    for edge in tuple(document['edges']):
                        if edge['target_node'] != node_id:
                            continue
                        edge_id = str(uuid5(UUID(identity), edge['id']))
                        document['edges'].append({**edge, 'id': edge_id,
                            'edge_key': 'derived:' + edge_id, 'target_node': identity})
                    specs.append({'node_id': identity, 'input_payload': {
                        **inputs, 'sample_count': 1, 'n': 1, 'scale': '1x', 'batch_index': index + 1,
                        'batch_total': count, 'batch_parent_node_id': node_id,
                    }, 'upstream_snapshot': payload.get('upstream_snapshot', {})})
                for child in document['nodes'][-count:]:
                    child['config_data']['batchNodeIds'] = ids
            save_graph_document(canvas, {'schema_version': 1, 'document': document})
            receipt['result'] = {'node_ids': ids, 'operation': mode, 'request_id': key,
                                 'execution_request_id': 'image-batch:' + key if specs else None}
        if specs:
            child_grant = None
            if batch_grant and not human_approved:
                child_grant = {field: batch_grant[field] for field in ('scope_key', 'run_id')}
                child_grant.update(node_types=dict.fromkeys(ids, 'image_generation'), max_runs=len(ids))
            runs, replayed = submit_execution(
                user, canvas_id, specs, kind='selection',
                request_id=receipt['result']['execution_request_id'],
                base_revision=receipt['result']['revision'], agent_grant=child_grant,
                origin_agent_run_id=batch_grant['run_id'] if human_approved else None,
                image_batch_budget=budget,
            )
            if replayed or (batch_grant and any(
                run.execution_context.get('provider') != batch_grant['provider']
                or fingerprint(run.execution_context['upstream_nodes']) != batch_grant['upstream_fingerprint']
                for run in runs
            )):
                raise StateConflict('批次任务或模型配置已变化，请重新授权')
        return receipt['result']
