"""One process: FastAPI for Airflow callbacks, Slack Bolt (Socket Mode) for button clicks.

Run from the repo root:   uvicorn agent.app:app --port 8000
(no --reload: it would open the Slack socket twice)
"""
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI
from pydantic import BaseModel
from slack_bolt import App as BoltApp
from slack_bolt.adapter.socket_mode import SocketModeHandler
from agent.modules import detect, loop, resolve

from agent.core import memory
from agent.core.config import env
from agent.modules import resolve
import threading

from agent.modules import loop, resolve

bolt = BoltApp(token=env("SLACK_BOT_TOKEN", required=True))


def _handle_feedback(body, client, verdict: str, reply: str) -> None:
    incident_id = int(body["actions"][0]["value"])
    memory.record_feedback(incident_id, verdict)
    client.chat_postMessage(
        channel=body["channel"]["id"],
        thread_ts=body["message"]["ts"],
        text=reply.format(id=incident_id),
    )


@bolt.action("fix_worked")
@bolt.action("fix_worked")
def on_fix_worked(ack, body, client):
    ack()                                           # Slack needs an answer within 3 seconds
    incident_id = int(body["actions"][0]["value"])
    memory.record_feedback(incident_id, "worked")
    threading.Thread(                               # validation takes a while, so run it off the handler
        target=loop.handle_fix_worked,
        args=(incident_id, body["channel"]["id"], body["message"]["ts"]),
        daemon=True,
    ).start()


@bolt.action("fix_failed")
def on_fix_failed(ack, body, client):
    ack()
    _handle_feedback(body, client, "failed", "Noted. Incident #{id} stays open.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    memory.init_db()
    handler = SocketModeHandler(bolt, env("SLACK_APP_TOKEN", required=True))
    handler.connect()          # non-blocking: runs the socket in background threads
    yield
    handler.close()


app = FastAPI(title="Reliability Agent", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/incidents")
def incidents(limit: int = 10):
    return memory.list_incidents(limit)


class IncidentPayload(BaseModel):
    dag_id: str
    run_id: str
    task_id: str | None = None
    state: str | None = None
    error: str | None = None


@app.post("/incident")
def incident(p: IncidentPayload, background: BackgroundTasks):
    """Airflow failure callback. Returns immediately; diagnosis runs in the background."""
    background.add_task(resolve.handle_failure, p.dag_id, p.run_id, p.task_id, p.error)
    return {"status": "accepted"}


class SuccessPayload(BaseModel):
    dag_id: str
    run_id: str | None = None


@app.post("/dag_success")
def dag_success(p: SuccessPayload, background: BackgroundTasks):
    """A DAG run finished successfully: close open incidents and send the all-clear."""
    background.add_task(resolve.handle_success, p.dag_id, p.run_id)
    return {"status": "accepted"}


class BriefingPayload(BaseModel):
    month: str | None = None        # "2026-11"; empty means the latest month
    dag_id: str | None = None
    run_id: str | None = None


@app.post("/briefing")
def briefing(background: BackgroundTasks, p: BriefingPayload | None = None):
    """Post-load briefing. Returns immediately; the checks and the AI write-up run in the background."""
    p = p or BriefingPayload()
    background.add_task(detect.handle_briefing, p.month, p.dag_id, p.run_id)
    return {"status": "accepted"}