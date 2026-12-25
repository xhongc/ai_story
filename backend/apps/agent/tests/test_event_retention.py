from datetime import timedelta
from io import StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.agent.models import CanvasAgentEvent, CanvasAgentRun


class AgentEventRetentionTests(TestCase):
    def test_limit_caps_cleanup_across_batches(self):
        user = get_user_model().objects.create_user('bounded-retention')
        run = CanvasAgentRun.objects.create(
            pk=uuid4().hex, user=user, scope_key='retention', status='completed', dismissed=True,
        )
        CanvasAgentRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(days=31))
        CanvasAgentEvent.objects.bulk_create([
            CanvasAgentEvent(run=run, payload={'type': 'message'}) for _ in range(503)
        ])
        output = StringIO()
        call_command('prune_agent_events', limit=501, stdout=output)
        self.assertIn('本次最多清理：501', output.getvalue())
        self.assertEqual(run.events.count(), 503)
        call_command('prune_agent_events', limit=501, apply=True, stdout=StringIO())
        self.assertEqual(run.events.count(), 2)
        call_command('prune_agent_events', limit=501, apply=True, stdout=StringIO())
        self.assertFalse(run.events.exists())

    def test_prunes_only_old_dismissed_terminal_events(self):
        user = get_user_model().objects.create_user('event-retention')
        old = timezone.now() - timedelta(days=31)

        def create_run(status, dismissed, age=None):
            run = CanvasAgentRun.objects.create(
                pk=uuid4().hex, user=user, scope_key='retention', status=status, dismissed=dismissed,
                result={'content': 'retained summary'},
            )
            if age:
                CanvasAgentRun.objects.filter(pk=run.pk).update(updated_at=age)
            return run.events.create(payload={'type': 'message', 'content': 'fixture'})

        expired = create_run('completed', True, old)
        kept = [
            create_run('completed', False, old),
            create_run('completed', True),
            create_run('running', True, old),
        ]
        output = StringIO()
        call_command('prune_agent_events', stdout=output)
        self.assertIn('待清理事件数：1', output.getvalue())
        self.assertEqual(CanvasAgentEvent.objects.count(), 4)

        from apps.agent.tasks import prune_canvas_agent_events

        with override_settings(AGENT_EVENT_PRUNE_ENABLED=False):
            prune_canvas_agent_events.run()
        self.assertEqual(CanvasAgentEvent.objects.count(), 4)
        with override_settings(AGENT_EVENT_PRUNE_ENABLED=True):
            prune_canvas_agent_events.run()
        self.assertEqual(set(CanvasAgentEvent.objects.values_list('pk', flat=True)), {row.pk for row in kept})
        self.assertEqual(CanvasAgentRun.objects.get(pk=expired.run_id).result, {'content': 'retained summary'})
