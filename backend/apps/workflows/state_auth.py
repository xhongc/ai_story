"""Short-lived state capability, scoped to an authenticated active Agent run."""
import hashlib
import secrets
from django.core import signing
from django.core.cache import cache
from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from apps.agent.services.session_manager import AgentSessionManager
from .state_service import owned_canvas

SALT = 'workflow-director-state-v1'
REFERENCE_PREFIX = 'st_'


def reference_key(reference):
    return 'workflow-state-reference:' + hashlib.sha256(reference.encode()).hexdigest()


def token_reference(token):
    """Keep the signed capability server-side; give the runtime a short opaque handle.

    A reference never renews a grant. Resolution still checks the original signed
    token's age and every current account/resource/run permission below.
    """
    reference = REFERENCE_PREFIX + secrets.token_hex(16)
    cache.set(reference_key(reference), token, timeout=3600)
    return reference


def load_claims(token):
    if isinstance(token, str) and token.startswith(REFERENCE_PREFIX):
        if len(token) != 35:
            raise signing.BadSignature('Invalid state reference')
        token = cache.get(reference_key(token))
        if not isinstance(token, str):
            raise signing.BadSignature('Expired state reference')
    return signing.loads(token, salt=SALT, max_age=3600)


def grant_key(user_id, scope_key):
    return f'workflow-state:{user_id}:' + hashlib.sha256(scope_key.encode()).hexdigest()


def live_key(user_id, scope_key, run_id):
    return grant_key(user_id, scope_key) + ':' + str(run_id)


def activate(user_id, scope_key, run_id):
    cache.set(live_key(user_id, scope_key, run_id), True, timeout=3600)
    cache.set(grant_key(user_id, scope_key), run_id, timeout=3600)


def revoke(user_id, scope_key, run_id=None):
    run_id = run_id or cache.get(grant_key(user_id, scope_key))
    if run_id:
        # Deleting a run-specific key cannot revoke a newer run during old stream cleanup.
        cache.delete(live_key(user_id, scope_key, run_id))


def run_active(user_id, scope_key, run_id):
    return bool(run_id and cache.get(grant_key(user_id, scope_key)) == run_id
                and cache.get(live_key(user_id, scope_key, run_id)))


def issue_token(user, canvas_id, scope_key, run_id):
    canvas = owned_canvas(user, canvas_id)
    request = AgentSessionManager().get_stream_payload(run_id) if run_id else None
    if request is None and run_id:
        from apps.agent.models import CanvasAgentRun
        request = CanvasAgentRun.objects.filter(pk=run_id, user=user, scope_key=scope_key,
                                               status='running').values_list('request', flat=True).first()
    if not request or request.get('user_id') != user.id or request.get('scope_key') != scope_key:
        return None
    if str((request.get('ui_context') or {}).get('canvas_id')) != str(canvas.id):
        return None
    if cache.get(grant_key(user.id, scope_key)) != run_id or not cache.get(live_key(user.id, scope_key, run_id)):
        return None
    canvas = prepare_graph_access(user, canvas.id)
    capabilities = ["graph", "director", "composition", "storyboard", "media_sources", "layer_render", "director_capture"]
    capabilities.append("composition_render")
    capabilities.append("production_read")
    capabilities.append("work_overview")
    capabilities.append("state_history")
    capabilities.append("project_assets")
    if request.get('project_asset_bindings_authorized') is True:
        capabilities.append('project_asset_bindings')
    if request.get('canvas_create_request_id'):
        capabilities.append('canvas_create')
    if request.get('project_create_request_id'):
        capabilities.append('project_create')
    if request.get('project_metadata_authorized'):
        capabilities.append('project_metadata')
    execution = request.get('node_execution_authorization')
    if execution:
        capabilities.append('node_execution')
    batch = request.get('image_batch_authorization')
    if batch:
        capabilities.append('image_batch')
    return signing.dumps({'execution': execution, 'image_batch': batch, 'user_id': user.id, 'canvas_id': str(canvas.id),
                          'scope_key': scope_key, 'run_id': run_id, 'project_id': str(canvas.project_id),
                          'canvas_create_request_id': request.get('canvas_create_request_id'),
                          'project_create_request_id': request.get('project_create_request_id'),
                          'capabilities': capabilities}, salt=SALT)


def authorize(token, capability="director", *, include_claims=False):
    try:
        claims = load_claims(token)
        if capability not in claims.get('capabilities', []):
            raise ValueError('capability not granted')
        user = get_user_model().objects.get(pk=claims['user_id'], is_active=True)
        if (cache.get(grant_key(user.id, claims['scope_key'])) != claims['run_id']
                or not cache.get(live_key(user.id, claims['scope_key'], claims['run_id']))):
            raise ValueError('inactive')
        canvas = owned_canvas(user, claims['canvas_id'])
        if claims.get('project_id') != str(canvas.project_id):
            raise ValueError('project changed')
        enabled = (canvas.state_revision_enforced if capability in ('graph', 'director', 'node_execution', 'image_batch', 'layer_render', 'director_capture') else
                   capability in ('composition', 'storyboard', 'media_sources', 'composition_render',
                                  'canvas_create', 'project_metadata', 'project_create', 'project_assets',
                                  'project_asset_bindings', 'production_read', 'work_overview', 'state_history'))
        if not enabled:
            raise ValueError('disabled')
        from .state_observability import capture_authorized_context
        capture_authorized_context(user, canvas, claims)
        return (user, canvas, claims) if include_claims else (user, canvas)
    except Exception as exc:
        # Do not expose token contents or whether a private object exists.
        raise ValidationError('状态授权无效或执行已结束，请从当前画布重新发起。') from exc


def prepare_graph_access(user, canvas_id, base_revision=None):
    """Version protection is automatic, not an optional Agent permission."""
    from django.db import transaction
    from .models import WorkflowCanvas
    from .state_service import check_revision
    with transaction.atomic():
        canvas = WorkflowCanvas.objects.select_for_update().get(
            pk=canvas_id, created_by=user, project__user=user)
        if base_revision is not None:
            check_revision(canvas, base_revision)
        if not canvas.state_revision_enforced:
            canvas.state_revision_enforced = True
            canvas.save(update_fields=['state_revision_enforced'])
        from apps.projects.models import Project
        project = Project.objects.select_for_update().get(pk=canvas.project_id)
        if not project.storyboard_state_enforced:
            project.storyboard_state_enforced = True
            project.save(update_fields=['storyboard_state_enforced'])
        return canvas


def prepare_execution_authorization(user, canvas_id, payload):
    """Only called with the authenticated user's explicit per-message approval."""
    import uuid
    from .models import WorkflowNode
    from .node_capabilities import canonical_type, EXECUTABLE_TYPES
    canvas = owned_canvas(user, canvas_id)
    if not isinstance(payload, dict) or set(payload) != {'node_ids'}:
        raise ValidationError('执行授权必须明确 node_ids')
    ids = payload['node_ids']
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise ValidationError('执行授权需要 1 到 200 个节点')
    try:
        ids = [str(uuid.UUID(str(value))) for value in ids]
    except (TypeError, ValueError) as exc:
        raise ValidationError('执行授权节点 ID 无效') from exc
    if len(ids) != len(set(ids)):
        raise ValidationError('执行授权节点不能重复')
    nodes = list(WorkflowNode.objects.filter(canvas=canvas, pk__in=ids, is_enabled=True))
    if len(nodes) != len(ids) or any(canonical_type(n.node_type) not in EXECUTABLE_TYPES for n in nodes):
        raise ValidationError('只能授权当前画布可执行且启用的节点')
    return {'node_types': {str(n.pk): canonical_type(n.node_type) for n in nodes},
            'max_runs': len(nodes)}


def execution_claims(token):
    # Reuse the full active-run/account/resource checks, including revocation.
    user, canvas = authorize(token, capability='node_execution')
    claims = load_claims(token)
    execution = claims.get('execution')
    if not isinstance(execution, dict) or not execution.get('node_types'):
        raise ValidationError('本轮未授权节点执行')
    return user, canvas, {'scope_key': claims['scope_key'], 'run_id': claims['run_id'],
                         **execution}


def execution_grant_live(user_id, grant):
    if not grant:
        return True  # Existing human commands do not acquire Agent grants.
    return (cache.get(grant_key(user_id, grant['scope_key'])) == grant['run_id']
            and bool(cache.get(live_key(user_id, grant['scope_key'], grant['run_id']))))


def prepare_image_batch_authorization(user, canvas_id, payload):
    from uuid import UUID
    from django.db import transaction
    from django.shortcuts import get_object_or_404
    from .models import WorkflowCanvas
    from .node_capabilities import canonical_type
    from .execution_service import _context, _defaults, _provider_snapshot
    from .state_service import fingerprint

    if not isinstance(payload, dict) or set(payload) != {'node_id', 'count'}:
        raise ValidationError('请选择图片批次的源节点和张数')
    count = payload['count']
    if type(count) is not int or not 1 <= count <= 4:
        raise ValidationError('图片批次授权需要 1 到 4 张')
    try:
        node_id, canvas_id = UUID(str(payload['node_id'])), UUID(str(canvas_id))
    except ValueError as exc:
        raise ValidationError('图片节点或画布标识无效') from exc
    with transaction.atomic():
        canvas = get_object_or_404(WorkflowCanvas.objects.select_for_update(),
                                   pk=canvas_id, created_by=user, project__user=user)
        node = get_object_or_404(canvas.nodes, pk=node_id, is_enabled=True)
        if canonical_type(node.node_type) != 'image_generation' or canvas.status == 'archived':
            raise ValidationError('请选择可用的图片节点')
        inputs = _defaults(node, {})
        if inputs.get('operation'):
            raise ValidationError('该节点配置不适用于图片批次')
        context = _context(user, node, inputs, '')
        provider = _provider_snapshot('image_generation', inputs, context)
        return {'node_id': str(node_id), 'count': count, 'base_revision': canvas.edit_revision,
                'provider': provider, 'inputs': inputs,
                'upstream_fingerprint': fingerprint(context['upstream_nodes'])}


def image_batch_claims(token):
    user, canvas = authorize(token, capability='image_batch')
    claims = load_claims(token)
    return user, canvas, {**claims['image_batch'], 'scope_key': claims['scope_key'],
                          'run_id': claims['run_id']}
