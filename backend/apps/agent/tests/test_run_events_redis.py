"""Opt-in real Redis stream/claim acceptance. Deletes only its own random keys."""
import os
import unittest
import uuid

from django.test import SimpleTestCase, override_settings
from apps.agent.services.run_events import RunEvents


@unittest.skipUnless(os.environ.get('REDIS_ACCEPTANCE_URL'), 'requires an isolated REDIS_ACCEPTANCE_URL')
class RunEventsRedisTests(SimpleTestCase):
    def setUp(self):
        setting = override_settings(REDIS_PUBSUB_URL=os.environ['REDIS_ACCEPTANCE_URL'])
        setting.enable(); self.addCleanup(setting.disable)
        self.run_id = 'acceptance-' + uuid.uuid4().hex
        self.events = RunEvents(self.run_id)
        self.addCleanup(self.events.close)
        self.addCleanup(lambda: self.events.client.delete(self.events.key, self.events.key + ':claimed'))

    def test_stream_replays_from_cursor_after_reader_reconnects(self):
        first = self.events.publish({'type': 'token', 'content': 'one'})
        second = self.events.publish({'type': 'token', 'content': 'two'})
        self.assertEqual(len(self.events.read('0-0')), 2)
        other = RunEvents(self.run_id)
        try:
            self.assertEqual(other.read(first), [(second, {'type': 'token', 'content': 'two'})])
            self.assertGreater(other.client.ttl(other.key), 0)
        finally:
            other.close()

    def test_claim_survives_worker_recreation_and_prevents_replay(self):
        self.assertTrue(self.events.claim())
        other = RunEvents(self.run_id)
        try:
            self.assertFalse(other.claim())
        finally:
            other.close()
