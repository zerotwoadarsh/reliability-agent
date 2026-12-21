"""Smoke test 2a: warehouse Postgres is reachable."""
import os, sys
from dotenv import load_dotenv
import psycopg2

load_dotenv()
try:
    conn = psycopg2.connect(
        host=os.getenv("PG_HOST", "localhost"), port=os.getenv("PG_PORT", "5433"),
        dbname=os.getenv("PG_DB", "sport24"), user=os.getenv("PG_USER", "dbt_user"),
        password=os.getenv("PG_PASSWORD", "dbt_password"), connect_timeout=5,
    )
    cur = conn.cursor(); cur.execute("select version()")
    print("[PASS] Postgres:", cur.fetchone()[0][:40])
    print("Now run: cd dbt_project && dbt debug --profiles-dir .")
except Exception as e:
    print("[FAIL]", e); sys.exit(1)
