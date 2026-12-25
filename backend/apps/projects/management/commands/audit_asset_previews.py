import json

from django.core.management.base import BaseCommand
from django.db.models import Count, Min, Q
from django.utils import timezone

from apps.projects.models import ProjectAssetBindingChange


class Command(BaseCommand):
    help = 'Report the backlog of pending asset preview receipts without changing it.'

    def handle(self, *args, **options):
        now = timezone.now()
        due = Q(preview_check_at__lte=now)
        unscheduled = Q(preview_check_at__isnull=True)
        has_context = ~Q(preview_context={})
        report = ProjectAssetBindingChange.objects.filter(result={}).aggregate(
            pending=Count('pk'),
            due=Count('pk', filter=due),
            scheduled_later=Count('pk', filter=Q(preview_check_at__gt=now)),
            unscheduled=Count('pk', filter=unscheduled),
            unscheduled_with_context=Count('pk', filter=unscheduled & has_context),
            unscheduled_without_context=Count('pk', filter=unscheduled & ~has_context),
            oldest_due_at=Min('preview_check_at', filter=due),
        )
        oldest = report['oldest_due_at']
        report['oldest_due_at'] = oldest.isoformat() if oldest else None
        report['observed_at'] = now.isoformat()
        self.stdout.write(json.dumps(report))
