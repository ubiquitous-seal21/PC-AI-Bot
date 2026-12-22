"""Durable job queue. A worker on the PC pulls jobs; the server never connects to it.

queued -> running -> done / failed. A running job whose heartbeat stops is requeued,
and after MAX_FAILURES it is marked failed and an ntfy alert is sent.
"""
import datetime
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid

import requests
from flask import Blueprint, jsonify, request

import engine as E

TOKEN = E.env("QUEUE_TOKEN")
NTFY_URL = E.env("NTFY_URL")  # full topic URL, e.g. http://ntfy.lan/ai-queue
NTFY_TOKEN = E.env("NTFY_TOKEN")
HEARTBEAT_TIMEOUT = int(E.env("QUEUE_HEARTBEAT_TIMEOUT", "60"))
WAKE_HOUR = int(E.env("QUEUE_WAKE_HOUR", "2"))
WAKE_WINDOW_HOURS = 3
BATCH_SIZE = int(E.env("QUEUE_BATCH_SIZE", "20"))
MAX_FAILURES = 3
WORKER_ONLINE_SECONDS = 60
WAKE_RETRY_SECONDS = 120
JOB_TYPES = ("dummy",)

_db = sqlite3.connect(os.path.join(E.DATA, "jobs.db"), check_same_thread=False)
_db.row_factory = sqlite3.Row
_lock = threading.RLock()
_db.execute("""
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, payload TEXT NOT NULL,
  urgent INTEGER NOT NULL, status TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, lease TEXT, heartbeat REAL, finished REAL,
  result TEXT, error TEXT)""")
_db.commit()

_worker_seen = 0.0
_last_wake = 0.0


def _query(query, args=()):
    with _lock:
        cur = _db.execute(query, args)
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        _db.commit()
        return rows


def submit(job_type, payload=None, urgent=False, now=None):
    if job_type not in JOB_TYPES:
        raise ValueError("Unknown job type.")
    with _lock:
        cur = _db.execute(
            "INSERT INTO jobs(type,payload,urgent,status,created) VALUES(?,?,?,'queued',?)",
            (job_type, json.dumps(payload or {}), int(bool(urgent)), now or time.time()))
        _db.commit()
        return cur.lastrowid


def get(job_id):
    rows = _query("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not rows:
        return None
    job = rows[0]
    job.pop("lease")
    for key in ("payload", "result"):
        job[key] = json.loads(job[key]) if job[key] is not None else None
    return job


def claim(now=None):
    """Lease the next queued job (urgent first, then oldest), or return None."""
    global _worker_seen
    now = now or time.time()
    _worker_seen = now
    if E.state["paused"]:
        return None
    with _lock:
        rows = _query("SELECT id,type,payload FROM jobs WHERE status='queued' "
                      "ORDER BY urgent DESC, id LIMIT 1")
        if not rows:
            return None
        job = rows[0]
        lease = uuid.uuid4().hex
        _query("UPDATE jobs SET status='running', lease=?, heartbeat=? WHERE id=?",
               (lease, now, job["id"]))
    return {"id": job["id"], "type": job["type"], "payload": json.loads(job["payload"]), "lease": lease}


def heartbeat(job_id, lease, now=None):
    """False means the worker no longer owns the job and must stop working on it."""
    global _worker_seen
    now = now or time.time()
    _worker_seen = now
    with _lock:
        if not _owned(job_id, lease):
            return False
        _query("UPDATE jobs SET heartbeat=? WHERE id=?", (now, job_id))
    return True


def _owned(job_id, lease):
    return bool(_query("SELECT id FROM jobs WHERE id=? AND lease=? AND status='running'", (job_id, lease)))


def complete(job_id, lease, result=None):
    with _lock:
        # A repeat of an accepted result (the reply got lost) is still a success.
        if _query("SELECT id FROM jobs WHERE id=? AND lease=? AND status='done'", (job_id, lease)):
            return True
        if not _owned(job_id, lease):
            return False
        _query("UPDATE jobs SET status='done', result=?, error=NULL, finished=? WHERE id=?",
               (json.dumps(result), time.time(), job_id))
    return True


def release(job_id, lease):
    """Hand a job back without counting a failure (worker stopping on purpose)."""
    with _lock:
        if not _owned(job_id, lease):
            return False
        _query("UPDATE jobs SET status='queued', lease=NULL WHERE id=?", (job_id,))
    return True


def fail(job_id, lease, error):
    with _lock:
        if not _owned(job_id, lease):
            return False
        final = _record_failure(job_id, str(error)[:2000])
    if final:
        alert(final)
    return True


def _record_failure(job_id, error):
    """Requeue or give up. Returns the alert text when the job is finally failed."""
    job = _query("SELECT type,failures FROM jobs WHERE id=?", (job_id,))[0]
    failures = job["failures"] + 1
    done = failures >= MAX_FAILURES
    _query("UPDATE jobs SET status=?, failures=?, error=?, lease=NULL, finished=? WHERE id=?",
           ("failed" if done else "queued", failures, error, time.time() if done else None, job_id))
    return f"Job {job_id} ({job['type']}) failed {failures} times: {error[:300]}" if done else None


def requeue_stale(now=None):
    now = now or time.time()
    alerts = []
    with _lock:
        for row in _query("SELECT id FROM jobs WHERE status='running' AND heartbeat<?",
                          (now - HEARTBEAT_TIMEOUT,)):
            alerts.append(_record_failure(row["id"], "Worker heartbeat stopped."))
    for message in alerts:
        if message:
            alert(message)


def alert(message):
    E.log(message)
    if not NTFY_URL:
        return
    headers = {"Title": "AI job failed"}
    if NTFY_TOKEN:
        headers["Authorization"] = "Bearer " + NTFY_TOKEN
    try:
        requests.post(NTFY_URL, data=message.encode(), headers=headers, timeout=10).raise_for_status()
    except requests.RequestException as e:
        E.log("ntfy alert failed:", repr(e))


def wake_due(now=None):
    """Urgent jobs wake at once; the rest wait for the night window or a full batch."""
    now = now or datetime.datetime.now()
    queued = _query("SELECT urgent,created FROM jobs WHERE status='queued'")
    if not queued:
        return False
    if len(queued) >= BATCH_SIZE or any(j["urgent"] for j in queued):
        return True
    night = now.replace(hour=WAKE_HOUR, minute=0, second=0, microsecond=0)
    return (night <= now < night + datetime.timedelta(hours=WAKE_WINDOW_HOURS)
            and any(j["created"] < night.timestamp() for j in queued))


def worker_online(now=None):
    return (now or time.time()) - _worker_seen < WORKER_ONLINE_SECONDS


def blocks_poweroff():
    """Stops the hub's idle shutdown from cutting power under the worker."""
    if _query("SELECT id FROM jobs WHERE status='running' LIMIT 1"):
        return True
    return (not E.state["paused"] and worker_online()
            and bool(_query("SELECT id FROM jobs WHERE status='queued' LIMIT 1")))


def tick():
    global _last_wake
    requeue_stale()
    if E.state["paused"] or worker_online() or time.time() - _last_wake < WAKE_RETRY_SECONDS:
        return
    if wake_due():
        _last_wake = time.time()
        E.log("queue: sending Wake-on-LAN")
        E.send_magic()


def init():
    # The server may have been down; give running jobs a fresh heartbeat window.
    _query("UPDATE jobs SET heartbeat=? WHERE status='running'", (time.time(),))
    if blocks_poweroff not in E.power_blockers:
        E.power_blockers.append(blocks_poweroff)


def loop():
    while True:
        try:
            tick()
        except Exception as e:
            E.log("queue error:", repr(e))
        time.sleep(min(10, HEARTBEAT_TIMEOUT / 2))


# ---------- HTTP API (bearer token, separate from the browser login) ----------
api = Blueprint("queue", __name__, url_prefix="/api/queue")


@api.before_request
def check_token():
    if len(TOKEN) < 16:
        return jsonify(error="Set QUEUE_TOKEN (16+ characters) to enable the queue."), 503
    given = request.headers.get("Authorization", "")
    if not hmac.compare_digest(given.encode(), f"Bearer {TOKEN}".encode()):
        return jsonify(error="Bad token."), 401
    return None


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _owned_reply(accepted):
    return (jsonify(ok=True), 200) if accepted else (jsonify(error="Lease lost."), 409)


@api.post("/jobs")
def submit_route():
    data = _body()
    payload, urgent = data.get("payload", {}), data.get("urgent", False)
    if not isinstance(payload, dict) or not isinstance(urgent, bool):
        return jsonify(error="payload must be an object and urgent a boolean."), 400
    try:
        return jsonify(id=submit(data.get("type"), payload, urgent)), 201
    except ValueError as e:
        return jsonify(error=str(e)), 400


@api.get("/jobs/<int:job_id>")
def status_route(job_id):
    job = get(job_id)
    return jsonify(job) if job else (jsonify(error="Not found."), 404)


@api.post("/claim")
def claim_route():
    job = claim()
    return jsonify(job) if job else ("", 204)


@api.post("/jobs/<int:job_id>/heartbeat")
def heartbeat_route(job_id):
    return _owned_reply(heartbeat(job_id, str(_body().get("lease", ""))))


@api.post("/jobs/<int:job_id>/complete")
def complete_route(job_id):
    data = _body()
    return _owned_reply(complete(job_id, str(data.get("lease", "")), data.get("result")))


@api.post("/jobs/<int:job_id>/fail")
def fail_route(job_id):
    data = _body()
    return _owned_reply(fail(job_id, str(data.get("lease", "")), data.get("error", "Unknown error")))


@api.post("/jobs/<int:job_id>/release")
def release_route(job_id):
    return _owned_reply(release(job_id, str(_body().get("lease", ""))))
