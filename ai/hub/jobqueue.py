"""Durable job queue. A worker on the PC pulls jobs; the server never connects to it.

queued -> running -> done / failed. A running job whose heartbeat stops is requeued,
and after MAX_FAILURES it is marked failed and an ntfy alert is sent.
"""
import datetime
import base64
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid

import requests
from flask import Blueprint, jsonify, request, session

import engine as E
import jobkinds as K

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
JOB_TYPES = ("dummy", "ask", "immich_describe", "task", "linkding_tag")
RETRY_DELAY = 600
ALERT_GAP = 600

_db = sqlite3.connect(os.path.join(E.DATA, "jobs.db"), check_same_thread=False)
_db.row_factory = sqlite3.Row
_lock = threading.RLock()
_db.execute("""
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, payload TEXT NOT NULL,
  urgent INTEGER NOT NULL, status TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, lease TEXT, heartbeat REAL, finished REAL,
  result TEXT, error TEXT)""")
_columns = {r["name"] for r in _db.execute("PRAGMA table_info(jobs)")}
for _name, _kind in (("title", "TEXT"), ("key", "TEXT"), ("account_id", "INTEGER"),
                     ("not_before", "REAL NOT NULL DEFAULT 0"), ("progress", "TEXT")):
    if _name not in _columns:
        _db.execute(f"ALTER TABLE jobs ADD COLUMN {_name} {_kind}")
_db.commit()

_worker_seen = 0.0
_last_wake = 0.0
_last_alert = 0.0


def _query(query, args=()):
    with _lock:
        cur = _db.execute(query, args)
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        _db.commit()
        return rows


def submit(job_type, payload=None, urgent=False, now=None, title=None, key=None, account_id=None):
    if job_type not in JOB_TYPES:
        raise ValueError("Unknown job type.")
    with _lock:
        if key and _query("SELECT id FROM jobs WHERE key=? LIMIT 1", (key,)):
            return None
        cur = _db.execute(
            "INSERT INTO jobs(type,payload,urgent,status,created,title,key,account_id) "
            "VALUES(?,?,?,'queued',?,?,?,?)",
            (job_type, json.dumps(payload or {}), int(bool(urgent)), now or time.time(),
             title or job_type, key, account_id))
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
    while True:
        with _lock:
            rows = _query("SELECT id,type,payload FROM jobs WHERE status='queued' AND not_before<=? "
                          "ORDER BY urgent DESC, id LIMIT 1", (now,))
            if not rows:
                return None
            job = rows[0]
            lease = uuid.uuid4().hex
            _query("UPDATE jobs SET status='running', lease=?, heartbeat=? WHERE id=?",
                   (lease, now, job["id"]))
        started = time.time()
        try:
            kind, payload, skip = K.prepare(job["type"], json.loads(job["payload"]))
        except Exception as e:
            # Often a service that is briefly down, so wait before trying again.
            fail(job["id"], lease, f"Could not prepare the job: {e}", delay=RETRY_DELAY)
            continue
        if skip is not None:
            complete(job["id"], lease, skip, apply=False)
            continue
        # Collecting files can take a while; start the heartbeat clock afresh.
        if not heartbeat(job["id"], lease, now=now + time.time() - started):
            continue
        return {"id": job["id"], "type": kind, "payload": payload, "lease": lease}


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


def complete(job_id, lease, result=None, apply=True):
    if apply and heartbeat(job_id, lease):
        job = _query("SELECT type,payload FROM jobs WHERE id=?", (job_id,))[0]
        try:
            result = K.apply(job["type"], json.loads(job["payload"]), result)
        except Exception as e:
            return fail(job_id, lease, f"Could not save the result: {e}", delay=RETRY_DELAY)
    with _lock:
        # A repeat of an accepted result (the reply got lost) is still a success.
        if _query("SELECT id FROM jobs WHERE id=? AND lease=? AND status='done'", (job_id, lease)):
            return True
        if not _owned(job_id, lease):
            return False
        _query("UPDATE jobs SET status='done', result=?, progress=NULL, error=NULL, finished=? WHERE id=?",
               (json.dumps(result), time.time(), job_id))
    return True


def release(job_id, lease):
    """Hand a job back without counting a failure (worker stopping on purpose)."""
    with _lock:
        if not _owned(job_id, lease):
            return False
        _query("UPDATE jobs SET status='queued', lease=NULL, progress=NULL WHERE id=?", (job_id,))
    return True


def fail(job_id, lease, error, delay=0):
    with _lock:
        if not _owned(job_id, lease):
            return False
        final = _record_failure(job_id, str(error)[:2000])
        _query("UPDATE jobs SET not_before=? WHERE id=?", (time.time() + delay, job_id))
    if final:
        alert(final)
    return True


def _record_failure(job_id, error):
    """Requeue or give up. Returns the alert text when the job is finally failed."""
    job = _query("SELECT type,failures FROM jobs WHERE id=?", (job_id,))[0]
    failures = job["failures"] + 1
    done = failures >= MAX_FAILURES
    _query("UPDATE jobs SET status=?, failures=?, error=?, lease=NULL, finished=?, progress=NULL WHERE id=?",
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
    global _last_alert
    E.log(message)
    # One push per gap: a service being down must not send a hundred of them.
    if not NTFY_URL or time.time() - _last_alert < ALERT_GAP:
        return
    _last_alert = time.time()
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
    queued = _query("SELECT urgent,created FROM jobs WHERE status='queued' AND not_before<=?",
                    (now.timestamp(),))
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


def counts():
    found = {r["status"]: r["n"] for r in _query("SELECT status,COUNT(*) n FROM jobs GROUP BY status")}
    return {name: found.get(name, 0) for name in ("queued", "running", "done", "failed")}


def list_jobs(account_id, limit=100):
    """Jobs this account may see: its own plus those submitted with the API token."""
    return _query("SELECT id,title,status,urgent,failures,created,finished,result,progress,error FROM jobs "
                  "WHERE account_id=? OR account_id IS NULL "
                  "ORDER BY status='running' DESC, status='failed' DESC, id DESC LIMIT ?",
                  (account_id, limit))


def retry(job_id, account_id):
    with _lock:
        _query("UPDATE jobs SET status='queued', failures=0, error=NULL, progress=NULL, finished=NULL, not_before=0, "
               "urgent=1 WHERE id=? AND status='failed' AND (account_id=? OR account_id IS NULL)",
               (job_id, account_id))


def delete(job_id, account_id):
    _query("DELETE FROM jobs WHERE id=? AND status!='running' AND (account_id=? OR account_id IS NULL)",
           (job_id, account_id))


def run_waiting_now(account_id):
    _query("UPDATE jobs SET urgent=1, not_before=0 WHERE status='queued' "
           "AND (account_id=? OR account_id IS NULL)", (account_id,))


def scan_immich(account_id, urgent=False, now=None):
    """Queue a description job for each new, undescribed photo. Returns how many."""
    settings = K.night_settings(account_id)
    config = E.get_services(account_id).get("immich") or {}
    if not config.get("api_key"):
        raise ValueError("Connect Immich on the System tab first.")
    now = now or time.time()
    since = min(settings["since"] or now, now - settings["days"] * 86400)
    added = 0
    for asset in K.new_photos(config, since):
        if added >= settings["max"]:
            break
        if submit("immich_describe", {"account_id": account_id, "asset_id": asset["id"]}, urgent,
                  title="Describe " + str(asset.get("originalFileName") or asset["id"])[:80],
                  key=f"immich:{account_id}:{asset['id']}", account_id=account_id):
            added += 1
    else:
        # Everything up to now is covered. When capped, keep the old start so nothing is skipped.
        settings["since"] = now - 86400
        K.save_night_settings(account_id, settings)
    return added


def queue_schedule(schedule, account_id):
    """Put one run of a Scheduled task on the queue, waking the PC for it."""
    preset = next((p for p in E.get_presets(account_id) if p["id"] == schedule["preset_id"]), None)
    if not preset:
        raise ValueError("This task's preset no longer exists.")
    return submit("task", {
        "account_id": account_id, "title": schedule["name"], "instruction": preset["instruction"],
        "note": schedule.get("note", ""), "services": schedule.get("services", []),
        "urls": schedule.get("urls", []),
        "destinations": schedule.get("destinations", []),
        "nextcloud_path": schedule.get("nextcloud_path", ""),
        "trilium_query": schedule.get("trilium_query", ""), "email": schedule.get("email", False),
    }, urgent=True, title=schedule["name"], account_id=account_id)


def scan_linkding(account_id, urgent=False, limit=100):
    added = 0
    for bookmark in K.untagged_bookmarks(account_id):
        if added >= limit:
            break
        if submit("linkding_tag", {"account_id": account_id, "bookmark_id": bookmark["id"]}, urgent,
                  title="Tag " + str(bookmark.get("title") or bookmark["url"])[:80],
                  key=f"linkding:{account_id}:{bookmark['id']}", account_id=account_id):
            added += 1
    return added


def nightly(now=None):
    """Look for new photos half an hour before the night wake."""
    now = now or datetime.datetime.now()
    start = now.replace(hour=WAKE_HOUR, minute=0, second=0, microsecond=0) - datetime.timedelta(minutes=30)
    if not start <= now < start + datetime.timedelta(hours=2):
        return
    today = now.date().isoformat()
    for account in E.list_accounts():
        aid = account["id"]
        for name, settings, scan in (("immich", K.night_settings, scan_immich),
                                     ("linkding", K.linkding_settings, scan_linkding)):
            if not settings(aid)["enabled"] or E.account_kv_get(aid, name + "_scanned") == today:
                continue
            try:
                E.log("queue: nightly", name, "check added", scan(aid), "jobs")
                E.account_kv_set(aid, name + "_scanned", today)
            except Exception as e:
                E.log("nightly", name, "check failed:", repr(e))


def tick():
    global _last_wake
    requeue_stale()
    if not E.state["paused"]:
        nightly()
    if E.state["paused"] or worker_online() or time.time() - _last_wake < WAKE_RETRY_SECONDS:
        return
    if wake_due():
        _last_wake = time.time()
        E.log("queue: sending Wake-on-LAN")
        E.send_magic()


def init():
    E.queue_schedule = queue_schedule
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


# ---------- dashboard (browser login; the app's guard checks the session) ----------
ui = Blueprint("queue_ui", __name__, url_prefix="/api/jobs")


def _account():
    return session.get("account_id")


@ui.get("")
def ui_list():
    return jsonify(ok=True, jobs=list_jobs(_account()), counts=counts(),
                   night=K.night_settings(_account()), linkding=_public_linkding(), enabled=len(TOKEN) >= 16,
                   worker_seen=_worker_seen or None)


@ui.post("")
def ui_ask():
    form_upload = not request.is_json
    data = request.form if form_upload else (request.get_json(silent=True) or {})
    prompt = str(data.get("prompt", data.get("note", ""))).strip()[:8000]
    if not prompt:
        return jsonify(ok=False, error="Enter a question or task."), 400
    raw_urls = data.getlist("urls") if form_upload else data.get("urls", [])
    if form_upload:
        raw_urls = [url for entry in raw_urls for url in entry.splitlines()]
    services = data.getlist("services") if form_upload else data.get("services", [])
    destinations = data.getlist("destinations") if form_upload else data.get("destinations", [])
    native_apps = data.getlist("native_apps") if form_upload else data.get("native_apps", [])
    immich_jobs = data.getlist("immich_jobs") if form_upload else data.get("immich_jobs", [])
    if not isinstance(raw_urls, list) or any(not isinstance(url, str) for url in raw_urls):
        return jsonify(ok=False, error="Queue links must be a list of text URLs."), 400
    if not isinstance(services, list) or any(service not in E.SERVICE_NAMES for service in services):
        return jsonify(ok=False, error="Select valid AI service sources."), 400
    queue_destinations = ("homeassistant", "nextcloud", "trilium")
    if not isinstance(destinations, list) or any(target not in queue_destinations for target in destinations):
        return jsonify(ok=False, error="The PC queue supports Home Assistant, Nextcloud, and Trilium results."), 400
    if native_apps or immich_jobs:
        return jsonify(ok=False, error="App-native AI actions are available with Run now or Schedule on the hub, not in the PC queue."), 400
    urls = list(dict.fromkeys(url.strip() for url in raw_urls if url.strip()))[:5]
    services = list(dict.fromkeys(services))
    destinations = list(dict.fromkeys(destinations))
    account_id = _account()
    configured = E.public_services(account_id)
    for service in set(services + destinations):
        if not configured[service]["configured"]:
            return jsonify(ok=False, error=f"{E.service_label(service)} is not configured in Settings."), 400
    nextcloud_path = str(data.get("nextcloud_path", "")).strip()
    if "nextcloud" in services and not nextcloud_path:
        return jsonify(ok=False, error="Enter a Nextcloud source folder."), 400
    if "nextcloud" in destinations and not E.get_services(account_id).get("nextcloud", {}).get("output_folder"):
        return jsonify(ok=False, error="Set the Nextcloud result folder in Settings."), 400
    if "trilium" in destinations and not E.get_services(account_id).get("trilium", {}).get("parent_note_id"):
        return jsonify(ok=False, error="Set the Trilium parent note ID in Settings."), 400
    preset_id = str(data.get("preset_id", "ask"))
    preset = next((p for p in E.get_presets(account_id) if p["id"] == preset_id), None)
    if not preset:
        return jsonify(ok=False, error="Choose an available instruction preset."), 400
    files = []
    total_bytes = 0
    if form_upload:
        for upload in request.files.getlist("files"):
            if not upload.filename:
                continue
            content = upload.read()
            total_bytes += len(content)
            if total_bytes > 15 * 1024 * 1024:
                return jsonify(ok=False, error="PC queue attachments must total 15 MB or less."), 413
            files.append({"name": os.path.basename(upload.filename),
                          "data": base64.b64encode(content).decode("ascii")})
    title = "Ask: " + prompt.splitlines()[0][:60]
    payload = {
        "account_id": account_id, "title": title, "instruction": preset["instruction"],
        "note": prompt, "urls": urls, "files": files, "services": services,
        "destinations": destinations, "nextcloud_path": nextcloud_path,
        "trilium_query": prompt, "email": data.get("email") == "1" if form_upload else data.get("email") is True,
    }
    urgent = data.get("urgent") in ("1", "true", "True") if form_upload else data.get("urgent") is True
    jid = submit("task", payload, urgent,
                 title=title, account_id=account_id)
    return jsonify(ok=True, id=jid)


@ui.put("/night")
def ui_night():
    data = request.get_json(silent=True) or {}
    settings = K.night_settings(_account())
    settings.update(enabled=data.get("enabled") is True, days=E.num(data.get("days"), 1, 3650, 2),
                    max=E.num(data.get("max"), 1, 1000, 100))
    K.save_night_settings(_account(), settings)
    return jsonify(ok=True, night=settings)


@ui.post("/scan")
def ui_scan():
    try:
        return jsonify(ok=True, added=scan_immich(_account(), urgent=True))
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400


def _public_linkding():
    saved = K.linkding_settings(_account())
    return {"url": saved["url"], "enabled": saved["enabled"], "configured": bool(saved["token"])}


@ui.put("/linkding")
def ui_linkding():
    data = request.get_json(silent=True) or {}
    old = K.linkding_settings(_account())
    try:
        url = E.clean_service_url("Linkding", data.get("url", ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    # Never send a saved token to a different address.
    token = str(data.get("token", "")).strip() or (old["token"] if url == old["url"] else "")
    if url and not token:
        return jsonify(ok=False, error="Enter the Linkding API token."), 400
    E.account_kv_set(_account(), "linkding",
                     {"url": url, "token": token if url else "", "enabled": bool(url) and data.get("enabled") is True})
    return jsonify(ok=True, linkding=_public_linkding())


@ui.post("/linkding/scan")
def ui_linkding_scan():
    try:
        return jsonify(ok=True, added=scan_linkding(_account(), urgent=True, limit=5))
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400


@ui.post("/schedule/<sid>")
def ui_run_schedule(sid):
    schedule = next((s for s in E.get_schedules(_account()) if s["id"] == sid), None)
    if not schedule or not schedule.get("queue"):
        return jsonify(ok=False, error="That task is not set to use the queue."), 400
    try:
        return jsonify(ok=True, id=queue_schedule(schedule, _account()))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400


@ui.post("/run-now")
def ui_run_now():
    run_waiting_now(_account())
    return jsonify(ok=True)


@ui.post("/<int:job_id>/retry")
def ui_retry(job_id):
    retry(job_id, _account())
    return jsonify(ok=True)


@ui.delete("/<int:job_id>")
def ui_delete(job_id):
    delete(job_id, _account())
    return jsonify(ok=True)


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


@api.post("/jobs/<int:job_id>/progress")
def progress_route(job_id):
    data = _body()
    progress = data.get("progress")
    if not isinstance(progress, str):
        return jsonify(error="Progress must be text."), 400
    with _lock:
        if not _owned(job_id, str(data.get("lease", ""))):
            return jsonify(error="Lease lost."), 409
        _query("UPDATE jobs SET progress=? WHERE id=?", (progress[-30000:], job_id))
    return jsonify(ok=True)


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
