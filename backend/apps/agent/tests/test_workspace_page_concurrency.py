from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.agent.models import WorkspaceSession
from apps.agent.workspace_views import WorkspaceSessionView


@skipUnlessDBFeature('has_select_for_update')
class WorkspacePageConcurrencyTest(TransactionTestCase):
    def test_clear_does_not_change_the_message_page_snapshot(self):
        user = get_user_model().objects.create_user(username='workspace-page-race')
        messages = [{'role': 'user', 'content': str(index)} for index in range(60)]
        session = WorkspaceSession.objects.create(user=user, payload={'messages': messages})
        writer_started = Event()
        uses_range = connection.vendor == 'mysql' and connection.mysql_is_mariadb and connection.mysql_version >= (10, 9)

        def clear_session():
            try:
                def notify(execute, sql, params, many, context):
                    writer_started.set()
                    return execute(sql, params, many, context)

                with connection.execute_wrapper(notify):
                    WorkspaceSession.objects.filter(pk=session.pk).update(payload={'messages': []})
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = None

            def interleave(execute, sql, params, many, context):
                nonlocal writer
                result = execute(sql, params, many, context)
                if 'FOR UPDATE' in sql or (uses_range and 'page_messages' in sql):
                    writer = pool.submit(clear_session)
                    self.assertTrue(writer_started.wait(5))
                    if uses_range:
                        writer.result(timeout=5)
                    else:
                        with self.assertRaises(TimeoutError):
                            writer.result(timeout=0.2)
                return result

            with transaction.atomic(), connection.execute_wrapper(interleave):
                page, offset = WorkspaceSessionView.read_message_page(
                    WorkspaceSession.objects.filter(pk=session.pk),
                    {'before': None, 'message_limit': 50},
                )
                self.assertEqual(offset, 10)
                self.assertEqual(page.payload['messages'], messages[10:])
            self.assertIsNotNone(writer)
            writer.result(timeout=5)
        session.refresh_from_db()
        self.assertEqual(session.payload['messages'], [])
