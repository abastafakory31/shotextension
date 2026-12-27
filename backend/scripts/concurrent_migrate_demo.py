"""Concurrent-migrations demo: two `manage.py migrate` racing on one PG DB.

Simulates api + realtime + worker containers starting at the same instant
(the entrypoint runs migrate in each). The core-override migrate command
serializes them with a pg advisory lock; without it, two migrators can
race on applied-migrations bookkeeping.

Usage: python backend/scripts/concurrent_migrate_demo.py
"""
import multiprocessing as mp
import os
import subprocess
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "xpistol.settings")
os.environ.setdefault("PGHOST", "127.0.0.1")
os.environ.setdefault("PGPORT", "55432")
os.environ.setdefault("PGDATABASE", "xpistol_mig")
os.environ.setdefault("PGUSER", "xpistol")
os.environ.setdefault("PGPASSWORD", "xpistol")

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def migrator(name, q):
    r = subprocess.run(
        [sys.executable, "manage.py", "migrate", "--noinput", "-v", "1"],
        cwd=BACKEND, capture_output=True, text=True,
        env={**os.environ},
    )
    q.put((name, r.returncode, r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "",
           r.stderr.strip().splitlines()[-1] if r.stderr.strip() else ""))


if __name__ == "__main__":
    ctx = mp.get_context("spawn")  # fresh processes = fresh containers
    q = ctx.Queue()
    procs = [ctx.Process(target=migrator, args=(n, q)) for n in ("api", "realtime", "worker")]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=120)

    ok = True
    for _ in range(3):
        name, rc, out, err = q.get()
        status = "OK" if rc == 0 else f"FAIL rc={rc}"
        print(f"{name:9s} migrate: {status}  |  {out or err}")
        ok = ok and rc == 0

    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
