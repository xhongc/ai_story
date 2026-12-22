"""Short-lived state capability, scoped to an authenticated active Agent run."""
import hashlib
from django.core import signing
from django.core.cache import cache
from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from apps.agent.services.session_manager import AgentSessionManager
from .state_service import owned_canvas

SALT = 'workflow-director-state-v1'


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


def issue_token(user, canvas_id, scope_key, run_id):
    canvas = owned_canvas(user, canvas_id)
    request = AgentSessionManager().get_stream_payload(run_id) if run_id else None
    if not request or request.get('user_id') != user.id or request.get('scope_key') != scope_key:
        return None
    if str((request.get('ui_context') or {}).get('canvas_id')) != str(canvas.id):
        return None
    if cache.get(grant_key(user.id, scope_key)) != run_id or not cache.get(live_key(user.id, scope_key, run_id)):
        return None
    canvas = prepare_graph_access(user, canvas.id)
    capabilities = ["graph", "director", "composition", "storyboard"]
    return signing.dumps({'user_id': user.id, 'canvas_id': str(canvas.id),
                          'scope_key': scope_key, 'run_id': run_id, 'project_id': str(canvas.project_id),
                          'capabilities': capabilities}, salt=SALT)


def authorize(token, capability="director"):
    try:
        claims = signing.loads(token, salt=SALT, max_age=3600)
        if capability not in claims.get('capabilities', []):
            raise ValueError('capability not granted')
        user = get_user_model().objects.get(pk=claims['user_id'], is_active=True)
        if (cache.get(grant_key(user.id, claims['scope_key'])) != claims['run_id']
                or not cache.get(live_key(user.id, claims['scope_key'], claims['run_id']))):
            raise ValueError('inactive')
        canvas = owned_canvas(user, claims['canvas_id'])
        if claims.get('project_id') != str(canvas.project_id):
            raise ValueError('project changed')
        enabled = (canvas.state_revision_enforced if capability in ('graph', 'director') else
                   capability in ('composition', 'storyboard'))
        if not enabled:
            raise ValueError('disabled')
        return user, canvas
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
