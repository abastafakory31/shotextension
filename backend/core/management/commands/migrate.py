"""`manage.py migrate` with a PostgreSQL advisory lock.

Django's migrate already takes a per-database transaction, but three app
containers (api / realtime / worker) starting simultaneously can still
race on applied-migrations bookkeeping in rare deployments. Taking a
session-level advisory lock around the migrate run serializes concurrent
migrators cleanly: the first container migrates, the others block until
the lock releases and then find everything applied (a no-op run).

On non-PostgreSQL backends (SQLite dev/test) this degrades to a plain
migrate — a single-process developer never hits the race anyway.
"""
from django.core.management.commands import migrate


class Command(migrate.Command):
    help = "migrate, serialized across concurrent containers via a PG advisory lock"

    # Arbitrary app-scoped lock key (must fit in a bigint).
    LOCK_KEY = 0x58504953544F4C  # "XPISTOL"

    def handle(self, *args, **options):
        from django.db import connection

        if connection.vendor != "postgresql":
            return super().handle(*args, **options)

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)", [self.LOCK_KEY])
            try:
                return super().handle(*args, **options)
            finally:
                with connection.cursor() as c:
                    c.execute("SELECT pg_advisory_unlock(%s)", [self.LOCK_KEY])
