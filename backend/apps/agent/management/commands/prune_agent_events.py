"""Remove replay payloads for conversations already cleared by their owners."""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.agent.models import CanvasAgentEvent


class Command(BaseCommand):
    help = '清理已清除且结束的画布对话事件，保留运行记录和业务回执。'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30)
        parser.add_argument('--apply', action='store_true', help='执行删除。默认仅统计。')
        parser.add_argument('--limit', type=int, help='限制本次清理的事件数。')

    def handle(self, *args, **options):
        days = options['days']
        if not 1 <= days <= 36500:
            raise CommandError('--days 必须在 1 到 36500 之间。')
        limit = options['limit']
        if limit is not None and limit < 1:
            raise CommandError('--limit 必须为正整数。')
        cutoff = timezone.now() - timedelta(days=days)
        events = CanvasAgentEvent.objects.filter(
            run__dismissed=True,
            run__status__in=('completed', 'failed', 'stopped', 'interrupted'),
            run__updated_at__lt=cutoff,
        )
        if not options['apply']:
            count = events.count()
            self.stdout.write(f'待清理事件数：{count}')
            if limit is not None:
                self.stdout.write(f'本次最多清理：{min(count, limit)}')
            return
        deleted = 0
        while limit is None or deleted < limit:
            batch_size = 500 if limit is None else min(500, limit - deleted)
            ids = list(events.order_by('pk').values_list('pk', flat=True)[:batch_size])
            if not ids:
                break
            deleted += events.filter(pk__in=ids).delete()[0]
        self.stdout.write(f'已清理事件数：{deleted}')
