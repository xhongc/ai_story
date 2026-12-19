"""Replayable events for one workspace run; never use Pub/Sub for resumable output."""
import json

import redis
from django.conf import settings


class RunEvents:
    retention = 24 * 60 * 60

    def __init__(self, run_id):
        self.client = redis.from_url(settings.REDIS_PUBSUB_URL, decode_responses=True,
                                     socket_connect_timeout=5, socket_timeout=20)
        self.key = f'agent:run:{run_id}:events'

    def publish(self, event):
        with self.client.pipeline() as pipeline:
            pipeline.xadd(self.key, {'event': json.dumps(event, ensure_ascii=False)})
            pipeline.expire(self.key, self.retention)
            return pipeline.execute()[0]

    def read(self, cursor):
        batches = self.client.xread({self.key: cursor}, count=100, block=10000)
        return [(event_id, json.loads(fields['event'])) for _, entries in batches for event_id, fields in entries]

    def claim(self):
        # A redelivered task must never submit the same paid prompt twice.
        return self.client.set(self.key + ':claimed', '1', nx=True, ex=self.retention)

    def close(self):
        self.client.close()
