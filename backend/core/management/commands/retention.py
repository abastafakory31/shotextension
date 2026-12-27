"""Retention: purge expired ShotEvents (and their Outbox rows).

Report §8 (database notes): ShotEvents are deleted on a 30-day rolling
window via a periodic management command; logs are kept separately with
their own retention. This command is what cron/systemd-timer (or the
worker container's cron sidecar) calls daily.

Idempotent and safe to run concurrently (plain DELETE with a cutoff).
"""
import logging

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models import ShotEvent

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Delete ShotEvents older than XP_RETENTION_DAYS (default 30)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report what would be deleted without deleting.",
        )

    def handle(self, *args, **options):
        cutoff = timezone.now() - timezone.timedelta(days=settings.XP_RETENTION_DAYS)
        qs = ShotEvent.objects.filter(created_at__lt=cutoff)
        if options["dry_run"]:
            count = qs.count()
            self.stdout.write(f"would delete {count} events older than {cutoff.isoformat()}")
            return
        # OutboxEvent rows cascade with their ShotEvent (OneToOne FK).
        # The reported number counts ShotEvents only (the cascade detail
        # is internal bookkeeping).
        _, per_model = qs.delete()
        deleted = per_model.get("core.ShotEvent", 0)
        self.stdout.write(f"deleted {deleted} events older than {cutoff.isoformat()}")
        logger.info("retention purge: %s events", deleted)
