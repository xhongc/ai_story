from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from apps.projects.storyboard_state import commit_storyboards, owned_project, validate_candidate

from .graph_state import commit_graph, document_for, prepare_graph
from .composition_service import (
    read_composition, save_composition, validate_agent_assets, validate_document,
    validate_source_assets,
)
from .models import WorkflowGraphProposal
from .state_service import StateConflict, check_revision, commit_scene, owned_canvas, read_scene
from .director_contract import validate_scene

GROUPS = {'graph': ('nodes', 'edges'), 'composition': ('tracks', 'clips', 'assets', 'settings'),
          'director': ('objects', 'cameras', 'settings'), 'storyboard': ('storyboards',)}


def document_rows(document, kind, surface):
    if kind == 'settings':
        collections = GROUPS[surface]
        return {key: value for key, value in document.items() if key not in collections}
    return {row['id']: row for row in document.get(kind, [])}


def present(proposal):
    return {'id': str(proposal.pk), 'schema_version': 1, 'base_revision': proposal.base_revision,
            'status': proposal.status, 'changes': proposal.changes, 'decision': proposal.decision}


@transaction.atomic
def propose_graph(user, canvas_id, proposal_id, payload, *, surface='graph', agent=False,
                  include_project_sources=True, node_id=None):
    canvas = owned_canvas(user, canvas_id)
    canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
    if type(payload.get('schema_version')) is not int or payload['schema_version'] != 1:
        raise ValidationError('候选版本无效。')
    revision = payload.get('base_revision')
    if type(revision) is not (str if surface == 'storyboard' else int):
        raise ValidationError('候选基础版本无效。')
    proposal = WorkflowGraphProposal.objects.filter(pk=proposal_id).first()
    if proposal:
        if (proposal.canvas_id != canvas.pk or proposal.surface != surface or proposal.target_id != node_id
                or proposal.document != payload.get('document')
                or proposal.base_revision != revision):
            raise StateConflict('候选 ID 已被使用。')
        return present(proposal)
    document = payload['document']
    if surface == 'storyboard':
        base = validate_candidate(owned_project(user, canvas.project_id), payload, allow_delete=True)['document']
    elif surface == 'composition':
        state = read_composition(user, canvas_id)
        if type(revision) is not int or revision != state['revision']:
            raise StateConflict('剪辑版本已变化，请重新读取。')
        base = state.get('document', {})
        validate_document(document)
        from .production_continuity import validate_storyboard_links
        from .media_facts import validate_verified_ranges
        validate_storyboard_links(canvas, document)
        validate_source_assets(canvas, document, getattr(canvas, 'composition', None))
        validate_verified_ranges(canvas, document)
        if agent:
            validate_agent_assets(canvas, document, include_project_sources=include_project_sources)
    elif surface == 'director':
        check_revision(canvas, revision)
        base = read_scene(canvas, node_id)['scene'] or {}
        validate_scene(document)
    else:
        check_revision(canvas, revision)
        prepare_graph(canvas, payload)
        base = document_for(canvas)
    changes = {}
    for kind in GROUPS[surface]:
        before = document_rows(base, kind, surface)
        after = document_rows(document, kind, surface)
        changes[kind] = {
            key: {'before': before.get(key), 'after': after.get(key)}
            for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)
        }
    if not any(changes.values()):
        raise ValidationError('候选没有可提交的修改。')
    proposal, created = WorkflowGraphProposal.objects.get_or_create(
        pk=proposal_id, defaults={'canvas': canvas, 'base_revision': revision, 'surface': surface, 'target_id': node_id,
                                  'document': document, 'changes': changes},
    )
    if not created:
        raise StateConflict('候选 ID 已被使用。')
    return present(proposal)


@transaction.atomic
def decide_graph(user, canvas_id, proposal_id, payload, *, surface='graph', node_id=None):
    canvas = owned_canvas(user, canvas_id)
    canvas = type(canvas).objects.select_for_update().get(pk=canvas.pk)
    proposal = get_object_or_404(WorkflowGraphProposal, canvas=canvas, pk=proposal_id, surface=surface, target_id=node_id)
    action = payload.get('action')
    selection = payload.get('selection')
    if action not in ('accept', 'reject') or (action == 'reject' and selection is not None):
        raise ValidationError('候选处理方式无效。')
    if selection is not None:
        if (not isinstance(selection, dict) or set(selection) - set(GROUPS[surface])
                or any(not isinstance(ids, list) or any(not isinstance(key, str) for key in ids)
                       for ids in selection.values())):
            raise ValidationError('候选选择无效。')
        selection = {kind: sorted(set(selection.get(kind, []))) for kind in GROUPS[surface]}
    decision = {'action': action, 'selection': selection}
    if proposal.status != 'pending':
        if proposal.decision.get('request') == decision:
            return present(proposal)
        raise StateConflict('候选已处理。')
    if action == 'accept':
        if surface == 'storyboard':
            base = validate_candidate(owned_project(user, canvas.project_id), {
                'schema_version': 1, 'base_revision': proposal.base_revision, 'document': proposal.document,
            }, allow_delete=True)['document']
        elif surface == 'composition':
            state = read_composition(user, canvas_id)
            if state['revision'] != proposal.base_revision:
                raise StateConflict('剪辑版本已变化，请重新读取。')
            base = state.get('document', {'tracks': [], 'clips': [], 'assets': []})
        else:
            check_revision(canvas, proposal.base_revision)
            base = (read_scene(canvas, node_id)['scene'] or {}) if surface == 'director' else document_for(canvas)
        document = proposal.document
        if selection is not None:
            if not any(selection.values()):
                raise ValidationError('请至少选择一项变更。')
            document = dict(base)
            for kind, ids in selection.items():
                changes = proposal.changes[kind]
                if set(ids) - changes.keys():
                    raise ValidationError('选择包含候选之外的变更。')
                rows = document_rows(document, kind, surface)
                for key in ids:
                    if changes[key]['after'] is None:
                        del rows[key]
                    else:
                        rows[key] = changes[key]['after']
                if kind == 'settings':
                    for key in ids:
                        document.pop(key, None)
                    document.update(rows)
                else:
                    document[kind] = list(rows.values())
        submission = {
            'schema_version': 1, 'base_revision': proposal.base_revision,
            'request_id': f'graph-proposal:{proposal.pk}', 'document': document,
        }
        if surface == 'storyboard':
            receipt = commit_storyboards(user, canvas.project_id, submission, source='ui', allow_delete=True)
        elif surface == 'composition':
            receipt = save_composition(user, canvas_id, submission, creating=proposal.base_revision == 0)
        elif surface == 'director':
            submission['scene'] = submission.pop('document')
            receipt = commit_scene(user, canvas_id, node_id, submission)
        else:
            receipt = commit_graph(user, canvas_id, submission, source='ui')
        proposal.decision = {'request': decision, 'revision': receipt['revision']}
        proposal.status = 'accepted'
    else:
        proposal.decision = {'request': decision}
        proposal.status = 'rejected'
    proposal.save(update_fields=['decision', 'status'])
    return present(proposal)
