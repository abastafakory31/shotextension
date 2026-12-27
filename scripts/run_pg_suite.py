"""Run the full Django test suite against embedded PostgreSQL (pgserver).

Sandbox reality: TCP binds on arbitrary ports are blocked, but the
pgserver unix socket works. Django connects with PGHOST=<socket dir>.
The server must stay alive for the whole run, so everything happens in
THIS process (script persists the setup for reuse).
"""
import os
import sys

DATA = "/home/z/my-project/scripts/pgdata"
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "xpistol.settings")
os.environ["PGHOST"] = DATA  # unix socket dir
os.environ["PGPORT"] = "55432"
os.environ["PGUSER"] = "xpistol"
os.environ["PGPASSWORD"] = "xpistol"
os.environ["PGDATABASE"] = "xpistol_test"
os.environ.setdefault("DJANGO_SECRET_KEY", "test-run")

import pgserver

os.makedirs(DATA, exist_ok=True)
db = pgserver.get_server(DATA)  # boots or attaches; socket .s.PGSQL.55432

import psycopg
import time

ROLE_SQL = (
    "DO $do$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='xpistol') "
    "THEN CREATE ROLE xpistol LOGIN PASSWORD 'xpistol' SUPERUSER; END IF; END $do$;"
)

def admin_sql(query):
    with psycopg.connect(
        f"host={DATA} port=55432 dbname=postgres user=postgres", connect_timeout=3
    ) as conn, conn.cursor() as cur:
        cur.execute(query)

for _ in range(30):
    try:
        admin_sql("SELECT 1")
        break
    except Exception:
        time.sleep(1)
else:
    sys.exit("postgres never became reachable on its unix socket")

admin_sql(ROLE_SQL)
print("postgres up (unix socket, port 55432)")

os.chdir("/home/z/my-project/backend")
sys.path.insert(0, "/home/z/my-project/backend")
from django.core.management import execute_from_command_line

sys.exit(execute_from_command_line(["manage.py", "test", "core"]))
