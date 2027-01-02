"""Validate the browser's working context against the authenticated run scope."""
from uuid import UUID

from rest_framework.exceptions import NotFound, ValidationError
from django.shortcuts import get_object_or_404

from apps.workflows.draft_views import draft_snapshot
from apps.workflows.models import WorkflowComposition, WorkflowEditorDraft
from apps.workflows.state_service import StateConflict, owned_canvas


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except ValueError as exc:
        raise ValidationError('工作上下文的资源 ID 无效。') from exc


def _revision(value, current):
    if type(value) is not int or value < 0:
        raise ValidationError('工作上下文缺少有效的编辑版本。')
    if value != current:
        raise StateConflict({'code': 'working_context_conflict', 'current_revision': current,
                             'detail': '当前编辑版本已变化，请刷新并核对后重新发送。'})


def _browser(value):
    if not isinstance(value, dict):
        raise ValidationError('浏览器工作上下文必须是对象。')
    filters = value.get('filters', {})
    if (not isinstance(filters, dict) or set(filters) - {'query', 'asset_kind', 'node_kind'}
            or any(not isinstance(item, str) or len(item) > 200 for item in filters.values())):
        raise ValidationError('筛选条件无效。')
    dirty = value.get('has_local_changes', False)
    if type(dirty) is not bool:
        raise ValidationError('草稿状态无效。')
    return {'filters': filters, 'has_local_changes': dirty}


def _selection(browser):
    selected = browser.get('selection', [])
    if (not isinstance(selected, list) or len(selected) > 100
            or any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in selected)):
        raise ValidationError('工作上下文的选中对象无效。')
    return list(dict.fromkeys(selected))


def validate_working_context(payload):
    if not isinstance(payload, dict) or type(payload.get('schema_version')) is not int or payload['schema_version'] != 1:
        raise ValidationError('不支持的工作上下文版本。')


def canvas_working_context(user, scope_key, payload, model_id):
    validate_working_context(payload)
    canvas_id = _uuid(payload.get('canvas_id'))
    project_id = _uuid(payload.get('project_id'))
    if scope_key != f'linknow:studio_chat:{project_id}:{canvas_id}':
        raise NotFound('工作上下文和当前对话范围不一致。')
    canvas = owned_canvas(user, canvas_id)
    if str(canvas.project_id) != project_id:
        raise NotFound('工作上下文和当前对话范围不一致。')

    surface = payload.get('surface')
    raw_browser = payload.get('browser', {})
    browser = _browser(raw_browser)
    selected = _selection(raw_browser)
    references = payload.get('referenced_node_ids', [])
    if not isinstance(references, list) or len(references) > 100:
        raise ValidationError('工作上下文的节点引用无效。')
    references = list(dict.fromkeys(_uuid(item) for item in references))
    context = {'schema_version': 1, 'lifecycle': 'run', 'surface': surface,
               'canvas_id': canvas_id, 'project_id': project_id,
               'assistant_model': model_id, 'browser': browser, 'referenced_node_ids': references}
    if surface == 'composition':
        composition = WorkflowComposition.objects.filter(canvas=canvas).first()
        if not composition:
            raise NotFound('当前画布没有已保存的剪辑。')
        _revision(payload.get('revision'), composition.revision)
        if references and canvas.nodes.filter(pk__in=references).count() != len(references):
            raise NotFound('工作上下文的目标或引用节点不在当前画布。')
        clips = {clip['id']: clip for clip in composition.document.get('clips', [])}
        position = raw_browser.get('playhead_seconds')
        if position is not None and (type(position) not in (int, float) or not 0 <= position <= 864000):
            raise ValidationError('播放位置无效。')
        browser['playhead_seconds'] = position
        browser['selection'] = [item for item in selected if item in clips]
        if len(browser['selection']) == 1:
            clip = clips[browser['selection'][0]]
            if 'out' in clip:
                browser['selection_range_seconds'] = [clip['start'], clip['start'] + clip['out'] - clip['in']]
        context['revision'] = composition.revision
        _attach_draft(context, payload, canvas)
        return context

    if surface not in ('canvas', 'director'):
        raise ValidationError('工作上下文的编辑器类型无效。')
    _revision(payload.get('revision'), canvas.edit_revision)
    target = [_uuid(payload.get('director_node_id'))] if surface == 'director' else []
    node_selection = [] if target else [_uuid(item) for item in selected]
    nodes = {str(node.id): node for node in canvas.nodes.filter(pk__in=node_selection + references + target)}
    if any(item not in nodes for item in references + target) or (target and nodes[target[0]].node_type != 'director'):
        raise NotFound('工作上下文的目标或引用节点不在当前画布。')
    browser['selection'] = [item for item in node_selection if item in nodes]
    context['revision'] = canvas.edit_revision
    if target:
        scene = nodes[target[0]].config_data.get('directorScene') or {}
        objects = {item['id'] for group in ('objects', 'cameras') for item in scene.get(group, [])}
        browser['selection'] = [item for item in selected if item in objects]
        context['director_node_id'] = target[0]
    _attach_draft(context, payload, canvas)
    return context


def _attach_draft(context, payload, canvas):
    if 'draft_id' not in payload:
        return
    draft = get_object_or_404(
        WorkflowEditorDraft, pk=_uuid(payload['draft_id']), canvas=canvas,
        surface=context['surface'], target_id=context.get('director_node_id'),
    )
    context['draft_id'] = str(draft.pk)
    context['shared_draft'] = draft_snapshot(draft, include_document=False)


def load_shared_draft(user, context):
    canvas = owned_canvas(user, context['canvas_id'])
    draft = get_object_or_404(WorkflowEditorDraft, canvas=canvas, pk=context['draft_id'])
    return draft_snapshot(draft)


def comic_working_context(row, payload, session, references, model_id):
    validate_working_context(payload)
    project_read = payload.get('project_read', False)
    if type(project_read) is not bool:
        raise ValidationError('项目读取范围必须为布尔值。')
    if (payload.get('surface') != 'comic' or _uuid(payload.get('workspace_id')) != str(row.id)
            or _uuid(payload.get('project_id')) != str(row.project_id)):
        raise NotFound('工作上下文和当前漫剧会话不一致。')
    revision = row.updated_at.isoformat()
    if payload.get('revision') != revision:
        raise StateConflict({'code': 'working_context_conflict', 'current_revision': revision,
                             'detail': '漫剧会话已变化，请重新加载模型和设置后发送。'})
    from apps.agent.models import WorkspaceFileDraft
    draft_ids = payload.get('file_draft_ids', [])
    if not isinstance(draft_ids, list) or len(draft_ids) > 4:
        raise ValidationError('每轮最多分享 4 份文件草稿。')
    drafts = [get_object_or_404(WorkspaceFileDraft, session=row, pk=draft_id)
              for draft_id in dict.fromkeys(_uuid(item) for item in draft_ids)]
    if sum(len(draft.content.encode()) for draft in drafts) > 2 * 1024 * 1024:
        raise ValidationError('本轮文件草稿总量不能超过 2 MB。')
    canvas_target = payload.get('canvas')
    if canvas_target is not None:
        if (not isinstance(canvas_target, dict)
                or not {'id', 'base_revision'} <= canvas_target.keys()
                or canvas_target.keys() - {'id', 'base_revision', 'allow_proposal'}
                or type(canvas_target.get('allow_proposal', False)) is not bool):
            raise ValidationError('请指定画布 ID 和读取时的版本。')
        canvas = owned_canvas(row.user, _uuid(canvas_target['id']))
        if canvas.project_id != row.project_id:
            raise NotFound('当前项目中未找到该画布。')
        _revision(canvas_target['base_revision'], canvas.edit_revision)
        canvas_target = {'id': str(canvas.pk), 'base_revision': canvas.edit_revision,
                         **({'allow_proposal': True} if canvas_target.get('allow_proposal') else {})}
    storyboard = payload.get('storyboard')
    if storyboard is not None:
        from apps.projects.storyboard_state import read_storyboards

        if (not isinstance(storyboard, dict) or not {'id', 'base_revision'} <= storyboard.keys()
                or storyboard.keys() - {'id', 'base_revision', 'proposal_canvas_id'}):
            raise ValidationError('请指定分镜 ID 和读取时的版本。')
        storyboard_id = _uuid(storyboard['id'])
        current = read_storyboards(row.user, row.project_id)
        if not any(item['id'] == storyboard_id for item in current['document']['storyboards']):
            raise NotFound('当前项目中未找到该分镜。')
        if storyboard['base_revision'] != current['revision']:
            raise StateConflict('分镜版本已变化，请刷新后重新发送。')
        proposal_canvas_id = storyboard.get('proposal_canvas_id')
        storyboard = {'id': storyboard_id, 'base_revision': current['revision']}
        if proposal_canvas_id is not None:
            review_canvas = owned_canvas(row.user, _uuid(proposal_canvas_id))
            if review_canvas.project_id != row.project_id:
                raise NotFound('当前项目中未找到审批画布。')
            storyboard['proposal_canvas_id'] = str(review_canvas.pk)
    return {'schema_version': 1, 'lifecycle': 'run', 'surface': 'comic',
            'workspace_id': str(row.id), 'project_id': str(row.project_id),
            'project_read': project_read,
            'revision': revision,
            'assistant_model': model_id, 'models': session.get('models', {}),
            'creation_settings': session.get('creation_settings', {}),
            'file_draft_ids': [str(draft.pk) for draft in drafts],
            **({'canvas': canvas_target} if canvas_target else {}),
            **({'storyboard': storyboard} if storyboard else {}),
            'references': [{key: item[key] for key in ('path', 'version')} for item in references]}
