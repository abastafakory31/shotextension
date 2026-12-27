"""`manage.py worker` — runs the shot-processing loop (see core.worker)."""
from django.core.management.base import BaseCommand

from core import worker


class Command(BaseCommand):
    help = "Run the shot-processing worker (claim PendingShot, apply rules, create events)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="process one batch and exit")

    def handle(self, *args, **options):
        worker.run_worker(once=options["once"])
