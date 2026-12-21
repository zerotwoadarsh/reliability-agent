"""Read-only SQL access. Enforced twice: SQL guard here, read-only role in Postgres."""
import re

import psycopg2
import psycopg2.extras

from agent.core.config import env

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|copy|call)\b", re.I
)


def _connect():
    return psycopg2.connect(
        host=env("PG_HOST", "localhost"),
        port=env("PG_PORT", "5433"),
        dbname=env("PG_DB", "sport24"),
        user=env("AGENT_PG_USER", "agent_ro"),
        password=env("AGENT_PG_PASSWORD", "agent_ro_password"),
        connect_timeout=5,
        options="-c default_transaction_read_only=on",
    )


def query(sql: str, params: tuple | None = None, limit: int = 500) -> list[dict]:
    statement = sql.strip().rstrip(";")
    if ";" in statement:
        raise ValueError("Only a single statement is allowed")
    if not re.match(r"^(select|with)\b", statement, re.I) or _FORBIDDEN.search(statement):
        raise ValueError("Only read-only SELECT queries are allowed")

    conn = _connect()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(statement, params)
            return [dict(r) for r in cur.fetchmany(limit)]
    finally:
        conn.close()