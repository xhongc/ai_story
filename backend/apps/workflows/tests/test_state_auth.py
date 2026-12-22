"""State grants follow the current run, resource and account lifecycle."""
from unittest.mock import patch

from django.core import signing
from django.core.cache import cache
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.workflows.state_auth import issue_token, authorize, activate, revoke, grant_key, live_key
from . import test_director_state as fixtures


class StateAuthTests(APITestCase):
    setUp = fixtures.DirectorStateTests.setUp

    def request(self, **overrides):
        return {'user_id': self.user.id, 'scope_key': 'linknow:canvas:auth',
                'ui_context': {'canvas_id': str(self.canvas.id)}, **overrides}

    def issue(self):
        activate(self.user.id, 'linknow:canvas:auth', 'run-1')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload',
                   return_value=self.request()):
            return issue_token(self.user, self.canvas.id, 'linknow:canvas:auth', 'run-1')

    def test_default_graph_access_prepares_version_protection(self):
        self.canvas.state_revision_enforced = False
        self.canvas.save()
        token = self.issue()
        self.assertEqual(authorize(token, capability='graph')[1].pk, self.canvas.pk)
        self.canvas.refresh_from_db()
        self.assertTrue(self.canvas.state_revision_enforced)
        self.assertEqual(authorize(token, capability='director')[1].pk, self.canvas.pk)
        self.assertEqual(authorize(token, capability='composition')[1].pk, self.canvas.pk)

    def test_issue_requires_matching_request_identity_scope_and_canvas(self):
        activate(self.user.id, 'linknow:canvas:auth', 'run-1')
        cases = [None, self.request(user_id=self.other.id), self.request(scope_key='other'),
                 self.request(ui_context={}), self.request(ui_context={'canvas_id': 'other'})]
        for request in cases:
            with self.subTest(request=request), patch(
                'apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value=request
            ):
                self.assertIsNone(issue_token(self.user, self.canvas.id, 'linknow:canvas:auth', 'run-1'))

    def test_issue_requires_both_current_and_live_run(self):
        activate(self.user.id, 'linknow:canvas:auth', 'run-1')
        with patch('apps.agent.services.session_manager.AgentSessionManager.get_stream_payload', return_value=self.request()):
            cache.delete(live_key(self.user.id, 'linknow:canvas:auth', 'run-1'))
            self.assertIsNone(issue_token(self.user, self.canvas.id, 'linknow:canvas:auth', 'run-1'))
            activate(self.user.id, 'linknow:canvas:auth', 'run-1')
            cache.delete(grant_key(self.user.id, 'linknow:canvas:auth'))
            self.assertIsNone(issue_token(self.user, self.canvas.id, 'linknow:canvas:auth', 'run-1'))
            self.assertIsNone(issue_token(self.user, self.canvas.id, 'linknow:canvas:auth', None))

    def test_revocation_without_run_id_revokes_current_run(self):
        token = self.issue()
        revoke(self.user.id, 'linknow:canvas:auth')
        with self.assertRaises(ValidationError):
            authorize(token)
        # Cleanup of an already missing grant remains harmless.
        cache.clear()
        revoke(self.user.id, 'linknow:canvas:auth')

    def test_account_disabled_after_issue_invalidates_grant(self):
        token = self.issue()
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        with self.assertRaises(ValidationError):
            authorize(token)

    def test_canvas_switches_are_rechecked_after_issue(self):
        for field in ('state_revision_enforced',):
            token = self.issue()
            setattr(self.canvas, field, False)
            self.canvas.save()
            with self.subTest(field=field), self.assertRaises(ValidationError):
                authorize(token)
            setattr(self.canvas, field, True)
            self.canvas.save()

    def test_canvas_ownership_change_invalidates_grant(self):
        token = self.issue()
        self.canvas.created_by = self.other
        self.canvas.save()
        with self.assertRaises(ValidationError):
            authorize(token)

    def test_expired_grant_returns_generic_error(self):
        token = self.issue()
        with patch('apps.workflows.state_auth.signing.loads', side_effect=signing.SignatureExpired('expired')):
            with self.assertRaisesMessage(ValidationError, '状态授权无效') as raised:
                authorize(token)
        self.assertNotIn(token, str(raised.exception))

    def test_missing_grant_and_missing_canvas_are_rejected(self):
        with self.assertRaises(ValidationError):
            authorize(None)
        token = self.issue()
        self.canvas.delete()
        with self.assertRaises(ValidationError):
            authorize(token)
