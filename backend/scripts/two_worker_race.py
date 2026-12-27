"""Real two-PROCESS worker race on PostgreSQL (run outside the test DB tx).

The TestCase concurrency tests prove claim_pending partitions the queue
inside a transaction; this script proves it with two actual worker
processes racing on the same live database simultaneously (the production
shape: docker-compose runs `worker` with replicas).

Usage: python /home/z/my-project/scripts/two_worker_race.py
Requires the local PostgreSQL on 127.0.0.1:55432 (sandbox build).
"""
import multiprocessing as mp
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "xpistol.settings")
os.environ.setdefault("PGHOST", "127.0.0.1")
os.environ.setdefault("PGPORT", "55432")
os.environ.setdefault("PGDATABASE", "xpistol_race")
os.environ.setdefault("PGUSER", "xpistol")
os.environ.setdefault("PGPASSWORD", "xpistol")

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.utils import timezone  # noqa: E402

from core.models import NotificationPreference, PendingShot, ShotEvent, XAccount  # noqa: E402


def setup_db():
    call_command("migrate", "--noinput", verbosity=0)
    PendingShot.objects.all().delete()
    ShotEvent.objects.all().delete()
    XAccount.objects.all().delete()
    N = 60
    for i in range(N):
        # One distinct sender per shot: the 30/min per-sender cap would
        # otherwise reject half the queue (correct behavior, wrong test).
        s = XAccount.objects.create(handle=f"racer{i:03d}")
        t = XAccount.objects.create(handle=f"rtarget{i:03d}")
        NotificationPreference.objects.create(account=t)
        PendingShot.objects.create(
            sender=s,
            client_event_id=f"ev{i}",
            target_handle=f"rtarget{i:03d}",
            weapon="pistol",
            tweet_id=str(5000 + i),
        )
    return N


def worker_process(name, q):
    """One real worker: claim -> process -> finish, until the queue drains."""
    # Fork inherits the parent's open DB socket — close it so this process
    # opens its own connection (two processes on one socket corrupt the
    # PostgreSQL wire protocol).
    from django.db import connections
    connections.close_all()

    from core import worker
    processed_ids = []
    while True:
        claimed = worker.claim_pending(limit=10)
        if not claimed:
            break
        for p in claimed:
            pid = p.id  # capture before finish() deletes the row
            try:
                event, reason = worker.process_shot(p)
                worker.finish(p, reason)
                processed_ids.append(pid)
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                processed_ids.append(-pid)  # negative marks an error
    # Keep the queue payload tiny (ints only): a fork-Context Queue with
    # model objects caused connection corruption in earlier runs.
    q.put((name, processed_ids))
    connections.close_all()


if __name__ == "__main__":
    assert connection.vendor == "postgresql", "PostgreSQL required"
    N = setup_db()
    # Close the parent's DB connection BEFORE forking: children inherit the
    # socket, and connections.close_all() in a child calls libpq PQfinish,
    # which sends a Terminate on the shared socket and kills the parent's
    # session. The parent reopens lazily after join().
    connection.close()
    from django.db import connections as _connections
    _connections.close_all()

    ctx = mp.get_context("fork")
    q = ctx.Queue()
    procs = [ctx.Process(target=worker_process, args=(f"w{i}", q)) for i in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
    _connections.close_all()  # drop any stale state, force fresh connection

    results = [q.get() for _ in range(2)]
    w0 = results[0][1]
    w1 = results[1][1]
    total = len(w0) + len(w1)
    errors = [i for i in w0 + w1 if i < 0]
    overlap = set(w0) & set(w1)

    print(f"seeded:          {N} pending shots")
    print(f"worker0 claimed: {len(w0)}")
    print(f"worker1 claimed: {len(w1)}")
    print(f"total processed: {total}")
    print(f"errors:          {len(errors)}")
    print(f"double-claimed:  {len(overlap)}  {'<<< RACE!' if overlap else '(none - good)'}")
    print(f"ShotEvents:      {ShotEvent.objects.count()} (expect {N})")
    print(f"PendingShots:    {PendingShot.objects.count()} (expect 0)")
    ok = (
        total == N
        and not errors
        and not overlap
        and ShotEvent.objects.count() == N
        and PendingShot.objects.count() == 0
    )
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
