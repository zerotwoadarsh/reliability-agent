import json
import sqlite3
from datetime import datetime, timedelta, timezone

import chromadb
from chromadb.utils import embedding_functions

from agent.core.config import ROOT, env

DB_PATH = ROOT / "data" / "incidents.db"
CHROMA_DIR = ROOT / "chroma_store"
NOTES_DIR = ROOT / "data" / "past_incidents"

# Provisional: calibrate with scripts/test_core.py output. Lower distance = more similar.
MATCH_THRESHOLD = 0.5

_UPDATABLE = {
    "category", "summary", "confidence", "status", "diagnosis",
    "slack_channel", "slack_ts", "business_channel", "business_ts",
    "pr_url", "loop_status",
}


# ---------- SQLite: incident log + feedback ----------
def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL,          -- resolve | detect | prevent
                dag_id TEXT, run_id TEXT, task_id TEXT,
                category TEXT, summary TEXT, confidence REAL,
                status TEXT NOT NULL DEFAULT 'open',   -- open | fix_confirmed | resolved
                diagnosis TEXT,                -- JSON
                slack_channel TEXT, slack_ts TEXT,
                business_channel TEXT, business_ts TEXT
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                incident_id INTEGER NOT NULL REFERENCES incidents(id),
                verdict TEXT NOT NULL,         -- worked | failed
                created_at TEXT NOT NULL
            );
            """
        )
        # migrate a Phase 2 database that predates the business_* columns
        existing = {r["name"] for r in c.execute("PRAGMA table_info(incidents)")}
        for col in ("business_channel", "business_ts", "pr_url", "loop_status"):
            if col not in existing:
                c.execute(f"ALTER TABLE incidents ADD COLUMN {col} TEXT")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_incident(source: str, **fields) -> int:
    diagnosis = fields.pop("diagnosis", None)
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO incidents (created_at, source, dag_id, run_id, task_id, category,
                                      summary, confidence, diagnosis, slack_channel, slack_ts)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _now(), source, fields.get("dag_id"), fields.get("run_id"), fields.get("task_id"),
                fields.get("category"), fields.get("summary"), fields.get("confidence"),
                json.dumps(diagnosis) if diagnosis is not None else None,
                fields.get("slack_channel"), fields.get("slack_ts"),
            ),
        )
        return cur.lastrowid


def update_incident(incident_id: int, **fields) -> None:
    bad = set(fields) - _UPDATABLE
    if bad:
        raise ValueError(f"Cannot update columns: {bad}")
    if isinstance(fields.get("diagnosis"), (dict, list)):
        fields["diagnosis"] = json.dumps(fields["diagnosis"])
    sets = ", ".join(f"{k}=?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE incidents SET {sets} WHERE id=?", (*fields.values(), incident_id))


def get_incident(incident_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
    return dict(row) if row else None


def list_incidents(limit: int = 20) -> list[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def find_recent_incident(dag_id: str, run_id: str, task_id: str, within_seconds: int = 60) -> dict | None:
    """Guards against a callback being delivered twice for the same failure."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat(timespec="seconds")
    with _conn() as c:
        row = c.execute(
            """SELECT * FROM incidents
               WHERE source='resolve' AND dag_id=? AND run_id=? AND task_id=? AND created_at>=?
               ORDER BY id DESC LIMIT 1""",
            (dag_id, run_id, task_id, cutoff),
        ).fetchone()
    return dict(row) if row else None


def unresolved_for_dag(dag_id: str) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM incidents WHERE source='resolve' AND dag_id=? AND status!='resolved' ORDER BY id",
            (dag_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_resolved(incident_id: int) -> None:
    with _conn() as c:
        c.execute("UPDATE incidents SET status='resolved' WHERE id=?", (incident_id,))

def claim_loop(incident_id: int) -> bool:
    """True if this caller may run the loop for the incident (first click, or a retry after a failure)."""
    with _conn() as c:
        cur = c.execute(
            "UPDATE incidents SET loop_status='running' "
            "WHERE id=? AND (loop_status IS NULL OR loop_status='failed')",
            (incident_id,),
        )
        return cur.rowcount == 1

def record_feedback(incident_id: int, verdict: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO feedback (incident_id, verdict, created_at) VALUES (?,?,?)",
            (incident_id, verdict, _now()),
        )
        if verdict == "worked":
            # never overwrite 'resolved' (the DAG may already have succeeded before the click)
            c.execute("UPDATE incidents SET status='fix_confirmed' WHERE id=? AND status='open'", (incident_id,))


# ---------- Chroma: similar past incidents ----------
def _collection():
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    ef = embedding_functions.OpenAIEmbeddingFunction(
        api_key=env("OPENAI_API_KEY", required=True),
        model_name=env("EMBEDDING_MODEL", "text-embedding-3-small"),
    )
    return client.get_or_create_collection(
        name="past_incidents", embedding_function=ef, metadata={"hnsw:space": "cosine"}
    )


def ingest_past_incidents() -> int:
    """(Re)embed every markdown note in data/past_incidents/. Safe to run repeatedly."""
    col = _collection()
    ids, docs, metas = [], [], []
    for f in sorted(NOTES_DIR.glob("*.md")):
        text = f.read_text()
        title = next((ln[2:].strip() for ln in text.splitlines() if ln.startswith("# ")), f.stem)
        ids.append(f.stem)
        docs.append(text)
        metas.append({"title": title, "file": f.name})
    if ids:
        col.upsert(ids=ids, documents=docs, metadatas=metas)
    return len(ids)


def search_similar(query: str, k: int = 3) -> list[dict]:
    col = _collection()
    n = min(k, col.count())
    if n == 0:
        return []
    res = col.query(query_texts=[query], n_results=n)
    return [
        {
            "id": res["ids"][0][i],
            "title": res["metadatas"][0][i]["title"],
            "distance": round(res["distances"][0][i], 3),
            "is_match": res["distances"][0][i] <= MATCH_THRESHOLD,
            "text": res["documents"][0][i],
        }
        for i in range(n)
    ]

def open_detect_incidents(month: str) -> list[dict]:
    """Open Detect incidents for a month like '2026-11' (matched on the stored diagnosis JSON)."""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM incidents WHERE source='detect' AND status!='resolved' AND diagnosis LIKE ?",
            (f'%"month": "{month}"%',),
        ).fetchall()
    return [dict(r) for r in rows]