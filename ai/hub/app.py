"""Home AI Hub: web server. Serves the GUI and a small JSON API."""
import datetime
import hashlib
import os
import re
import secrets
import threading
import time

from flask import Flask, g, jsonify, make_response, request, session

import engine as E
import jobqueue as Q
import paperless as P

PASSWORD = os.environ.get("HUB_PASSWORD", "")
if len(PASSWORD) < 8:
    raise SystemExit("Set HUB_PASSWORD in .env (at least 8 characters).")
ACCOUNT_NAME = os.environ.get("HUB_ACCOUNT_NAME", "admin").strip() or "admin"
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "40"))
HUB_STARTED_AT = time.time()

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("HUB_COOKIE_SECURE", "true").lower() in ("1", "true", "yes")
app.config["PERMANENT_SESSION_LIFETIME"] = datetime.timedelta(hours=12)
app.secret_key = hashlib.sha256(("hub-session|" + PASSWORD).encode()).digest()
app.register_blueprint(Q.api)
app.register_blueprint(Q.ui)
app.register_blueprint(P.api)

_fails = {}
_fail_lock = threading.Lock()


def ok(**kw):
    return jsonify({"ok": True, **kw})


def err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


@app.errorhandler(413)
def upload_too_large(_):
    return err(f"Upload exceeds the {MAX_UPLOAD_MB} MB limit.", 413)


@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.path == "/" and getattr(g, "script_nonce", None):
        response.headers["Content-Security-Policy"] = (
            f"script-src 'nonce-{g.script_nonce}'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
    return response


@app.before_request
def guard():
    p = request.path
    if p.startswith("/api/queue/"):
        return None  # bearer token, checked by the queue blueprint
    if p in ("/", "/api/login") or p == "/favicon.ico":
        return None
    account_id = session.get("account_id")
    if not session.get("auth") or not account_id or not E.get_account(account_id):
        session.clear()
        return err("Please log in.", 401)
    if request.method != "GET" and request.headers.get("X-Hub") != "1":
        return err("Bad request.", 403)
    if request.method != "GET" and request.is_json and not isinstance(request.get_json(silent=True), dict):
        return err("Expected a JSON object.")
    return None


@app.get("/")
def index():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"),
              encoding="utf-8") as index_file:
        body = index_file.read()
    nonce = secrets.token_urlsafe(18)
    body = re.sub(r"<script(?=[\s>])", f'<script nonce="{nonce}"', body)
    g.script_nonce = nonce
    return make_response(body)


@app.get("/favicon.ico")
def favicon():
    return ("", 204)


@app.post("/api/login")
def login():
    ip = request.remote_addr or "?"
    with _fail_lock:
        n, until = _fails.get(ip, (0, 0))
        if until > time.time():
            return err("Too many attempts. Wait a minute.", 429)
    raw = request.get_json(silent=True)
    if not isinstance(raw, dict):
        return err("Expected a JSON object.")
    pw = str(raw.get("password", ""))
    name = str(raw.get("username") or raw.get("name") or ACCOUNT_NAME).strip()
    E.ensure_default_account(PASSWORD, ACCOUNT_NAME)
    account = E.verify_account(name, pw)
    if account:
        with _fail_lock:
            _fails.pop(ip, None)
        session.permanent = True
        session["auth"] = True
        session["account_id"] = account["id"]
        session["account_name"] = account["name"]
        return ok(account=account)
    with _fail_lock:
        n += 1
        _fails[ip] = (n, time.time() + 60 if n >= 5 else 0)
    time.sleep(1)
    return err("Wrong password.", 401)


@app.post("/api/logout")
def logout():
    session.clear()
    return ok()


def current_account_id():
    return session.get("account_id")


@app.get("/api/accounts")
def accounts():
    return jsonify({"ok": True, "accounts": E.list_accounts(),
                    "current": current_account_id()})


@app.post("/api/accounts")
def create_account():
    raw = request.get_json(silent=True) or {}
    try:
        account = E.create_account(raw.get("name", ""), raw.get("password", ""))
        return ok(account=account)
    except ValueError as e:
        return err(str(e))


@app.post("/api/accounts/<int:aid>/switch")
def switch_account(aid):
    account = E.get_account(aid)
    if not account:
        return err("Account not found.", 404)
    raw = request.get_json(silent=True) or {}
    if not E.verify_account(account["name"], str(raw.get("password", ""))):
        return err("Wrong account password.", 401)
    session["account_id"] = account["id"]
    session["account_name"] = account["name"]
    return ok(account=account)


@app.get("/api/state")
def state():
    aid = current_account_id()
    general = E.account_kv_get(aid, "general", {}) if aid is not None else {}
    return jsonify({"account": E.get_account(aid),
                    "accounts": E.list_accounts(),
                    "briefing": E.get_briefing_settings(aid),
                    "night_window": E.get_night_window(aid),
                    "services": E.public_services(aid),
                    "general": {"recipients": ", ".join(E.get_recipients(aid)) if (E.MAIL_TO or general.get("recipients")) else ""},
                    "presets": E.get_presets(aid), "schedules": E.get_schedules(aid),
                    "status": E.system_status(aid),
                    "job_queue": {**Q.counts(), "worker_online": Q.worker_online(),
                                  "worker_seen": Q._worker_seen or None},
                    "recent_errors": E.recent_errors(aid),
                    "uploads_mb": MAX_UPLOAD_MB,
                    "hub_started_at": HUB_STARTED_AT})


@app.delete("/api/recent-errors")
def clear_recent_errors():
    E.clear_recent_errors(current_account_id())
    return ok()


@app.put("/api/briefing/settings")
def put_briefing():
    try:
        return ok(settings=E.save_briefing_settings(request.get_json(silent=True) or {}, current_account_id()))
    except ValueError as e:
        return err(str(e))


@app.put("/api/general")
def put_general():
    try:
        return ok(general=E.save_general(request.get_json(silent=True) or {}, current_account_id()))
    except ValueError as e:
        return err(str(e))


@app.put("/api/services")
def put_services():
    try:
        return ok(services=E.save_services(request.get_json(silent=True) or {}, current_account_id()))
    except ValueError as e:
        return err(str(e))


@app.put("/api/night-window")
def put_night_window():
    try:
        return ok(night_window=E.save_night_window(
            request.get_json(silent=True) or {}, current_account_id()))
    except ValueError as e:
        return err(str(e))


@app.post("/api/briefing/build")
def build():
    return ok(id=E.enqueue_briefing(account_id=current_account_id()))


@app.get("/api/runs")
def runs():
    return jsonify(E.list_runs(request.args.get("kind"), 60, current_account_id()))


@app.delete("/api/runs")
def clear_run_history():
    E.clear_run_history(current_account_id())
    return ok()


@app.get("/api/runs/<int:rid>")
def one_run(rid):
    r = E.get_run(rid, current_account_id())
    return jsonify(r) if r else err("Not found", 404)


@app.post("/api/runs/<int:rid>/send")
def send_run(rid):
    try:
        r = E.get_run(rid, current_account_id())
        if not r:
            return err("Not found", 404)
        E.send_briefing(rid)
        return ok()
    except Exception as e:
        return err(str(e))


@app.post("/api/runs/<int:rid>/cancel")
def cancel_run(rid):
    try:
        run = E.get_run(rid, current_account_id())
        if run and run["kind"] in ("chat", "task", "paperless"):
            E.cancel_ai_run(rid, current_account_id())
        else:
            E.cancel_briefing(rid, current_account_id())
        return ok(id=rid, status="cancelled")
    except LookupError as e:
        return err(str(e), 404)
    except RuntimeError as e:
        return err(str(e), 409)


@app.post("/api/chat/<int:rid>/cancel")
def cancel_chat(rid):
    try:
        E.cancel_ai_run(rid, current_account_id())
        return ok(id=rid, status="cancelled")
    except LookupError as e:
        return err(str(e), 404)
    except RuntimeError as e:
        return err(str(e), 409)


@app.post("/api/task")
def task():
    f = request.form
    urls = [u for u in (f.get("urls", "")).splitlines() if u.strip()]
    files = [(os.path.basename(x.filename or "file"), x.read()) for x in request.files.getlist("files")]
    note = f.get("note", "")
    services = [s for s in f.getlist("services") if s]
    destinations = [s for s in f.getlist("destinations") if s]
    native_apps = [s for s in f.getlist("native_apps") if s]
    immich_jobs = [s for s in f.getlist("immich_jobs") if s]
    if not (urls or files or note.strip()):
        return err("Add a link, a file or some text first.")
    try:
        rid = E.enqueue_task(f.get("preset_id", "ask"), note, urls, files, f.get("email") == "1",
                             account_id=current_account_id(), services=services,
                             destinations=destinations, nextcloud_path=f.get("nextcloud_path", ""),
                             native_apps=native_apps, immich_jobs=immich_jobs,
                             run_local_ai=f.get("run_local_ai", "1") != "0")
        return ok(id=rid)
    except ValueError as e:
        return err(str(e))


@app.post("/api/presets")
def preset_save():
    try:
        return ok(preset=E.save_preset(request.get_json(silent=True) or {}, current_account_id()))
    except ValueError as e:
        return err(str(e))


@app.delete("/api/presets/<pid>")
def preset_delete(pid):
    try:
        E.delete_preset(pid, current_account_id())
        return ok()
    except ValueError as e:
        return err(str(e))


@app.post("/api/schedules")
def schedule_save():
    try:
        return ok(schedule=E.save_schedule(request.get_json(silent=True) or {}, current_account_id()))
    except (ValueError, KeyError) as e:
        return err(str(e))


@app.delete("/api/schedules/<sid>")
def schedule_delete(sid):
    E.delete_schedule(sid, current_account_id())
    return ok()


@app.post("/api/email/test")
def email_test():
    try:
        E.send_email("Home AI Hub: test email", "If you can read this, email delivery works.",
                     account_id=current_account_id())
        return ok()
    except Exception as e:
        return err(str(e))


@app.post("/api/pc/wake")
def pc_wake():
    try:
        return ok(**E.wake_pc())
    except Exception as e:
        return err(str(e))


@app.post("/api/pc/off")
def pc_off():
    if E.power_off_pc():
        return ok()
    return err("Could not power off the PC. Check SSH, PC address, and power-off configuration.", 502)


@app.put("/api/pc/pause")
def pc_pause():
    raw = request.get_json(silent=True) or {}
    if not isinstance(raw.get("paused"), bool):
        return err("Paused must be a boolean.")
    return ok(paused=E.set_paused(raw["paused"]))


@app.put("/api/pc/auto-poweroff")
def pc_auto_poweroff():
    raw = request.get_json(silent=True) or {}
    if not isinstance(raw.get("disabled"), bool):
        return err("Disabled must be a boolean.")
    return ok(disabled=E.set_auto_poweroff_disabled(raw["disabled"]))



@app.post("/api/chat")
def chat():
    raw = request.get_json(silent=True) or {}
    try:
        rid = E.enqueue_chat(raw.get("message", ""), current_account_id(), raw.get("history"))
        return ok(id=rid)
    except (RuntimeError, ValueError) as e:
        return err(str(e), 409 if isinstance(e, RuntimeError) else 400)


def main():
    from waitress import serve
    E.init()
    Q.init()
    for fn in (E.worker_loop, E.scheduler_loop, E.idle_loop, E.health_loop, Q.loop):
        threading.Thread(target=fn, daemon=True).start()
    E.log("hub started on port", os.environ.get("PORT", "8088"))
    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8088")), threads=8)


if __name__ == "__main__":
    main()
