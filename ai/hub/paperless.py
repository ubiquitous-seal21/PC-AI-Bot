"""Paperless-ngx's built-in AI, powered by the Ollama on the gaming PC.

Paperless talks to Ollama itself. The hub signs in, points Paperless at the PC,
and runs a nightly task that wakes the PC, asks Paperless for AI suggestions on
new documents, and saves them. Needs Paperless-ngx 3.0 or newer.
"""
import datetime
import threading
import time

import requests
from flask import Blueprint, jsonify, request, session

import engine as E

DEFAULTS = {"url": "", "username": "", "token": "", "enabled": False, "time": "02:00",
            "days": 7, "max": 50, "rename": False, "create": False,
            "done": [], "last_run": ""}
api = Blueprint("paperless", __name__, url_prefix="/api/paperless")
_config_lock = threading.RLock()


def settings(account_id):
    return {**DEFAULTS, **(E.account_kv_get(account_id, "paperless", {}) or {})}


def _save(account_id, **changes):
    with _config_lock:
        config = {**settings(account_id), **changes}
        E.account_kv_set(account_id, "paperless", config)
    return config


def public(account_id):
    config = settings(account_id)
    shown = {k: config[k] for k in ("url", "username", "enabled", "time", "days", "max",
                                    "rename", "create", "last_run")}
    return {**shown, "signed_in": bool(config["token"])}


def _call(config, method, path, timeout=(5, 30), **kwargs):
    response = requests.request(method, config["url"] + "/api/" + path,
                                headers={"Authorization": "Token " + config["token"]},
                                timeout=timeout, allow_redirects=False, **kwargs)
    if response.status_code == 401:
        raise RuntimeError("Paperless-ngx rejected the sign-in. Sign in again in Settings.")
    return response


def _json(config, method, path, **kwargs):
    return E.check_service_response(_call(config, method, path, **kwargs)).json()


# ---------- sign-in and setup ----------
def sign_in(account_id, url, username, password, code=""):
    """Trade a username and password for an API token. The password is not stored."""
    url = E.clean_service_url("Paperless-ngx", url)
    if not url or not username or not password:
        raise ValueError("Enter the Paperless-ngx address, username and password.")
    body = {"username": username, "password": password}
    if code:
        body["code"] = code
    response = requests.post(url + "/api/token/", json=body, timeout=(5, 30), allow_redirects=False)
    if response.status_code == 400:
        raise ValueError("Paperless-ngx refused the sign-in. Check the username, password "
                         "and, if you use two-factor, the code.")
    token = E.check_service_response(response).json().get("token")
    if not token:
        raise ValueError("Paperless-ngx did not return a token.")
    old = settings(account_id)
    changes = {"url": url, "username": username, "token": token}
    if (old["url"], old["username"]) != (url, username):
        changes.update(done=[], last_run="")
    _save(account_id, **changes)


def sign_out(account_id):
    _save(account_id, username="", token="", enabled=False, done=[], last_run="")


def use_pc_ai(account_id):
    """Turn on Paperless's AI features and point them at the PC's Ollama."""
    config = settings(account_id)
    if not config["token"]:
        raise ValueError("Sign in to Paperless-ngx first.")
    response = _call(config, "GET", "config/")
    if response.status_code == 403:
        raise ValueError("This Paperless-ngx user is not allowed to change its settings. "
                         "Sign in as an administrator.")
    current = E.check_service_response(response).json()[0]
    if "ai_enabled" not in current:
        raise ValueError("This Paperless-ngx has no AI features. Update it to version 3.0 or newer.")
    changes = {"ai_enabled": True, "llm_backend": "ollama", "llm_model": E.TEXT_MODEL,
               "llm_endpoint": E.OLLAMA}
    # Document chat needs an index. Local embeddings keep it working while the PC is off.
    if not current.get("llm_embedding_backend"):
        changes["llm_embedding_backend"] = "huggingface"
    response = _call(config, "PATCH", f"config/{current['id']}/", json=changes)
    if response.status_code == 403:
        raise ValueError("This Paperless-ngx user is not allowed to change its settings. "
                         "Sign in as an administrator.")
    if response.status_code == 400:
        raise ValueError("Paperless-ngx rejected the AI settings: " + response.text[:200])
    E.check_service_response(response)


# ---------- the nightly task ----------
def pending(config):
    """Recently added documents that have not had AI suggestions applied, oldest first."""
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=config["days"])
    done, found, page = set(config["done"]), [], 1
    while len(found) < config["max"]:
        result = _json(config, "GET", "documents/", params={
            "added__gt": since.isoformat(), "ordering": "added", "page": page,
            "page_size": 100, "fields": "id,title"})
        found += [d for d in result["results"] if d["id"] not in done]
        if not result.get("next"):
            break
        page += 1
    return found[:config["max"]]


def _find_or_create(config, kind, name):
    name = str(name).strip()[:128]
    if not name:
        return None
    matches = _json(config, "GET", kind + "/", params={"name__iexact": name})["results"]
    if matches:
        return matches[0]["id"]
    return _json(config, "POST", kind + "/", json={"name": name})["id"]


def apply_suggestions(config, document_id):
    """Ask Paperless's AI about one document and save the answer. Returns what changed."""
    path = f"documents/{document_id}/"
    response = _call(config, "GET", path + "ai_suggestions/", timeout=(5, 600))
    if response.status_code == 400 and "AI is required" in response.text:
        raise LookupError("AI is off in Paperless-ngx. Use \"Use this PC's AI\" in Settings.")
    suggested = E.check_service_response(response).json()
    # Read after the model has answered, so edits made meanwhile are kept.
    document = _json(config, "GET", path)
    changes = {}

    title = str(suggested.get("title") or "").strip()[:128]
    if config["rename"] and title and title != document.get("title"):
        changes["title"] = title

    tags = list(document.get("tags") or [])
    added = list(suggested.get("tags") or [])
    if config["create"]:
        added += [_find_or_create(config, "tags", n)
                  for n in (suggested.get("suggested_tags") or [])[:3]]
    new_tags = [t for t in dict.fromkeys(added) if t and t not in tags]
    if new_tags:
        changes["tags"] = tags + new_tags

    # Only fill blanks: never replace what a person or a Paperless rule chose.
    for field, plural in (("correspondent", "correspondents"), ("document_type", "document_types")):
        if document.get(field):
            continue
        choice = next(iter(suggested.get(plural) or []), None)
        if not choice and config["create"]:
            name = next(iter(suggested.get("suggested_" + plural) or []), None)
            choice = _find_or_create(config, plural, name) if name else None
        if choice:
            changes[field] = choice

    if changes:
        _json(config, "PATCH", path, json=changes)
    return sorted(changes)


def enqueue(account_id):
    if not settings(account_id)["token"]:
        raise ValueError("Sign in to Paperless-ngx in Settings first.")
    active = E.sql("SELECT id FROM runs WHERE kind='paperless' AND account_id=? "
                   "AND status IN ('queued','running')", (account_id,))
    if active:
        return active[0]["id"]
    rid = E.new_run("paperless", "Paperless-ngx AI tagging", account_id=account_id)
    with E._chat_cancel_lock:
        E._chat_cancellations[rid] = threading.Event()
    E.put_job(("paperless", rid))
    return rid


def run(rid):
    with E._chat_cancel_lock:
        cancel = E._chat_cancellations.setdefault(rid, threading.Event())

    def prog(text):
        if not cancel.is_set():
            E.update_run(rid, status="running", detail=text)

    lines = []
    try:
        if cancel.is_set():
            return
        account_id = E.get_run(rid)["account_id"]
        config = settings(account_id)
        prog("Looking for new documents")
        documents = pending(config)
        if not documents:
            E.update_run(rid, status="done", detail="", output="No new documents.")
            return
        failed, in_a_row = 0, 0
        # Only wake the PC once there is something for it to do.
        with E.pc_job(prog, cancel_event=cancel):
            for number, document in enumerate(documents, 1):
                if cancel.is_set():
                    break
                prog(f"Document {number} of {len(documents)}")
                name = str(document.get("title") or document["id"])[:80]
                try:
                    changed = apply_suggestions(config, document["id"])
                except LookupError:
                    raise
                except Exception as e:
                    failed, in_a_row = failed + 1, in_a_row + 1
                    lines.append(f"{name}: failed ({e})")
                    if in_a_row >= 3:
                        raise RuntimeError("Stopped after 3 failures in a row. Last error: " + str(e))
                    continue
                in_a_row = 0
                lines.append(f"{name}: {', '.join(changed) if changed else 'no changes'}")
                with _config_lock:
                    latest = settings(account_id)
                    # A sign-out or a different server must not inherit this progress.
                    if latest["url"] == config["url"] and latest["token"]:
                        _save(account_id, done=(latest["done"] + [document["id"]])[-5000:])
                E.update_run(rid, output="\n".join(lines))
        if cancel.is_set():
            E.update_run(rid, status="cancelled", detail="Stopped by user", output="\n".join(lines))
        else:
            E.update_run(rid, status="error" if failed else "done",
                         detail=f"{failed} documents failed" if failed else "",
                         output="\n".join(lines))
    except Exception as e:
        if cancel.is_set():
            E.update_run(rid, status="cancelled", detail="Stopped by user")
        else:
            E.log("paperless failed:", repr(e))
            E.update_run(rid, status="error", detail=str(e)[:500], output="\n".join(lines))
    finally:
        with E._chat_cancel_lock:
            E._chat_cancellations.pop(rid, None)


def tick(account_id, now):
    """Start tonight's run once, within three hours of the chosen time."""
    config = settings(account_id)
    if not config["enabled"] or not config["token"]:
        return
    hour, minute = map(int, config["time"].split(":"))
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    today = now.date().isoformat()
    if due <= now <= due + datetime.timedelta(hours=3) and config["last_run"] != today:
        enqueue(account_id)
        _save(account_id, last_run=today)


E.job_handlers["paperless"] = run
if tick not in E.tick_hooks:
    E.tick_hooks.append(tick)


# ---------- browser API (the app's guard checks the session) ----------
def _account():
    return session.get("account_id")


def _reply(action):
    try:
        extra = action() or {}
    except (ValueError, RuntimeError) as e:
        return jsonify(ok=False, error=str(e)), 400
    except requests.RequestException:
        return jsonify(ok=False, error="Could not get a good answer from Paperless-ngx. "
                                       "Check its address and logs."), 502
    return jsonify(ok=True, paperless=public(_account()), **extra)


@api.get("")
def status():
    return _reply(lambda: None)


@api.post("/sign-in")
def sign_in_route():
    data = request.get_json(silent=True) or {}
    return _reply(lambda: sign_in(
        _account(), data.get("url", ""), str(data.get("username", "")).strip(),
        str(data.get("password", "")), str(data.get("code", "")).strip()))


@api.post("/sign-out")
def sign_out_route():
    return _reply(lambda: sign_out(_account()))


@api.post("/use-pc-ai")
def use_pc_ai_route():
    return _reply(lambda: use_pc_ai(_account()))


@api.put("/schedule")
def schedule_route():
    data = request.get_json(silent=True) or {}

    def save():
        if data.get("enabled") is True and not settings(_account())["token"]:
            raise ValueError("Sign in to Paperless-ngx in Settings first.")
        _save(_account(), enabled=data.get("enabled") is True,
              time=E.clean_time(data.get("time"), "02:00"),
              days=E.num(data.get("days"), 1, 3650, 7), max=E.num(data.get("max"), 1, 500, 50),
              rename=data.get("rename") is True, create=data.get("create") is True)
    return _reply(save)


@api.post("/run")
def run_route():
    return _reply(lambda: {"id": enqueue(_account())})
