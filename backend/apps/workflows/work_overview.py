"""Bounded read-only overview shared by MCP and future authenticated UI adapters."""
from django.utils import timezone

from .models import WorkflowComposition, WorkflowGraphProposal, WorkflowNodeRun
from .state_service import owned_canvas, json_snapshot

ACTIVE = ('pending', 'queued', 'running', 'waiting_callback')
LIMIT = 20


def page(queryset, fields):
    rows = list(queryset.values(*fields)[:LIMIT + 1])
    return {'items': json_snapshot(rows[:LIMIT]), 'has_more': len(rows) > LIMIT, 'limit': LIMIT}


def read_work_overview(user, canvas_id):
    canvas = owned_canvas(user, canvas_id)
    composition = WorkflowComposition.objects.filter(canvas=canvas).values('revision', 'schema_version').first()
    tasks = WorkflowNodeRun.objects.filter(canvas=canvas)
    return {
        'schema_version': 1,
        'observed_at': timezone.now().isoformat(),
        'consistency': '各项为读取时观察值；编辑前须重新读取对应领域状态，不作为提交基础。',
        'project': {'id': str(canvas.project_id), 'name': canvas.project.name},
        'canvas': {'id': str(canvas.pk), 'name': canvas.name, 'revision': canvas.edit_revision},
        'composition': {'exists': composition is not None, **(composition or {})},
        'active_node_tasks': page(tasks.filter(status__in=ACTIVE).order_by('-created_at', '-pk'),
                                  ('id', 'node_id', 'status', 'created_at')),
        'blocked_node_tasks': page(tasks.filter(status='blocked').order_by('-created_at', '-pk'),
                                   ('id', 'node_id', 'status', 'created_at')),
        'pending_proposals': page(WorkflowGraphProposal.objects.filter(canvas=canvas, status='pending')
                                  .order_by('-created_at', '-pk'),
                                  ('id', 'surface', 'target_id', 'base_revision', 'created_at')),
        'coverage': {
            'included': ['canvas', 'composition_metadata', 'node_tasks', 'graph_proposals'],
            'not_inspected': ['storyboards', 'workspace_media', 'local_drafts', 'asset_availability',
                              'render_tasks', 'delivery'],
        },
        'read_tools': ['workflow.read_canvas_graph', 'workflow.read_composition',
                       'workflow.read_production_status'],
        'guidance': {'next_steps': [
            '概览不表示没有其他阻塞；未检查项不能视为正常。列表最多显示 20 项，has_more 表示有省略。',
            '活动节点任务可能阻止图编辑；待审批候选尚未应用。需要编辑时读取对应完整状态和实时版本。',
        ]},
    }
