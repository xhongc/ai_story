import gzip
import json
import re
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count
from django.utils import timezone
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from apps.workflows.models import WorkflowCallbackEvent, WorkflowNodeRun
from apps.workflows.services import TERMINAL_NODE_RUN_STATUSES

ACCESS_LINE = re.compile(
    r'^\S+ \S+ \S+ \[(?P<time>[^\]]+)\] "(?P<request>[^"]*)" (?P<status>\d{3})(?:\s|$)'
)


def summarize_access_logs(paths, cutoff, until):
    callback_path = reverse('workflow-callback-list').rstrip('/')
    statuses = Counter()
    unreadable = 0
    earliest = latest = None
    window_requests = 0
    for path in paths:
        try:
            opener = gzip.open if str(path).endswith('.gz') else open
            with opener(path, 'rt', encoding='utf-8', errors='replace') as source:
                for line in source:
                    match = ACCESS_LINE.match(line)
                    if not match:
                        unreadable += 1
                        continue
                    try:
                        received = datetime.strptime(match['time'], '%d/%b/%Y:%H:%M:%S %z')
                        earliest = received if earliest is None else min(earliest, received)
                        latest = received if latest is None else max(latest, received)
                        if not cutoff <= received < until:
                            continue
                        window_requests += 1
                        request = match['request'].split()
                        if len(request) == 3 and request[0] == 'POST':
                            if urlsplit(request[1]).path.rstrip('/') == callback_path:
                                statuses[match['status']] += 1
                    except ValueError:
                        unreadable += 1
        except (OSError, EOFError) as exc:
            raise CommandError(f'无法读取访问日志 {path}: {exc}') from exc
    return {
        'files': len(paths),
        'unparsed_lines': unreadable,
        'earliest_at': earliest.isoformat() if earliest is not None else None,
        'latest_at': latest.isoformat() if latest is not None else None,
        'requests_since_cutoff': window_requests,
        'posts_by_status': dict(sorted(statuses.items())),
    }


class Command(BaseCommand):
    help = '统计旧工作流回调的持久事件和仍可接收回调的历史运行。'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30)
        parser.add_argument('--since', help='观察起点，含边界，须带时区。')
        parser.add_argument('--until', help='观察终点，不含边界，须带时区。')
        parser.add_argument('--access-log', action='append', default=[], help='Nginx combined 访问日志，支持 .gz，可重复指定。')

    def handle(self, *args, **options):
        days = options['days']
        if not 1 <= days <= 36500:
            raise CommandError('--days 必须在 1 到 36500 之间。')
        bounds = {}
        for name in ('since', 'until'):
            raw = options[name]
            if raw is None:
                continue
            try:
                parsed = parse_datetime(raw)
            except ValueError:
                parsed = None
            if parsed is None or timezone.is_naive(parsed):
                raise CommandError(f'--{name} 必须是带时区的 ISO 8601 时间。')
            bounds[name] = parsed
        observed_at = timezone.now()
        until = bounds.get('until', observed_at)
        cutoff = bounds.get('since', until - timedelta(days=days))
        if cutoff >= until or until > observed_at:
            raise CommandError('观察窗口须满足 since < until，并且 until 不得晚于当前时间。')
        events = WorkflowCallbackEvent.objects.filter(received_at__gte=cutoff, received_at__lt=until)
        open_runs = dict(
            WorkflowNodeRun.objects.filter(execution_context={})
            .exclude(status__in=TERMINAL_NODE_RUN_STATUSES)
            .values('status').annotate(count=Count('pk')).order_by('status')
            .values_list('status', 'count')
        )
        report = {
            'since': cutoff.isoformat(),
            'until': until.isoformat(),
            'observed_at': observed_at.isoformat(),
            'recorded_events': list(events.values('provider', 'process_status')
                                    .annotate(count=Count('pk')).order_by('provider', 'process_status')),
            'legacy_waiting_callback_runs': open_runs.get('waiting_callback', 0),
            'legacy_open_runs_by_status': open_runs,
        }
        if options['access_log']:
            report['proxy_access'] = summarize_access_logs(options['access_log'], cutoff, until)
        self.stdout.write(json.dumps(report, ensure_ascii=False))
