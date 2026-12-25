"""Authenticated media status feed; SQL replay is authoritative across workers."""
import json
import time

from django.db import close_old_connections
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.agent.models import WorkspaceSession
from apps.agent.services.media_events import MediaWakeup, cursor_value, event_page, event_head
from apps.agent.views import ExpiringAgentAPIView


class WorkspaceMediaEventsView(ExpiringAgentAPIView):
    permission_classes = [IsAuthenticated]

    def perform_content_negotiation(self, request, force=False):
        return super().perform_content_negotiation(
            request, force=force or 'text/event-stream' in request.headers.get('Accept', ''))

    def get(self, request, session_id):
        def authorized():
            return get_object_or_404(WorkspaceSession, pk=session_id, user=request.user,
                                    user__is_active=True, project__user=request.user)

        session = authorized()
        after = request.query_params.get('after', request.headers.get('Last-Event-ID', '0'))
        cursor_value(after)
        if 'text/event-stream' not in request.headers.get('Accept', ''):
            response = Response(event_head(session) if request.query_params.get('head') == '1' else event_page(session, after))
            response['Cache-Control'] = 'private, no-store'
            return response

        def stream():
            cursor = after
            lifetime = 15 * 60
            if request.auth is not None and hasattr(request.auth, 'get'):
                expires = request.auth.get('exp')
                if type(expires) is int:
                    lifetime = min(lifetime, max(0, expires - time.time()))
            deadline = time.monotonic() + lifetime
            try:
                with MediaWakeup(session_id) as wakeup:
                    while time.monotonic() < deadline:
                        close_old_connections()
                        # Ownership and account activity are rechecked throughout the stream.
                        if not WorkspaceSession.objects.filter(pk=session_id, user_id=request.user.pk,
                                user__is_active=True, project__user_id=request.user.pk).exists():
                            yield b'event: access_revoked\ndata: {"type":"access_revoked"}\n\n'
                            return
                        page = event_page(session, cursor)
                        for event in page['events']:
                            yield ('id: ' + event['id'] + '\ndata: ' +
                                   json.dumps(event, ensure_ascii=False) + '\n\n').encode()
                        cursor = page['next_cursor']
                        if page['has_more']:
                            continue
                        yield b': keep-alive\n\n'
                        wakeup.wait(10)
            finally:
                close_old_connections()

        response = StreamingHttpResponse(stream(), content_type='text/event-stream')
        response['Cache-Control'] = 'private, no-store'
        response['X-Accel-Buffering'] = 'no'
        return response
