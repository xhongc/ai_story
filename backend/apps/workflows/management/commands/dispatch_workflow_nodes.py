"""Recover unpublished outbox entries without resubmitting ambiguous deliveries."""

from django.core.management.base import BaseCommand

from apps.workflows.execution_dispatch import dispatch_pending


class Command(BaseCommand):
    help = "Dispatch pending workflow outbox records; sending/unknown deliveries are never replayed."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)

    def handle(self, *args, **options):
        count = dispatch_pending(limit=max(1, min(options["limit"], 1000)))
        self.stdout.write(f"Dispatched {count} pending node tasks.")
