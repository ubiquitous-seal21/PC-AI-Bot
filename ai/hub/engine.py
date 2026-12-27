"""Home AI Hub engine: storage, PC power, Ollama, sources, news briefing, email, scheduler.

The gaming PC only runs Ollama. This code runs on the always-on server, wakes the
PC with Wake-on-LAN when there is work, and powers it off again when idle.
"""
import base64
import contextlib
import copy
import datetime
import glob
import hashlib
import hmac
import html
import io
import ipaddress
import json
import os
import queue
import re
import shlex
import smtplib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from functools import partial
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection


def env(key, default=""):
    return os.environ.get(key, default)


PC_MAC = env("PC_MAC")
PC_IP = env("PC_IP")
PC_USER = env("PC_SSH_USER")
PC_OFF_CMD = env("PC_OFF_CMD", "sudo systemctl poweroff")
LAN_BROADCAST = env("LAN_BROADCAST", "255.255.255.255")
OLLAMA = env("OLLAMA_URL") or f"http://{PC_IP}:11434"
TEXT_MODEL = env("TEXT_MODEL", "qwen3:8b")
VISION_MODEL = env("VISION_MODEL", "qwen2.5vl:7b")
FRESH_URL = env("FRESHRSS_URL")
FRESH_USER = env("FRESHRSS_USER")
FRESH_PASS = env("FRESHRSS_API_PASSWORD")
SMTP_HOST = env("SMTP_HOST")
SMTP_PORT = int(env("SMTP_PORT", "587"))
SMTP_USER = env("SMTP_USER")
SMTP_PASSWORD = env("SMTP_PASSWORD")
SMTP_SECURITY = env("SMTP_SECURITY", "starttls")  # starttls | ssl | none
MAIL_FROM = env("MAIL_FROM") or SMTP_USER
MAIL_TO = env("MAIL_TO")
IDLE_OFF_MIN = int(env("IDLE_OFF_MIN", "5"))  # 0 = never power the PC off
WHISPER_MODEL = env("WHISPER_MODEL", "base")
SUB_LANG = env("SUB_LANG", "en")
FRAMES = int(env("FRAMES", "8"))
MAX_VIDEO_MIN = int(env("MAX_VIDEO_MIN", "30"))
DATA = env("DATA_DIR", "/data")
SSH_KEY = env("SSH_KEY", "/ssh/id_ed25519")


def log(*a):
    print(datetime.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ---------- storage (SQLite) ----------
os.makedirs(DATA, exist_ok=True)
_db = sqlite3.connect(os.path.join(DATA, "hub.db"), check_same_thread=False)
_db.row_factory = sqlite3.Row
_lock = threading.RLock()
_cfg_lock = threading.RLock()
_db.executescript("""
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL, salt TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, title TEXT, created REAL,
  status TEXT, detail TEXT DEFAULT '', output TEXT DEFAULT '', extra TEXT DEFAULT '',
  emailed INTEGER DEFAULT 0, auto INTEGER DEFAULT 0, raw_output TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS scores(item_id TEXT, fhash TEXT, data TEXT, PRIMARY KEY(item_id, fhash));
""")
run_columns = {r["name"] for r in _db.execute("PRAGMA table_info(runs)").fetchall()}
if "account_id" not in run_columns:
    _db.execute("ALTER TABLE runs ADD COLUMN account_id INTEGER")
if "raw_output" not in run_columns:
    _db.execute("ALTER TABLE runs ADD COLUMN raw_output TEXT DEFAULT ''")
_db.commit()


def sql(query, args=()):
    with _lock:
        cur = _db.execute(query, args)
        _db.commit()
        return [dict(r) for r in cur.fetchall()] if cur.description else []


def kv_get(key, default=None):
    rows = sql("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(rows[0]["value"]) if rows else default


def kv_set(key, value):
    sql("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)))


# ---------- accounts ----------
def account_key(account_id, key):
    return f"account:{int(account_id)}:{key}"


def account_kv_get(account_id, key, default=None):
    return kv_get(account_key(account_id, key), default)


def account_kv_set(account_id, key, value):
    kv_set(account_key(account_id, key), value)


def _password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", str(password).encode(), salt.encode(), 120000).hex()


def ensure_default_account(password, name="admin"):
    rows = sql("SELECT id FROM accounts ORDER BY id LIMIT 1")
    if rows:
        return rows[0]["id"]
    salt = uuid.uuid4().hex
    with _lock:
        cur = _db.execute(
            "INSERT INTO accounts(name,password_hash,salt,created) VALUES(?,?,?,?)",
            (str(name).strip()[:60] or "admin", _password_hash(password, salt), salt, time.time()))
        _db.commit()
        aid = cur.lastrowid
    return aid


def list_accounts():
    return sql("SELECT id,name,created FROM accounts ORDER BY id")


def get_account(account_id):
    rows = sql("SELECT id,name,created FROM accounts WHERE id=?", (account_id,))
    return rows[0] if rows else None


def create_account(name, password):
    name = str(name).strip()[:60]
    if len(name) < 2:
        raise ValueError("Account name must be at least 2 characters.")
    if len(str(password)) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if sql("SELECT id FROM accounts WHERE lower(name)=lower(?)", (name,)):
        raise ValueError("An account with that name already exists.")
    salt = uuid.uuid4().hex
    with _lock:
        cur = _db.execute(
            "INSERT INTO accounts(name,password_hash,salt,created) VALUES(?,?,?,?)",
            (name, _password_hash(password, salt), salt, time.time()))
        _db.commit()
        aid = cur.lastrowid
    return {"id": aid, "name": name, "created": time.time()}


def verify_account(name, password):
    rows = sql("SELECT id,name,password_hash,salt FROM accounts WHERE lower(name)=lower(?)", (str(name).strip(),))
    if not rows:
        return None
    row = rows[0]
    if hmac.compare_digest(row["password_hash"], _password_hash(password, row["salt"])):
        return {"id": row["id"], "name": row["name"]}
    return None


def new_run(kind, title, auto=0, account_id=None):
    with _lock:
        cur = _db.execute("INSERT INTO runs(kind,title,created,status,auto,account_id) VALUES(?,?,?,?,?,?)",
                          (kind, title, time.time(), "queued", auto, account_id))
        _db.commit()
        return cur.lastrowid


def update_run(rid, **fields):
    if fields:
        sql("UPDATE runs SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?",
            (*fields.values(), rid))


def get_run(rid, account_id=None):
    if account_id is None:
        rows = sql("SELECT * FROM runs WHERE id=?", (rid,))
    else:
        rows = sql("SELECT * FROM runs WHERE id=? AND account_id=?", (rid, account_id))
    return rows[0] if rows else None


def list_runs(kind=None, limit=60, account_id=None):
    cols = "id,kind,title,created,status,detail,emailed"
    if account_id is not None:
        cleared_through = account_kv_get(account_id, "run_history_cleared_through", 0)
        visible = "(id>? OR status IN ('queued','running','sending'))"
        if kind:
            return sql(f"SELECT {cols} FROM runs WHERE kind=? AND account_id=? AND {visible} "
                       "ORDER BY id DESC LIMIT ?", (kind, account_id, cleared_through, limit))
        return sql(f"SELECT {cols} FROM runs WHERE account_id=? AND {visible} "
                   "ORDER BY id DESC LIMIT ?", (account_id, cleared_through, limit))
    if kind:
        return sql(f"SELECT {cols} FROM runs WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit))
    return sql(f"SELECT {cols} FROM runs ORDER BY id DESC LIMIT ?", (limit,))


def clear_run_history(account_id):
    if account_id is None:
        return
    rows = sql("SELECT COALESCE(MAX(id),0) AS id FROM runs WHERE account_id=?", (account_id,))
    account_kv_set(account_id, "run_history_cleared_through", rows[0]["id"])


def recent_errors(account_id=None, limit=5):
    cols = "id,kind,title,created,detail"
    if account_id is None:
        return sql(f"SELECT {cols} FROM runs WHERE status='error' OR detail LIKE 'Email failed:%' "
                   "ORDER BY id DESC LIMIT ?", (limit,))
    cleared_through = account_kv_get(account_id, "recent_errors_cleared_through", 0)
    return sql(f"SELECT {cols} FROM runs WHERE account_id=? AND id>? "
               "AND (status='error' OR detail LIKE 'Email failed:%') ORDER BY id DESC LIMIT ?",
               (account_id, cleared_through, limit))


def clear_recent_errors(account_id):
    if account_id is None:
        return
    rows = sql("SELECT COALESCE(MAX(id),0) AS id FROM runs WHERE account_id=? "
               "AND (status='error' OR detail LIKE 'Email failed:%')", (account_id,))
    account_kv_set(account_id, "recent_errors_cleared_through", rows[0]["id"])


# ---------- settings, presets, schedules ----------
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_NIGHT_WINDOW = {"start": "00:00", "end": "06:00"}

DEFAULT_BRIEFING = {
    "enabled": True, "deliver_time": "07:00", "prep_minutes": 45, "lookback_hours": 24,
    "max_items": 200, "top_n": 10, "min_importance": 5, "include_read": False,
    "focuses": [
        {"name": "World", "description": "international affairs, politics, conflicts, the economy", "count": 4},
        {"name": "Technology and AI", "description": "AI, software, hardware, big tech, cybersecurity", "count": 4},
        {"name": "Science and health", "description": "research results, space, medicine, climate", "count": 3},
    ],
}


def num(v, lo, hi, default):
    try:
        v = int(float(v))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, v))


def clean_time(v, default):
    v = str(v or "")
    return v if TIME_RE.match(v) else default


def clean_briefing(raw):
    d = DEFAULT_BRIEFING
    focus_input = raw.get("focuses", d["focuses"])
    if focus_input is not None and (not isinstance(focus_input, list)
                                    or any(not isinstance(f, dict) for f in focus_input)):
        raise ValueError("Focus areas must be a list of objects.")
    enabled = raw.get("enabled", d["enabled"])
    include_read = raw.get("include_read", d["include_read"])
    s = {
        "enabled": enabled if isinstance(enabled, bool) else d["enabled"],
        "deliver_time": clean_time(raw.get("deliver_time"), d["deliver_time"]),
        "prep_minutes": num(raw.get("prep_minutes"), 10, 240, d["prep_minutes"]),
        "lookback_hours": num(raw.get("lookback_hours"), 1, 72, d["lookback_hours"]),
        "max_items": num(raw.get("max_items"), 20, 500, d["max_items"]),
        "top_n": num(raw.get("top_n"), 1, 30, d["top_n"]),
        "min_importance": num(raw.get("min_importance"), 0, 10, d["min_importance"]),
        "include_read": include_read if isinstance(include_read, bool) else d["include_read"],
    }
    focuses, seen = [], set()
    for f in (focus_input or [])[:12]:
        name = str(f.get("name", "")).strip()[:60]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            focuses.append({"name": name, "description": str(f.get("description", "")).strip()[:300],
                            "count": num(f.get("count"), 1, 20, 4)})
    s["focuses"] = focuses
    return s


def get_briefing_settings(account_id=None):
    if account_id is None:
        return clean_briefing(kv_get("briefing", {}) or {})
    return clean_briefing(account_kv_get(account_id, "briefing", {}) or {})

def save_briefing_settings(raw, account_id=None):
    s = clean_briefing(raw)
    if account_id is None:
        kv_set("briefing", s)
    else:
        account_kv_set(account_id, "briefing", s)
    return s


def parse_emails(text):
    if text is None:
        text = ""
    if not isinstance(text, str):
        raise ValueError("Recipients must be text.")
    parts = [p for p in re.split(r"[,\s;]+", text or "") if p]
    bad = [p for p in parts if not EMAIL_RE.match(p)]
    if bad:
        raise ValueError("Not a valid email address: " + bad[0])
    return parts


def get_recipients(account_id=None):
    general = account_kv_get(account_id, "general", {}) if account_id is not None else kv_get("general", {}) or {}
    mine = parse_emails(general.get("recipients", "") if general else "")
    return mine or parse_emails(MAIL_TO)


def save_general(raw, account_id=None):
    emails = parse_emails(raw.get("recipients", ""))
    if account_id is None:
        kv_set("general", {"recipients": ", ".join(emails)})
    else:
        account_kv_set(account_id, "general", {"recipients": ", ".join(emails)})
    return {"recipients": ", ".join(emails)}


SERVICE_NAMES = ("homeassistant", "nextcloud", "immich", "trilium")
SERVICE_DESTINATIONS = SERVICE_NAMES
IMMICH_JOB_NAMES = ("refresh-faces", "refresh-metadata", "regenerate-thumbnail", "transcode-video")
SERVICE_LABELS = {"homeassistant": "Home Assistant", "nextcloud": "Nextcloud",
                  "immich": "Immich", "trilium": "Trilium"}


def service_label(name):
    return SERVICE_LABELS.get(name, str(name))


def get_services(account_id=None):
    return account_kv_get(account_id, "services", {}) or {}


def clean_service_url(name, url):
    url = str(url or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError(f"{service_label(name)} URL must be an http(s) URL without embedded credentials, query, or fragment.")
    return url


def public_services(account_id=None):
    configured = get_services(account_id)
    return {name: {
        "url": configured.get(name, {}).get("url", ""),
        "configured": bool(configured.get(name, {}).get("url") and
                           (configured.get(name, {}).get("token") or
                            configured.get(name, {}).get("api_key") or
                            (configured.get(name, {}).get("username") and
                             configured.get(name, {}).get("password")))),
        **({"username": configured[name].get("username", ""),
            "source_folder": configured[name].get("source_folder", ""),
            "output_folder": configured[name].get("output_folder", ""),
            "task_type": configured[name].get("task_type", "core:text2text")}
           if name == "nextcloud" and name in configured else {}),
        **({"agent_id": configured[name].get("agent_id", "")}
           if name == "homeassistant" and name in configured else {}),
        **({"parent_note_id": configured[name].get("parent_note_id", "")}
           if name == "trilium" and name in configured else {}),
        **({"mcp_url": configured[name].get("mcp_url", "")}
           if name == "trilium" and name in configured else {}),
    } for name in SERVICE_NAMES}


def save_services(raw, account_id=None):
    if not isinstance(raw, dict):
        raise ValueError("Services must be an object.")
    current = get_services(account_id)
    cleaned = {}
    for name in SERVICE_NAMES:
        if name not in raw:
            cleaned[name] = current.get(name, {})
            continue
        item = raw.get(name, {})
        if not isinstance(item, dict):
            raise ValueError(f"{service_label(name)} settings must be an object.")
        if item.get("clear") is True:
            cleaned[name] = {}
            continue
        url = clean_service_url(name, item.get("url", current.get(name, {}).get("url", "")))
        if not url:
            cleaned[name] = {}
            continue
        old = current.get(name, {})
        if name == "nextcloud":
            username = str(item.get("username", old.get("username", ""))).strip()
            password = str(item.get("password", "")).strip() or (
                old.get("password", "") if old.get("url") == url and old.get("username") == username else "")
            if not username or not password:
                raise ValueError("Enter a Nextcloud username and app password.")
            cleaned[name] = {
                "url": url, "username": username, "password": password,
                "source_folder": str(item.get("source_folder", old.get("source_folder", ""))).strip().strip("/")[:300],
                "output_folder": str(item.get("output_folder", old.get("output_folder", "AI Results"))).strip().strip("/")[:300],
                "task_type": str(item.get("task_type", old.get("task_type", "core:text2text"))).strip()[:120]
                or "core:text2text",
            }
            _nextcloud_url(cleaned[name], cleaned[name]["source_folder"])
            _nextcloud_url(cleaned[name], cleaned[name]["output_folder"])
            continue
        secret_name = "token" if name == "homeassistant" else "api_key"
        secret = str(item.get(secret_name, "")).strip() or (
            old.get(secret_name, "") if old.get("url") == url else "")
        if not secret:
            label = "long-lived access token" if name == "homeassistant" else "API key"
            raise ValueError(f"Enter a {label} for {service_label(name)}.")
        cleaned[name] = {"url": url, secret_name: secret}
        if name == "homeassistant":
            cleaned[name]["agent_id"] = str(item.get("agent_id", old.get("agent_id", ""))).strip()[:200]
        if name == "trilium":
            cleaned[name]["parent_note_id"] = str(
                item.get("parent_note_id", old.get("parent_note_id", ""))).strip()
            mcp_url = str(item.get("mcp_url", old.get("mcp_url", ""))).strip()
            cleaned[name]["mcp_url"] = clean_service_url(name, mcp_url) if mcp_url else ""
    if account_id is None:
        kv_set("services", cleaned)
    else:
        account_kv_set(account_id, "services", cleaned)
    return public_services(account_id)


RECIPE_INSTRUCTION = """Turn the sources into a clear, usable recipe.
Write plain text with no markdown symbols like ** or #, using this layout:
TITLE
Servings and time (estimate if not stated)
INGREDIENTS: one per line with a quantity. If a quantity was not stated, estimate it and mark it (~).
STEPS: numbered and concise.
NOTES: substitutions, and anything unclear in the sources.
If an attached image shows recipe text, transcribe it. If it only shows a dish, identify it, write the most likely recipe and say the quantities are estimates.
Use only information present in the sources. Do not invent steps."""

BUILTIN_PRESETS = [
    {"id": "recipe", "name": "Recipe from a link, video or photo", "vision": True,
     "instruction": RECIPE_INSTRUCTION},
    {"id": "summary", "name": "Summarize", "vision": False,
     "instruction": "Summarize the sources for a busy reader: a 2-sentence overview, then 5 bullet "
                    "key points, then anything the reader should act on. Say if something is unclear or missing."},
    {"id": "image", "name": "Explain an image or screenshot", "vision": True,
     "instruction": "Describe what the attached image shows and explain anything in it that is "
                    "technical, unusual or important. Transcribe any text that matters."},
    {"id": "mealplan", "name": "Meal plan and shopping list", "vision": False,
     "instruction": "Make a 5-day dinner plan from the reader's notes (ingredients on hand, diet, time "
                    "limits). Then list what to buy, grouped by supermarket aisle, skipping what they "
                    "already have. Keep each dinner to one line."},
    {"id": "ask", "name": "Ask anything", "vision": False,
     "instruction": "Answer the request directly, using the sources if any are provided. "
                    "Say so when you are unsure instead of guessing."},
]


def get_presets(account_id=None):
    with _cfg_lock:
        p = account_kv_get(account_id, "presets") if account_id is not None else kv_get("presets")
        if p is None:
            p = copy.deepcopy(BUILTIN_PRESETS)
            if account_id is None:
                kv_set("presets", p)
            else:
                account_kv_set(account_id, "presets", p)
        return p


def save_preset(raw, account_id=None):
    name = str(raw.get("name", "")).strip()[:80]
    instruction = str(raw.get("instruction", "")).strip()[:4000]
    if not name or not instruction:
        raise ValueError("A preset needs a name and instructions.")
    vision = raw.get("vision", False)
    if not isinstance(vision, bool):
        raise ValueError("Vision must be a boolean.")
    with _cfg_lock:
        presets = get_presets(account_id)
        pid = str(raw.get("id") or uuid.uuid4().hex[:8])
        item = {"id": pid, "name": name, "instruction": instruction, "vision": vision}
        for i, p in enumerate(presets):
            if p["id"] == pid:
                presets[i] = item
                break
        else:
            presets.append(item)
        if account_id is None:
            kv_set("presets", presets)
        else:
            account_kv_set(account_id, "presets", presets)
    return item


def delete_preset(pid, account_id=None):
    with _cfg_lock:
        if any(s.get("preset_id") == pid for s in get_schedules(account_id)):
            raise ValueError("This preset is used by a scheduled task. Remove that schedule first.")
        presets = [p for p in get_presets(account_id) if p["id"] != pid]
        if account_id is None:
            kv_set("presets", presets)
        else:
            account_kv_set(account_id, "presets", presets)


def get_schedules(account_id=None):
    return (account_kv_get(account_id, "schedules", []) if account_id is not None
            else kv_get("schedules", [])) or []


def get_night_window(account_id=None):
    window = (account_kv_get(account_id, "night_window", DEFAULT_NIGHT_WINDOW)
              if account_id is not None else kv_get("night_window", DEFAULT_NIGHT_WINDOW))
    if (not isinstance(window, dict)
            or not TIME_RE.fullmatch(str(window.get("start", "")))
            or not TIME_RE.fullmatch(str(window.get("end", "")))
            or window["start"] == window["end"]):
        return DEFAULT_NIGHT_WINDOW.copy()
    return {"start": window["start"], "end": window["end"]}


def save_night_window(raw, account_id=None):
    if not isinstance(raw, dict):
        raise ValueError("Enter a start and end time for the nightly window.")
    start, end = str(raw.get("start", "")), str(raw.get("end", ""))
    if not TIME_RE.fullmatch(start) or not TIME_RE.fullmatch(end):
        raise ValueError("Choose valid start and end times for the nightly window.")
    if start == end:
        raise ValueError("The nightly window must have a start and end time that differ.")
    window = {"start": start, "end": end}
    if account_id is None:
        kv_set("night_window", window)
    else:
        account_kv_set(account_id, "night_window", window)
    return window


def save_schedule(raw, account_id=None):
    with _cfg_lock:
        if not any(p["id"] == raw.get("preset_id") for p in get_presets(account_id)):
            raise ValueError("Pick a preset for this scheduled task.")
        raw_days = raw.get("days", list(range(7)))
        if not isinstance(raw_days, list):
            raise ValueError("Choose one or more days for this scheduled task.")
        days = sorted({d for d in raw_days if type(d) is int and 0 <= d <= 6})
        if not days:
            raise ValueError("Choose one or more days for this scheduled task.")
        task_time = str(raw.get("time", "08:00") or "")
        if not TIME_RE.fullmatch(task_time):
            raise ValueError("Choose a valid time for this scheduled task.")
        raw_urls = raw.get("urls") or []
        if not isinstance(raw_urls, list):
            raise ValueError("Scheduled task links must be a list.")
        if any(not isinstance(url, str) for url in raw_urls):
            raise ValueError("Scheduled task links must be text.")
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("Enabled must be a boolean.")
        email = raw.get("email", True)
        if not isinstance(email, bool):
            raise ValueError("Email must be a boolean.")
        run_local_ai = raw.get("run_local_ai", True)
        if not isinstance(run_local_ai, bool):
            raise ValueError("Run local AI must be a boolean.")
        services = raw.get("services", [])
        destinations = raw.get("destinations", [])
        native_apps = raw.get("native_apps", [])
        immich_jobs = raw.get("immich_jobs", [])
        if not isinstance(services, list) or any(service not in SERVICE_NAMES for service in services):
            raise ValueError("Select valid AI service sources.")
        if not isinstance(destinations, list) or any(
                destination not in SERVICE_DESTINATIONS for destination in destinations):
            raise ValueError("Select valid result destinations.")
        if not isinstance(native_apps, list) or any(service not in SERVICE_NAMES for service in native_apps):
            raise ValueError("Select valid native AI apps.")
        if (not isinstance(immich_jobs, list)
                or any(job not in IMMICH_JOB_NAMES for job in immich_jobs)):
            raise ValueError("Select valid Immich jobs.")
        use_queue = raw.get("queue", False)
        if not isinstance(use_queue, bool):
            raise ValueError("Queue must be a boolean.")
        if use_queue and (native_apps or immich_jobs or "immich" in destinations or not run_local_ai):
            raise ValueError("The PC queue supports links and connected sources, but not app-native tasks, "
                             "Immich caption delivery, or tasks without local AI. Turn off PC queue for this schedule.")
        services = list(dict.fromkeys(services))
        destinations = list(dict.fromkeys(destinations))
        native_apps = list(dict.fromkeys(native_apps))
        immich_jobs = list(dict.fromkeys(immich_jobs))
        if immich_jobs and "immich" not in native_apps:
            raise ValueError("Select the Immich native task to use Immich jobs.")
        if (services or destinations or native_apps) and not str(raw.get("note", "")).strip():
            raise ValueError("Add a task request when using connected services.")
        configured = get_services(account_id)
        for service in services:
            if not public_services(account_id)[service]["configured"]:
                raise ValueError(f"{service_label(service)} is not configured in System settings.")
        if "nextcloud" in services:
            _nextcloud_url(configured["nextcloud"], raw.get("nextcloud_path", ""))
        for destination in destinations:
            if not public_services(account_id)[destination]["configured"]:
                raise ValueError(f"{service_label(destination)} is not configured in System settings.")
        for service in native_apps:
            if not public_services(account_id)[service]["configured"]:
                raise ValueError(f"{service_label(service)} is not configured in System settings.")
        if "immich" in native_apps and not immich_jobs:
            raise ValueError("Choose at least one Immich job.")
        if "trilium" in native_apps and not configured.get("trilium", {}).get("mcp_url"):
            raise ValueError("Set the Trilium MCP server URL in System settings.")
        if not run_local_ai and not native_apps:
            raise ValueError("Enable local AI or select a native app AI task.")
        if not run_local_ai and (services or any(url.strip() for url in raw_urls)):
            raise ValueError("Connected data sources and links require the hub's local AI model.")
        if not run_local_ai and "trilium" in native_apps:
            raise ValueError("Trilium MCP requires the hub's local AI model.")
        if not run_local_ai and "immich" in destinations:
            raise ValueError("Immich photo descriptions require the hub's local AI model.")
        if "nextcloud" in services and not str(raw.get("nextcloud_path", "")).strip():
            raise ValueError("Enter a Nextcloud source folder for this scheduled task.")
        if ("nextcloud" in services and "nextcloud" in destinations
                and str(raw.get("nextcloud_path", "")).strip().strip("/").casefold()
                == configured["nextcloud"].get("output_folder", "").strip("/").casefold()):
            raise ValueError("Use different Nextcloud source and result folders to avoid reprocessing generated reports.")
        if "nextcloud" in destinations and not configured.get("nextcloud", {}).get("output_folder"):
            raise ValueError("Set the Nextcloud output folder in System settings.")
        if "trilium" in destinations and not configured.get("trilium", {}).get("parent_note_id"):
            raise ValueError("Set the Trilium parent note ID in System settings.")
        item = {
            "id": str(raw.get("id") or uuid.uuid4().hex[:8]),
            "name": str(raw.get("name", "")).strip()[:80] or "Scheduled task",
            "preset_id": raw["preset_id"], "note": str(raw.get("note", ""))[:4000],
            "urls": [u.strip() for u in raw_urls if u.strip()][:5],
            "services": services, "destinations": destinations,
            "native_apps": native_apps, "immich_jobs": immich_jobs,
            "run_local_ai": run_local_ai, "queue": use_queue,
            "trilium_query": str(raw.get("trilium_query", "")).strip()[:200],
            "nextcloud_path": str(raw.get("nextcloud_path", "")).strip().strip("/")[:300],
            "email": email,
            "days": days, "time": task_time,
            "enabled": enabled, "last_run": "",
        }
        items = get_schedules(account_id)
        for i, s in enumerate(items):
            if s["id"] == item["id"]:
                item["last_run"] = s.get("last_run", "")
                items[i] = item
                break
        else:
            items.append(item)
        if account_id is None:
            kv_set("schedules", items)
        else:
            account_kv_set(account_id, "schedules", items)
    return item


def delete_schedule(sid, account_id=None):
    with _cfg_lock:
        items = [s for s in get_schedules(account_id) if s["id"] != sid]
        if account_id is None:
            kv_set("schedules", items)
        else:
            account_kv_set(account_id, "schedules", items)


# ---------- small helpers ----------
def strip_html(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def srt_to_text(srt):
    out, prev = [], ""
    for line in srt.splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        line = re.sub(r"<[^>]+>", "", line).strip()
        if line and line != prev:
            out.append(line)
            prev = line
    return " ".join(out)


def run(cmd, timeout):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ---------- PC power ----------
state = {"last": time.time(), "busy": 0, "worker_busy": False,
         "paused": False, "we_woke": False, "auto_poweroff_disabled": False}
jobs = queue.Queue()
_job_lock = threading.Lock()
_job_ready = threading.Event()
_power_lock = threading.Lock()
_health_lock = threading.Lock()
queue_schedule = None  # set by the job queue
power_blockers = []  # callables; any True keeps the PC on
job_handlers = {}  # extra job kinds, added by integrations
tick_hooks = []  # called for each account on every scheduler tick
_health = {"pc_up": None, "pc_on": None, "active_sessions": None,
           "session_check_ok": False, "session_state": "unknown", "checked": None}


def put_job(job):
    with _job_lock:
        jobs.put(job)
        _job_ready.set()


def ollama_up():
    try:
        return requests.get(OLLAMA, timeout=3).ok
    except requests.RequestException:
        return False


def pc_host_up():
    if not PC_IP:
        return False
    try:
        with socket.create_connection((PC_IP, 22), timeout=1):
            return True
    except OSError:
        return False


def wake_pc():
    ollama_ready = ollama_up()
    if ollama_ready:
        return {"sent": False, "pc_on": True, "ollama_up": True}
    if pc_host_up():
        return {"sent": False, "pc_on": True, "ollama_up": False}
    send_magic()
    with _lock:
        state["we_woke"] = True
        state["auto_poweroff_disabled"] = False
        state["last"] = time.time()
    return {"sent": True, "pc_on": False, "ollama_up": False}


def magic_packet():
    mac = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", PC_MAC))
    if len(mac) != 6:
        raise ValueError("PC_MAC must be 6 bytes, e.g. AA:BB:CC:DD:EE:FF")
    return b"\xff" * 6 + mac * 16


def send_magic():
    magic_packet()
    token = env("HUB_WAKE_HELPER_TOKEN")
    if not re.fullmatch(r"[0-9a-fA-F]{64,}", token):
        raise RuntimeError("Set HUB_WAKE_HELPER_TOKEN to a random hex secret of at least 32 bytes.")
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            env("WOL_HELPER_URL", "http://host.docker.internal:19877/wake"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=5)
        response.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError(f"Could not send Wake-on-LAN through the restricted helper: {e}") from e
    finally:
        session.close()


def ensure_pc(timeout=300, require_ollama=True, cancel_event=None):
    def wait(seconds):
        if cancel_event is not None:
            if cancel_event.wait(seconds):
                raise InterruptedError("AI run stopped.")
        else:
            time.sleep(seconds)

    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("AI run stopped.")
    if not require_ollama:
        if pc_host_up():
            return
        deadline = time.time() + timeout
        last_send = 0
        sent_wake = False
        while time.time() < deadline:
            now = time.time()
            if now - last_send >= 30:
                send_magic()
                last_send = time.time()
                sent_wake = True
                with _lock:
                    state["auto_poweroff_disabled"] = False
            wait(5)
            if pc_host_up():
                if sent_wake:
                    with _lock:
                        state["we_woke"] = True
                log("PC is reachable")
                return
        raise RuntimeError("The PC did not become reachable after Wake-on-LAN.")
    if ollama_up():
        return
    host_up = pc_host_up()
    sent_wake = False
    log("PC is reachable but Ollama is unavailable" if host_up else "waking PC")
    deadline, last_send = time.time() + timeout, 0
    last_host_check = time.time()
    while time.time() < deadline:
        now = time.time()
        if not host_up and now - last_host_check >= 10:
            host_up = pc_host_up()
            last_host_check = now
        if not host_up and now - last_send >= 30:
            send_magic()
            last_send = time.time()
            sent_wake = True
            with _lock:
                state["auto_poweroff_disabled"] = False
        wait(5)
        if ollama_up():
            if sent_wake:
                with _lock:
                    state["we_woke"] = True
            wait(3)
            log("PC is up")
            return
    if host_up:
        raise RuntimeError("The PC is on, but Ollama is not responding. Check the Ollama service on the PC.")
    raise RuntimeError("The PC did not come up (Wake-on-LAN or Ollama problem)")


@contextlib.contextmanager
def pc_job(prog=None, require_ollama=True, cancel_event=None):
    with _power_lock:
        with _lock:
            state["busy"] += 1
        try:
            if prog:
                ready = ollama_up() if require_ollama else pc_host_up()
                target = "Ollama API" if require_ollama else "PC host"
                prog(f"{target} reachable" if ready else f"{target} unavailable; checking readiness")
            ensure_pc(require_ollama=require_ollama, cancel_event=cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("AI run stopped.")
            if prog:
                prog("Ollama API reachable" if require_ollama else "PC host reachable")
            yield
        finally:
            with _lock:
                state["busy"] -= 1
                state["last"] = time.time()


def power_off_pc():
    if not PC_USER or not PC_IP:
        log("power-off failed: PC_SSH_USER and PC_IP must be configured")
        return False
    remote_command = shlex.split(PC_OFF_CMD)
    if not remote_command:
        log("power-off failed: PC_OFF_CMD is empty")
        return False
    cmd = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={DATA}/known_hosts",
           f"{PC_USER}@{PC_IP}", *remote_command]
    try:
        p = run(cmd, 30)
        log("power-off sent, exit code", p.returncode, p.stderr.strip()[:200])
        if p.returncode != 0:
            return False
        return True
    except Exception as e:
        log("power-off failed:", e)
        return False


def pc_session_check_shell(poweroff=False):
    remote_command = shlex.join(shlex.split(PC_OFF_CMD)) if poweroff else ""
    return (
        "check_failed=0; "
        "session_output=$(loginctl list-sessions --no-legend 2>/dev/null) || "
        "{ session_output=''; check_failed=1; }; "
        "active=0; locked_count=0; idle_count=0; greeter=0; "
        "for sid in $(printf '%s\\n' \"$session_output\" | awk '{print $1}'); do "
        "[ -n \"$sid\" ] || continue; "
        "props=$(loginctl show-session \"$sid\" --no-pager "
        "-p State -p Active -p IdleHint -p LockedHint -p Type -p Class -p Name "
        "2>/dev/null) || { check_failed=1; continue; }; "
        "locked_hint=$(printf '%s\\n' \"$props\" | sed -n 's/^LockedHint=//p' | head -n1); "
        "idle_hint=$(printf '%s\\n' \"$props\" | sed -n 's/^IdleHint=//p' | head -n1); "
        "stype=$(printf '%s\\n' \"$props\" | sed -n 's/^Type=//p' | head -n1); "
        "class=$(printf '%s\\n' \"$props\" | sed -n 's/^Class=//p' | head -n1); "
        "name=$(printf '%s\\n' \"$props\" | sed -n 's/^Name=//p' | head -n1); "
        "if [ \"$stype\" = greeter ] || [ \"$class\" = greeter ] || [ \"$name\" = sddm ]; then "
        "greeter=1; "
        "else "
        "if [ \"$locked_hint\" = yes ]; then locked_count=1; "
        "elif [ \"$idle_hint\" = yes ]; then idle_count=1; "
        "elif printf '%s\\n' \"$props\" | grep -Eq '^(Active=yes|State=active|IdleHint=no)$'; then "
        "active=$((active+1)); fi; fi; "
        "done; "
        "if [ \"$active\" -gt 0 ]; then echo 'SessionActive=yes'; exit 3; fi"
        "; if [ \"$check_failed\" -gt 0 ]; then echo 'SessionUnknown=yes'; "
        "elif [ \"$locked_count\" -gt 0 ]; then echo 'SessionLocked=yes'; "
        "elif [ \"$greeter\" -gt 0 ]; then echo 'SessionGreeter=yes'; "
        "elif [ \"$idle_count\" -gt 0 ]; then echo 'SessionIdle=yes'; "
        "else echo 'SessionNone=yes'; fi"
        + (f"; exec {remote_command}; exit 0" if poweroff and remote_command else "; exit 0")
    )


def power_off_pc_if_idle():
    with _lock:
        if state["auto_poweroff_disabled"]:
            return False
    if not PC_USER or not PC_IP:
        return False
    remote_command = shlex.split(PC_OFF_CMD)
    if not remote_command:
        log("power-off failed: PC_OFF_CMD is empty")
        return False
    cmd = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={DATA}/known_hosts",
           f"{PC_USER}@{PC_IP}", pc_session_check_shell(poweroff=True)]
    try:
        p = run(cmd, 30)
        if p.returncode == 3:
            log("automatic power-off cancelled: active desktop session detected")
            return False
        if p.returncode != 0:
            log("automatic power-off cancelled:", p.stderr.strip()[:200] or f"exit code {p.returncode}")
            return False
        log("automatic power-off sent")
        return True
    except Exception as e:
        log("automatic power-off failed:", repr(e))
        return False


def pc_has_active_sessions():
    """Only a confirmed active session blocks automatic power-off."""
    return pc_session_status() is True


def pc_session_status():
    """Return True for active, False for inactive, or None when state is unknown."""
    status = pc_session_state()
    return None if status == "unknown" else status == "active"


def pc_session_state():
    """Return active, locked, idle, greeter, none, or unknown from logind."""
    if not PC_USER:
        return "unknown"
    cmd = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={DATA}/known_hosts",
           f"{PC_USER}@{PC_IP}", pc_session_check_shell()]
    try:
        p = run(cmd, 30)
        if p.returncode != 0:
            if p.returncode == 2:
                log("active-session check failed: loginctl could not enumerate sessions")
            elif p.returncode == 3:
                return "active"
            log("active-session check failed:", p.stderr.strip()[:200])
            return "unknown"
        for marker, state_name in (
            ("SessionActive=yes", "active"),
            ("SessionLocked=yes", "locked"),
            ("SessionGreeter=yes", "greeter"),
            ("SessionIdle=yes", "idle"),
            ("SessionNone=yes", "none"),
            ("SessionUnknown=yes", "unknown"),
        ):
            if marker in p.stdout:
                return state_name
        return "unknown"
    except Exception as e:
        log("active-session check failed:", repr(e))
        return "unknown"


def power_off_if_idle():
    if IDLE_OFF_MIN <= 0:
        return False
    with _power_lock:
        with _job_lock:
            with _lock:
                if state["auto_poweroff_disabled"]:
                    return False
                idle = (state["busy"] == 0 and not state["worker_busy"] and jobs.empty()
                        and time.time() - state["last"] > IDLE_OFF_MIN * 60)
                woke = state["we_woke"]
        if idle and woke and not any(blocks() for blocks in power_blockers) and power_off_pc_if_idle():
            with _lock:
                state["we_woke"] = False
            return True
    return False


def idle_loop():
    while True:
        time.sleep(30)
        power_off_if_idle()


def refresh_health():
    ollama_ready = ollama_up()
    pc_on = ollama_ready or pc_host_up()
    session_state = pc_session_state()
    with _health_lock:
        _health.update(pc_up=ollama_ready, pc_on=pc_on,
                       active_sessions=session_state == "active",
                       session_check_ok=session_state != "unknown",
                       session_state=session_state, checked=time.time())


def health_loop():
    while True:
        try:
            refresh_health()
        except Exception as e:
            log("health check failed:", repr(e))
        time.sleep(15)


# ---------- Ollama ----------
def _visible_stream_text(text):
    visible = re.sub(r"(?s)<think>.*?</think>", "", text)
    if "<think>" in visible:
        visible = visible.split("<think>", 1)[0]
    else:
        marker = "<think>"
        for size in range(1, len(marker)):
            if visible.endswith(marker[:size]):
                visible = visible[:-size]
                break
    return visible.strip()


_chat_cancel_lock = threading.Lock()
_chat_cancellations = {}
_active_chat_responses = {}


def chat(prompt, model, images=None, schema=None, num_ctx=8192, messages=None,
         on_update=None, cancel_event=None, run_id=None):
    if model.startswith("qwen3") and "vl" not in model and schema:
        prompt = "/no_think\n" + prompt
    msg = {"role": "user", "content": prompt}
    if images:
        msg["images"] = images
    payload = {"model": model, "messages": messages or [msg], "stream": on_update is not None,
               "options": {"num_ctx": num_ctx, "temperature": 0.3}}
    if schema:
        payload["format"] = schema
    if on_update is not None:
        response = requests.post(f"{OLLAMA}/api/chat", json=payload, timeout=1800, stream=True)
        if run_id is not None:
            with _chat_cancel_lock:
                _active_chat_responses[run_id] = response
            if cancel_event is not None and cancel_event.is_set():
                response.close()
        try:
            response.raise_for_status()
            thinking = ""
            content = ""
            for line in response.iter_lines(decode_unicode=True):
                if cancel_event is not None and cancel_event.is_set():
                    break
                if not line:
                    continue
                if isinstance(line, bytes):
                    line = line.decode("utf-8")
                item = json.loads(line)
                message = item.get("message") or {}
                thinking += str(message.get("thinking", ""))
                content += str(message.get("content", ""))
                raw = (f"<think>{thinking}</think>" if thinking else "") + content
                on_update(raw)
            raw = (f"<think>{thinking}</think>" if thinking else "") + content
            return _visible_stream_text(raw)
        finally:
            if run_id is not None:
                with _chat_cancel_lock:
                    _active_chat_responses.pop(run_id, None)
            response.close()
    r = requests.post(f"{OLLAMA}/api/chat", json=payload, timeout=1800)
    r.raise_for_status()
    out = r.json()["message"]["content"]
    return re.sub(r"(?s)<think>.*?</think>", "", out).strip()


# ---------- sources: links, videos, files ----------
URL_RE = re.compile(r"https?://[^\s<>\"')]+")


def _public_url_addresses(url):
    """Resolve an HTTP(S) URL once and reject any non-public answer."""
    parsed = urlparse(str(url).strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("Only public HTTP and HTTPS links are allowed.")
    if parsed.username or parsed.password:
        raise RuntimeError("Links containing credentials are not allowed.")
    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise RuntimeError("Local and loopback links are not allowed.")
    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        addresses = list(dict.fromkeys(
            item[4][0].split("%", 1)[0]
            for item in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)))
    except (socket.gaierror, ValueError) as e:
        raise RuntimeError(f"Could not resolve link host: {hostname}") from e
    if not addresses:
        raise RuntimeError("Could not resolve link host.")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise RuntimeError("Links to private, loopback, link-local, or reserved networks are not allowed.")
    return parsed, addresses


def validate_public_url(url):
    """Require HTTP(S) and reject DNS names that resolve into private networks."""
    parsed, _ = _public_url_addresses(url)
    return str(parsed.geturl())


class _PinnedConnectionMixin:
    def __init__(self, *args, pinned_ips, **kwargs):
        self._pinned_ips = pinned_ips
        super().__init__(*args, **kwargs)

    def _new_conn(self):
        last_error = None
        for address in self._pinned_ips:
            try:
                return socket.create_connection(
                    (address, self.port),
                    self.timeout,
                    source_address=self.source_address)
            except OSError as error:
                last_error = error
        raise last_error


class _PinnedHTTPConnection(_PinnedConnectionMixin, HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedConnectionMixin, HTTPSConnection):
    pass


class _PinnedHTTPAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, pinned_ips):
        self.pinned_ips = tuple(pinned_ips)
        super().__init__()

    def _pin_pool(self, pool, url):
        connection_class = _PinnedHTTPSConnection if urlparse(url).scheme == "https" else _PinnedHTTPConnection
        pool.ConnectionCls = partial(connection_class, pinned_ips=self.pinned_ips)
        return pool

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        if proxies:
            raise RuntimeError("Proxies are not allowed for public-link fetching.")
        pool = super().get_connection_with_tls_context(request, verify, proxies=None, cert=cert)
        return self._pin_pool(pool, request.url)

    def get_connection(self, url, proxies=None):
        if proxies:
            raise RuntimeError("Proxies are not allowed for public-link fetching.")
        return self._pin_pool(self.poolmanager.connection_from_url(url), url)


def public_http_get(url, timeout=30):
    current = str(urlparse(str(url).strip()).geturl())
    for _ in range(5):
        parsed, addresses = _public_url_addresses(current)
        session = requests.Session()
        session.trust_env = False
        session.mount(parsed.scheme.lower() + "://", _PinnedHTTPAdapter(addresses))
        try:
            r = session.get(current, timeout=timeout, allow_redirects=False,
                            headers={"User-Agent": "Mozilla/5.0"})
        except Exception:
            session.close()
            raise
        if r.status_code in (301, 302, 303, 307, 308):
            location = r.headers.get("Location")
            r.close()
            session.close()
            if not location:
                raise RuntimeError("The link redirected without a destination.")
            current = urljoin(current, location)
            continue
        try:
            r.raise_for_status()
        finally:
            session.close()
        return r
    raise RuntimeError("The link redirected too many times.")


def run_public_ytdlp(args, timeout):
    return run([sys.executable, os.path.join(os.path.dirname(__file__), "safe_ytdlp.py"),
                "--ignore-config", "--proxy", "", *args], timeout)


def video_info(url):
    url = validate_public_url(url)
    try:
        p = run_public_ytdlp(["--skip-download", "--no-playlist", "--dump-single-json", url], 90)
    except Exception:
        return None
    if p.returncode != 0 or not p.stdout.strip():
        return None
    try:
        return json.loads(p.stdout)
    except ValueError:
        return None


def get_captions(url, d):
    url = validate_public_url(url)
    run_public_ytdlp(["--skip-download", "--no-playlist", "--write-subs", "--write-auto-subs",
                      "--sub-langs", f"{SUB_LANG}.*,{SUB_LANG}", "--convert-subs", "srt",
                      "-o", f"{d}/sub", url], 180)
    files = sorted(glob.glob(f"{d}/sub*.srt"))
    return srt_to_text(open(files[0], encoding="utf-8", errors="ignore").read()) if files else ""


_whisper = None


def transcribe(url, d):
    global _whisper
    url = validate_public_url(url)
    run_public_ytdlp(["--no-playlist", "-f", "ba/b", "-x", "--audio-format", "mp3",
                      "-o", f"{d}/audio.%(ext)s", url], 900)
    audio = glob.glob(f"{d}/audio.*")
    if not audio:
        return ""
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                                download_root=os.path.join(DATA, "whisper"))
    segs, _ = _whisper.transcribe(audio[0], vad_filter=True)
    return " ".join(s.text.strip() for s in segs)


def get_frames(url, d, duration):
    url = validate_public_url(url)
    run_public_ytdlp(["--no-playlist", "-f", "wv*[height>=360]/wv*/w",
                      "-o", f"{d}/video.%(ext)s", url], 900)
    vids = [f for f in glob.glob(f"{d}/video.*") if not f.endswith(".part")]
    if not vids:
        return []
    if not duration:  # some sites don't report it; ask ffprobe
        q = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", vids[0]], 30)
        try:
            duration = float(q.stdout.strip())
        except ValueError:
            return []
    duration = min(duration, MAX_VIDEO_MIN * 60)
    out = []
    for i in range(FRAMES):
        t = duration * (i + 0.5) / FRAMES
        path = f"{d}/frame{i}.jpg"
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.1f}", "-i", vids[0],
             "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", path], 60)
        if os.path.exists(path):
            out.append(base64.b64encode(open(path, "rb").read()).decode())
    return out


def source_from_video(url, info, prog):
    duration = info.get("duration") or 0
    with tempfile.TemporaryDirectory() as d:
        prog("Reading the video's captions")
        text = get_captions(url, d)
        if not text and duration <= MAX_VIDEO_MIN * 60:
            prog("No captions: transcribing the audio (slow)")
            try:
                text = transcribe(url, d)
            except Exception as e:  # keep going with the description and frames
                log("transcription failed:", repr(e))
                text = ""
        prog("Grabbing frames from the video")
        frames = get_frames(url, d, duration)
    body = (f"Title: {info.get('title', '')}\nDescription: {(info.get('description') or '')[:1500]}\n"
            f"Transcript: {text[:16000] or '(none available)'}")
    return {"label": f"Video {url}", "text": body, "images": frames}


def source_from_article(url):
    import trafilatura
    r = public_http_get(url, timeout=30)
    text = trafilatura.extract(r.text, include_comments=False) or strip_html(r.text)
    if len(text) < 200:
        raise RuntimeError(f"I couldn't read any text from {url}")
    return {"label": f"Web page {url}", "text": text[:16000], "images": []}


def source_from_url(url, prog):
    url = validate_public_url(url)
    info = video_info(url)
    return source_from_video(url, info, prog) if info else source_from_article(url)


def source_from_file(name, data):
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    if ext in ("png", "jpg", "jpeg", "webp", "gif"):
        return {"label": f"Image {name}", "text": "(see the attached image)",
                "images": [base64.b64encode(data).decode()]}
    if ext == "pdf":
        from pypdf import PdfReader
        pages = PdfReader(io.BytesIO(data)).pages[:40]
        text = "\n".join((p.extract_text() or "") for p in pages)
    else:
        text = data.decode("utf-8", errors="ignore")
    return {"label": f"File {name}", "text": text[:16000] or "(no readable text)", "images": []}


def check_service_response(response):
    if 300 <= getattr(response, "status_code", 200) < 400:
        raise RuntimeError("The service redirected the request; check its configured base URL.")
    response.raise_for_status()
    return response


def source_from_homeassistant(config, query):
    response = requests.get(
        config["url"].rstrip("/") + "/api/states",
        headers={"Authorization": "Bearer " + config["token"]},
        timeout=(5, 30), allow_redirects=False)
    check_service_response(response)
    states = response.json()
    if not isinstance(states, list):
        raise RuntimeError("Home Assistant returned an unexpected states response.")
    lines = []
    for item in states[:100]:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") or {}
        useful = {key: attrs[key] for key in
                  ("friendly_name", "unit_of_measurement", "device_class", "temperature",
                   "humidity", "battery_level", "hvac_action")
                  if key in attrs and isinstance(attrs[key], (str, int, float, bool))}
        lines.append(f"{item.get('entity_id', 'unknown')}: {item.get('state', 'unknown')} "
                     f"{json.dumps(useful, ensure_ascii=False)}")
    text = "\n".join(lines)[:14000]
    return {"label": "Home Assistant current states",
            "text": (f"User request: {query}\nCurrent Home Assistant entity states:\n{text}"
                     if text else "Home Assistant has no available entity states."),
            "images": []}


def _nextcloud_url(config, path):
    parts = [part for part in str(path or "").replace("\\", "/").split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise ValueError("Nextcloud paths must not contain '.' or '..' segments.")
    username = quote(config["username"], safe="")
    relative = "/".join(quote(part, safe="") for part in parts)
    return (config["url"].rstrip("/") + "/remote.php/dav/files/" + username
            + ("/" + relative if relative else ""))


def source_from_nextcloud(config, folder):
    if not folder:
        raise ValueError("Enter a Nextcloud source folder on the scheduled task.")
    url = _nextcloud_url(config, folder)
    response = requests.request(
        "PROPFIND", url, auth=(config["username"], config["password"]),
        headers={"Depth": "1", "Content-Type": "application/xml"},
        data='<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
             '<d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>',
        timeout=(5, 30), allow_redirects=False, stream=True)
    try:
        check_service_response(response)
        xml_data = bytearray()
        for chunk in response.iter_content(65536):
            if len(xml_data) + len(chunk) > 1024 * 1024:
                raise RuntimeError("Nextcloud folder listing exceeded 1 MB.")
            xml_data.extend(chunk)
        root = ET.fromstring(xml_data)
    finally:
        response.close()
    namespace = {"d": "DAV:"}
    folder_path = urlparse(url).path.rstrip("/") + "/"
    candidates = []
    for entry in root.findall("d:response", namespace):
        href = entry.findtext("d:href", default="", namespaces=namespace)
        path = unquote(urlparse(href).path).rstrip("/")
        if not path or path.rstrip("/") == folder_path.rstrip("/"):
            continue
        if not path.startswith(folder_path):
            continue
        props = entry.find(".//d:prop", namespace)
        if props is None or props.find("d:resourcetype/d:collection", namespace) is not None:
            continue
        name = path.rsplit("/", 1)[-1]
        if name.lower().endswith((".txt", ".md", ".csv", ".json", ".log", ".pdf")):
            candidates.append((name, path))
    sources, consumed = [], 0
    for name, path in candidates[:6]:
        file_url = config["url"].rstrip("/") + path
        download = requests.get(
            file_url, auth=(config["username"], config["password"]),
            timeout=(5, 30), allow_redirects=False, stream=True)
        try:
            check_service_response(download)
            content = bytearray()
            for chunk in download.iter_content(65536):
                if len(content) + len(chunk) > 3 * 1024 * 1024:
                    content.clear()
                    log("Nextcloud file skipped: oversized input", name)
                    break
                content.extend(chunk)
            if content and consumed + len(content) <= 8 * 1024 * 1024:
                sources.append(source_from_file(name, bytes(content)))
                consumed += len(content)
        finally:
            download.close()
    return sources or [{"label": "Nextcloud folder " + folder,
                        "text": "No supported text or PDF files were found.", "images": []}]


def source_from_immich(config, query):
    base = config["url"].rstrip("/")
    headers = {"x-api-key": config["api_key"]}
    response = requests.post(
        base + "/api/search/smart", headers=headers,
        json={"query": query[:200], "page": 1, "size": 6},
        timeout=(5, 30), allow_redirects=False)
    check_service_response(response)
    result = response.json()
    assets = result.get("assets", result)
    items = assets.get("items", []) if isinstance(assets, dict) else assets
    if not isinstance(items, list):
        raise RuntimeError("Immich returned an unexpected smart-search response.")
    if not items:
        return {"label": "Immich photo search", "text": "No matching photos were found.",
                "images": [], "immich_assets": []}
    descriptions, images, candidates = [], [], []
    for index, asset in enumerate(items[:6], 1):
        exif = asset.get("exifInfo") or {}
        people = ", ".join(p.get("name", "") for p in asset.get("people", []) if p.get("name"))
        tags = ", ".join(t.get("name", "") for t in asset.get("tags", []) if t.get("name"))
        details = [
            f"Photo {index}: {asset.get('originalFileName') or asset.get('id', 'unknown')}",
            f"Date: {asset.get('fileCreatedAt') or asset.get('createdAt') or 'unknown'}",
            f"Description: {asset.get('description') or 'not available'}",
            f"Location: {', '.join(x for x in (exif.get('city'), exif.get('state'), exif.get('country')) if x) or 'not available'}",
            f"People: {people or 'not available'}",
            f"Tags: {tags or 'not available'}",
        ]
        descriptions.append("\n".join(details))
        asset_id = asset.get("id")
        if asset_id and len(images) < 4:
            try:
                thumbnail = requests.get(
                    f"{base}/api/assets/{asset_id}/thumbnail", headers=headers,
                    params={"size": "preview"}, timeout=(5, 20), allow_redirects=False,
                    stream=True)
                try:
                    check_service_response(thumbnail)
                    if thumbnail.headers.get("Content-Type", "").startswith("image/"):
                        content = bytearray()
                        for chunk in thumbnail.iter_content(65536):
                            if len(content) + len(chunk) > 5 * 1024 * 1024:
                                content.clear()
                                log("Immich thumbnail skipped: response exceeded 5 MB")
                                break
                            content.extend(chunk)
                        if content:
                            encoded = base64.b64encode(content).decode()
                            images.append(encoded)
                            candidates.append({"id": asset_id,
                                               "description": asset.get("description") or "",
                                               "image": encoded})
                    else:
                        log("Immich thumbnail skipped: unsupported response type")
                finally:
                    thumbnail.close()
            except requests.RequestException as exc:
                log("Immich thumbnail unavailable:", repr(exc))
    return {"label": "Immich photo search", "text": "\n\n".join(descriptions),
            "images": images, "immich_assets": candidates}


def update_immich_descriptions(config, assets):
    headers = {"x-api-key": config["api_key"]}
    updated = 0
    for asset in assets:
        if asset.get("description", "").strip() or not asset.get("image") or not asset.get("id"):
            continue
        caption = chat(
            "Write one concise, factual description of the visible photo. Do not guess "
            "identities, locations, or events that are not clearly visible.",
            VISION_MODEL, [asset["image"]], num_ctx=8192).strip()
        if not caption:
            continue
        response = requests.put(
            f"{config['url'].rstrip('/')}/api/assets/{quote(str(asset['id']), safe='')}",
            headers=headers, json={"description": caption[:2000]},
            timeout=(5, 30), allow_redirects=False)
        check_service_response(response)
        updated += 1
    return updated


def source_from_trilium(config, query):
    response = requests.get(
        config["url"].rstrip("/") + "/etapi/notes",
        headers={"Authorization": config["api_key"]},
        params={"search": query[:200]},
        timeout=(5, 30), allow_redirects=False)
    check_service_response(response)
    result = response.json()
    items = (result if isinstance(result, list)
             else result.get("results", result.get("notes", [])))
    if not isinstance(items, list):
        raise RuntimeError("Trilium returned an unexpected search response.")
    if not items:
        return [{"label": "Trilium search", "text": "No matching notes were found.", "images": []}]
    sources = []
    for item in items[:6]:
        note_id = item.get("noteId") or item.get("id")
        if not note_id:
            continue
        content_response = requests.get(
            config["url"].rstrip("/") + "/etapi/notes/" + quote(str(note_id), safe="") + "/content",
            headers={"Authorization": config["api_key"]},
            timeout=(5, 30), allow_redirects=False)
        check_service_response(content_response)
        text = strip_html(content_response.text)
        sources.append({"label": "Trilium note: " + str(item.get("title", note_id))[:150],
                        "text": text[:5000], "images": []})
    return sources or [{"label": "Trilium search", "text": "No readable matching notes were found.",
                        "images": []}]


def deliver_to_homeassistant(config, title, output):
    response = requests.post(
        config["url"].rstrip("/") + "/api/services/persistent_notification/create",
        headers={"Authorization": "Bearer " + config["token"]},
        json={"title": title[:200], "message": output[:4000]},
        timeout=(5, 30), allow_redirects=False)
    check_service_response(response)


def deliver_to_nextcloud(config, title, output):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    safe_title = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-")[:60] or "AI-task"
    path = "/".join(part for part in
                    (config.get("output_folder", "AI Results").strip("/"), f"{safe_title}-{stamp}.md")
                    if part)
    response = requests.put(
        _nextcloud_url(config, path), auth=(config["username"], config["password"]),
        data=output.encode(), headers={"Content-Type": "text/markdown; charset=utf-8"},
        timeout=(5, 60), allow_redirects=False)
    check_service_response(response)


def deliver_to_trilium(config, title, output):
    parent = config.get("parent_note_id", "").strip()
    if not parent:
        raise ValueError("Set the Trilium parent note ID in System settings before selecting it as an output.")
    response = requests.post(
        config["url"].rstrip("/") + "/etapi/create-note",
        headers={"Authorization": config["api_key"]},
        json={"parentNoteId": parent, "title": title[:200], "type": "text",
              "mime": "text/html", "content": "<pre>" + html.escape(output) + "</pre>"},
        timeout=(5, 30), allow_redirects=False)
    check_service_response(response)


def run_homeassistant_agent(config, prompt):
    payload = {"text": prompt[:12000]}
    if config.get("agent_id"):
        payload["agent_id"] = config["agent_id"]
    response = requests.post(
        config["url"].rstrip("/") + "/api/conversation/process",
        headers={"Authorization": "Bearer " + config["token"]},
        json=payload, timeout=(5, 600), allow_redirects=False)
    check_service_response(response)
    result = response.json().get("response", {})
    speech = result.get("speech", {}).get("plain", {}).get("speech")
    if not speech:
        speech = json.dumps(result, ensure_ascii=False)[:12000]
    return str(speech)


def _ocs_data(response):
    check_service_response(response)
    payload = response.json()
    ocs = payload.get("ocs", payload)
    meta = ocs.get("meta", {})
    if meta and str(meta.get("status", "")).lower() not in ("ok", "200", "successful"):
        raise RuntimeError(meta.get("message") or "Nextcloud Assistant returned an OCS error.")
    return ocs.get("data", {})


def run_nextcloud_assistant(config, prompt, run_id):
    base = config["url"].rstrip("/") + "/ocs/v2.php/textprocessing"
    headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
    response = requests.get(
        base + "/tasktypes", auth=(config["username"], config["password"]),
        headers=headers, timeout=(5, 30), allow_redirects=False)
    task_types = _ocs_data(response)
    if isinstance(task_types, dict):
        task_types = task_types.get("taskTypes", task_types.get("types", []))
    if not isinstance(task_types, list) or not task_types:
        raise RuntimeError("Nextcloud Assistant has no available text-processing task types.")
    available = {item.get("id") for item in task_types if isinstance(item, dict)}
    task_type = config.get("task_type", "core:text2text")
    if available and task_type not in available:
        raise RuntimeError(f"Nextcloud Assistant task type is unavailable: {task_type}")
    response = requests.post(
        base + "/schedule", auth=(config["username"], config["password"]),
        headers=headers,
        data={"input": prompt[:12000], "type": task_type, "appId": "home_ai_hub",
              "identifier": str(run_id)},
        timeout=(5, 30), allow_redirects=False)
    task = _ocs_data(response)
    task_id = task.get("id")
    if task_id is None:
        raise RuntimeError("Nextcloud Assistant did not return a task ID.")
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        response = requests.get(
            base + "/task/" + quote(str(task_id), safe=""),
            auth=(config["username"], config["password"]), headers=headers,
            timeout=(5, 30), allow_redirects=False)
        task = _ocs_data(response)
        status = task.get("status")
        if status is None:
            raise RuntimeError("Nextcloud Assistant returned a task without a status.")
        status_text = str(status).upper()
        if status_text in ("2", "STATUS_SUCCESSFUL", "SUCCESSFUL", "SUCCESS", "DONE"):
            output = task.get("output")
            if output is None:
                raise RuntimeError("Nextcloud Assistant completed without an output.")
            return str(output)
        if status_text in ("3", "4", "STATUS_FAILED", "STATUS_CANCELLED", "FAILED", "CANCELLED"):
            raise RuntimeError(task.get("errorMessage") or task.get("message")
                               or f"Nextcloud Assistant task failed ({status_text}).")
        time.sleep(3)
    raise TimeoutError("Nextcloud Assistant task did not finish within 30 minutes.")


def run_immich_jobs(config, query, job_names):
    if not job_names or any(job_name not in IMMICH_JOB_NAMES for job_name in job_names):
        raise ValueError("Select one or more supported Immich jobs.")
    headers = {"x-api-key": config["api_key"]}
    response = requests.post(
        config["url"].rstrip("/") + "/api/search/smart", headers=headers,
        json={"query": query[:200], "page": 1, "size": 100},
        timeout=(5, 60), allow_redirects=False)
    check_service_response(response)
    result = response.json()
    assets = result.get("assets", result)
    items = assets.get("items", []) if isinstance(assets, dict) else assets
    asset_ids = [item["id"] for item in items[:100]
                 if isinstance(item, dict) and item.get("id")]
    if not asset_ids:
        return "Immich found no matching assets; no jobs were queued."
    queued = []
    for job_name in job_names:
        response = requests.post(
            config["url"].rstrip("/") + "/api/assets/jobs", headers=headers,
            json={"assetIds": asset_ids, "name": job_name},
            timeout=(5, 30), allow_redirects=False)
        check_service_response(response)
        queued.append(job_name)
    return f"Queued Immich jobs ({', '.join(queued)}) for {len(asset_ids)} matching assets."


def _mcp_response(response):
    check_service_response(response)
    content_type = response.headers.get("Content-Type", "")
    if "json" in content_type:
        return response.json()
    messages = []
    for line in response.text.splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data and data != "[DONE]":
                messages.append(json.loads(data))
    if not messages:
        raise RuntimeError("Trilium MCP returned no JSON-RPC response.")
    return messages[-1]


def _mcp_post(config, method, params=None, request_id=None, session_id=None):
    headers = {
        "Authorization": config["api_key"],
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    body = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params is not None:
        body["params"] = params
    response = requests.post(config["url"], headers=headers, json=body,
                             timeout=(5, 120), allow_redirects=False)
    result = _mcp_response(response) if request_id is not None else None
    return result, response.headers.get("Mcp-Session-Id", session_id)


def _safe_trilium_tool(tool):
    name = str(tool.get("name", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
        return False
    lower = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    if any(word in lower for word in ("delete", "remove", "rename", "move", "update",
                                      "edit", "overwrite", "replace", "protect", "restore")):
        return False
    annotations = tool.get("annotations") or {}
    if not isinstance(annotations, dict):
        return False
    if annotations.get("destructiveHint") is True:
        return False
    tokens = set(re.split(r"[_-]+", lower))
    verbs = {"get", "search", "list", "read", "fetch", "create", "append", "add"}
    if lower.split("_", 1)[0] in verbs or tokens.intersection(verbs):
        return True
    return annotations.get("readOnlyHint") is True and any(
        lower.startswith(prefix) for prefix in ("get", "search", "list", "read", "fetch"))


def run_trilium_mcp(config, prompt, model):
    config = dict(config)
    config["url"] = config.get("mcp_url") or config["url"]
    initialize, session_id = _mcp_post(config, "initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "home-ai-hub", "version": "1.0"},
    }, request_id=1)
    if initialize.get("error"):
        raise RuntimeError(initialize["error"].get("message", "Trilium MCP initialization failed."))
    _mcp_post(config, "notifications/initialized", session_id=session_id)
    listed, session_id = _mcp_post(config, "tools/list", {}, request_id=2,
                                   session_id=session_id)
    if listed.get("error"):
        raise RuntimeError(listed["error"].get("message", "Could not list Trilium MCP tools."))
    tool_result = listed.get("result") or {}
    tools = tool_result.get("tools", []) if isinstance(tool_result, dict) else []
    if not isinstance(tools, list):
        raise RuntimeError("Trilium MCP returned an unexpected tool list.")
    safe_tools = [tool for tool in tools if isinstance(tool, dict) and _safe_trilium_tool(tool)]
    if not safe_tools:
        raise RuntimeError("Trilium MCP exposed no safe read/create tools.")
    ollama_tools = [{
        "type": "function",
        "function": {"name": tool["name"], "description": str(tool.get("description", ""))[:1000],
                     "parameters": tool.get("inputSchema", {"type": "object", "properties": {}})},
    } for tool in safe_tools]
    allowed = {tool["name"] for tool in safe_tools}
    messages = [
        {"role": "system", "content": "Use the connected Trilium tools to complete the request. "
         "You may search/read notes and create or append notes. Never delete, edit, move, or rename existing notes. "
         "Do not claim an action succeeded unless a tool confirms it."},
        {"role": "user", "content": prompt[:12000]},
    ]
    next_id, calls = 3, 0
    while calls < 12:
        response = requests.post(
            f"{OLLAMA}/api/chat",
            json={"model": model, "messages": messages, "tools": ollama_tools,
                  "stream": False, "options": {"num_ctx": 16384, "temperature": 0.3}},
            timeout=1800)
        response.raise_for_status()
        assistant = response.json().get("message", {})
        messages.append(assistant)
        tool_calls = assistant.get("tool_calls") or []
        if not tool_calls:
            return re.sub(r"(?s)<think>.*?</think>", "", assistant.get("content", "")).strip()
        for call in tool_calls:
            if calls >= 12:
                break
            function = call.get("function", {})
            name = function.get("name", "")
            arguments = function.get("arguments", {})
            if name not in allowed or not isinstance(arguments, dict):
                result_text = "Tool call rejected: tool is not in the allowed read/create list."
            else:
                try:
                    result, session_id = _mcp_post(
                        config, "tools/call", {"name": name, "arguments": arguments},
                        request_id=next_id, session_id=session_id)
                    next_id += 1
                    if result.get("error"):
                        result_text = result["error"].get("message", "Trilium tool failed.")
                    else:
                        result_text = json.dumps(result.get("result", {}), ensure_ascii=False)[:12000]
                except Exception as exc:
                    result_text = f"Tool call failed: {exc}"
            messages.append({"role": "tool", "name": name, "content": result_text})
            calls += 1
    return "Stopped after 12 Trilium tool calls; review the requested work and run a smaller task."


def build_prompt(preset, note, sources):
    parts = [preset["instruction"].strip()]
    if note.strip():
        parts.append("The reader's request or notes:\n" + note.strip())
    for i, s in enumerate(sources, 1):
        parts.append(f"[Source {i}] {s['label']}\n{s['text']}")
    if any(s["images"] for s in sources):
        parts.append("The attached images belong to the sources above, in order.")
    return "\n\n".join(parts)


# ---------- email ----------
def email_configured():
    return bool(SMTP_HOST and MAIL_FROM)


def send_email(subject, text, html_body=None, to=None, account_id=None):
    to = to or get_recipients(account_id)
    if not to:
        raise RuntimeError("No recipient set. Add one on the Customize tab.")
    if not email_configured():
        raise RuntimeError("Email is not set up. Fill in the SMTP lines in .env and restart.")
    msg = EmailMessage()
    msg["Subject"] = subject.replace("\n", " ")[:200]
    msg["From"] = MAIL_FROM
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    srv = (smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) if SMTP_SECURITY == "ssl"
           else smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30))
    with srv:
        if SMTP_SECURITY == "starttls":
            srv.starttls()
        if SMTP_USER:
            srv.login(SMTP_USER, SMTP_PASSWORD)
        srv.send_message(msg)


def text_as_html(text):
    return ('<div style="font-family:system-ui,sans-serif;max-width:680px"><pre style="white-space:pre-wrap;'
            'font:inherit">' + html.escape(text) + "</pre></div>")


# ---------- tasks (recipes, summaries, anything) ----------
def run_task(rid, preset, note, urls, files, email, services=(), destinations=(),
             nextcloud_path="", native_apps=(), immich_jobs=(), run_local_ai=True):
    with _chat_cancel_lock:
        cancel_event = _chat_cancellations.setdefault(rid, threading.Event())

    def prog(t):
        if not cancel_event.is_set():
            update_run(rid, status="running", detail=t)

    try:
        if cancel_event.is_set():
            update_run(rid, status="cancelled", detail="Stopped by user")
            return
        with pc_job(prog, require_ollama=(run_local_ai or "trilium" in native_apps),
                    cancel_event=cancel_event):
            prog("Collecting sources")
            all_urls = list(dict.fromkeys([u.strip() for u in urls if u.strip()] + URL_RE.findall(note)))[:5]
            sources = []
            for u in all_urls:
                prog(f"Reading {u[:70]}")
                sources.append(source_from_url(u, prog))
            for name, data in files:
                sources.append(source_from_file(name, data))
            account_id = (get_run(rid) or {}).get("account_id")
            configured = get_services(account_id)
            immich_assets = []
            native_results = []
            native_prompt = build_prompt(preset, note, [])
            for app_name in native_apps:
                config = configured.get(app_name, {})
                prog(f"Running native {service_label(app_name)} AI task")
                if app_name == "homeassistant":
                    result = run_homeassistant_agent(config, native_prompt)
                elif app_name == "nextcloud":
                    result = run_nextcloud_assistant(config, native_prompt, rid)
                elif app_name == "immich":
                    result = run_immich_jobs(config, note, immich_jobs)
                elif app_name == "trilium":
                    result = run_trilium_mcp(config, native_prompt, TEXT_MODEL)
                else:
                    raise ValueError(f"Unsupported native AI app: {app_name}")
                native_results.append({
                    "label": service_label(app_name) + " native AI result",
                    "text": result, "images": [],
                })
            for service in services:
                config = configured.get(service, {})
                prog(f"Working with {service_label(service)}")
                if service == "homeassistant":
                    sources.append(source_from_homeassistant(config, note))
                elif service == "nextcloud":
                    sources.extend(source_from_nextcloud(config, nextcloud_path))
                elif service == "immich":
                    source = source_from_immich(config, note)
                    sources.append(source)
                    immich_assets = source.get("immich_assets", [])
                elif service == "trilium":
                    sources.extend(source_from_trilium(config, note))
            if "immich" in destinations and "immich" not in services:
                source = source_from_immich(configured["immich"], note)
                sources.append(source)
                immich_assets = source.get("immich_assets", [])
            images = [im for s in sources for im in s["images"]][:12]
            sources.extend(native_results)
            prompt = build_prompt(preset, note, sources)
            model = VISION_MODEL if images or preset.get("vision") else TEXT_MODEL
            latest_raw = ""
            if run_local_ai:
                last_update = 0.0
                def stream_update(text):
                    nonlocal last_update, latest_raw
                    latest_raw = text
                    if cancel_event.is_set():
                        return
                    now = time.monotonic()
                    if now - last_update >= 0.4:
                        update_run(rid, status="running", detail="Generating response",
                                   output=_visible_stream_text(text), raw_output=text)
                        last_update = now
                out = chat(prompt, model, images or None, num_ctx=16384,
                           on_update=stream_update, cancel_event=cancel_event, run_id=rid)
            elif native_results:
                out = "\n\n".join(f"{result['label']}:\n{result['text']}"
                                  for result in native_results)
            else:
                raise ValueError("Enable local AI or select a native app AI task.")
            if cancel_event.is_set():
                update_run(rid, status="cancelled", detail="Stopped by user")
                return
            if not out.strip():
                raise RuntimeError("The selected AI task returned an empty result.")
            update_run(rid, status="running", detail="", output=out, raw_output=latest_raw)
            immich_count = None
            if "immich" in destinations:
                prog("Adding missing Immich photo descriptions")
                immich_count = update_immich_descriptions(configured["immich"], immich_assets)
        initial_detail = (f"Added descriptions to {immich_count} Immich photos"
                          if immich_count else "")
        update_run(rid, status="done", detail=initial_detail, output=out, raw_output=latest_raw)
        delivery_errors = []
        account_id = (get_run(rid) or {}).get("account_id")
        configured = get_services(account_id)
        for destination in destinations:
            try:
                title = (get_run(rid) or {}).get("title", "AI task")
                if destination == "homeassistant":
                    deliver_to_homeassistant(configured[destination], title, out)
                elif destination == "nextcloud":
                    deliver_to_nextcloud(configured[destination], title, out)
                elif destination == "trilium":
                    deliver_to_trilium(configured[destination], title, out)
            except Exception as e:
                delivery_errors.append(f"{service_label(destination)}: {e}")
        if email:
            try:
                r = get_run(rid)
                send_email(r["title"], out, text_as_html(out), account_id=r.get("account_id"))
                update_run(rid, emailed=1)
            except Exception as e:
                delivery_errors.append(f"Email: {e}")
        if delivery_errors:
            update_run(rid, status="error", detail=("Delivery failed: " + "; ".join(delivery_errors))[:500])
    except Exception as e:
        if cancel_event.is_set():
            update_run(rid, status="cancelled", detail="Stopped by user")
        else:
            log("task failed:", repr(e))
            update_run(rid, status="error", detail=str(e)[:500])
    finally:
        with _chat_cancel_lock:
            _chat_cancellations.pop(rid, None)


def run_chat(rid, messages):
    with _chat_cancel_lock:
        cancel_event = _chat_cancellations.setdefault(rid, threading.Event())

    def prog(t):
        if not cancel_event.is_set():
            update_run(rid, status="running", detail=t)

    try:
        if cancel_event.is_set():
            update_run(rid, status="cancelled", detail="Stopped by user")
            return
        with pc_job(prog, cancel_event=cancel_event):
            last_update = 0.0
            latest_raw = ""
            def stream_update(text):
                nonlocal last_update, latest_raw
                latest_raw = text
                if cancel_event.is_set():
                    return
                now = time.monotonic()
                if now - last_update >= 0.4:
                    update_run(rid, status="running", detail="Generating response",
                               output=_visible_stream_text(text), raw_output=text)
                    last_update = now
            out = chat("", TEXT_MODEL, num_ctx=16384, messages=messages,
                       on_update=stream_update, cancel_event=cancel_event, run_id=rid)
        if cancel_event.is_set():
            update_run(rid, status="cancelled", detail="Stopped by user")
        else:
            update_run(rid, status="done", detail="", output=out, raw_output=latest_raw)
    except Exception as e:
        if cancel_event.is_set():
            update_run(rid, status="cancelled", detail="Stopped by user")
        else:
            log("chat failed:", repr(e))
            update_run(rid, status="error", detail=str(e)[:500])
    finally:
        with _chat_cancel_lock:
            _chat_cancellations.pop(rid, None)


def cancel_ai_run(rid, account_id=None):
    run = get_run(rid, account_id)
    if not run or run["kind"] not in ("chat", "task", "paperless"):
        raise LookupError("AI run not found.")
    if run["status"] not in ("queued", "running"):
        raise RuntimeError("This AI run is no longer active.")
    with _chat_cancel_lock:
        cancel_event = _chat_cancellations.setdefault(rid, threading.Event())
        cancel_event.set()
        response = _active_chat_responses.get(rid)
    if response is not None:
        response.close()
    update_run(rid, status="cancelled", detail="Stopped by user")


def enqueue_task(preset_id, note, urls, files, email, title=None, account_id=None,
                 services=(), destinations=(), nextcloud_path="", native_apps=(),
                 immich_jobs=(), run_local_ai=True):
    preset = next((p for p in get_presets(account_id) if p["id"] == preset_id), None)
    if not preset:
        raise ValueError("Unknown preset")
    if not isinstance(services, (list, tuple)) or any(s not in SERVICE_NAMES for s in services):
        raise ValueError("Select valid AI service sources.")
    services = tuple(dict.fromkeys(services))
    if not isinstance(destinations, (list, tuple)) or any(
            target not in SERVICE_DESTINATIONS for target in destinations):
        raise ValueError("Select valid result destinations.")
    destinations = tuple(dict.fromkeys(destinations))
    if not isinstance(native_apps, (list, tuple)) or any(
            name not in SERVICE_NAMES for name in native_apps):
        raise ValueError("Select valid native AI apps.")
    native_apps = tuple(dict.fromkeys(native_apps))
    if not isinstance(immich_jobs, (list, tuple)) or any(
            job not in IMMICH_JOB_NAMES for job in immich_jobs):
        raise ValueError("Select valid Immich jobs.")
    immich_jobs = tuple(dict.fromkeys(immich_jobs))
    if immich_jobs and "immich" not in native_apps:
        raise ValueError("Select the Immich native task to use Immich jobs.")
    if not isinstance(run_local_ai, bool):
        raise ValueError("Run local AI must be a boolean.")
    if (services or destinations or native_apps) and not str(note or "").strip():
        raise ValueError("Add a task request when using connected services.")
    if "immich" in native_apps and not immich_jobs:
        raise ValueError("Choose at least one Immich job.")
    if not run_local_ai and not native_apps:
        raise ValueError("Enable local AI or select a native app AI task.")
    if not run_local_ai and (services or urls or files):
        raise ValueError("Connected data sources, links, and files require the hub's local AI model.")
    if not run_local_ai and "trilium" in native_apps:
        raise ValueError("Trilium MCP requires the hub's local AI model.")
    if not run_local_ai and "immich" in destinations:
        raise ValueError("Immich photo descriptions require the hub's local AI model.")
    configured = get_services(account_id)
    for service in services:
        if not public_services(account_id)[service]["configured"]:
            raise ValueError(f"{service_label(service)} is not configured in System settings.")
    for destination in destinations:
        if not public_services(account_id)[destination]["configured"]:
            raise ValueError(f"{service_label(destination)} is not configured in System settings.")
    if "nextcloud" in services and not str(nextcloud_path or "").strip():
        raise ValueError("Enter a Nextcloud source folder.")
    if ("nextcloud" in services and "nextcloud" in destinations
            and str(nextcloud_path).strip().strip("/").casefold()
            == configured["nextcloud"].get("output_folder", "").strip("/").casefold()):
        raise ValueError("Use different Nextcloud source and result folders to avoid reprocessing generated reports.")
    if "nextcloud" in services:
        _nextcloud_url(configured["nextcloud"], nextcloud_path)
    if "trilium" in destinations and not configured.get("trilium", {}).get("parent_note_id"):
        raise ValueError("Set the Trilium parent note ID in System settings.")
    for service in native_apps:
        if not public_services(account_id)[service]["configured"]:
            raise ValueError(f"{service_label(service)} is not configured in System settings.")
    if "trilium" in native_apps and not configured.get("trilium", {}).get("mcp_url"):
        raise ValueError("Set the Trilium MCP server URL in System settings.")
    first_line = note.strip().split("\n")[0][:50] if note.strip() else ""
    rid = new_run("task", title or (preset["name"] + (": " + first_line if first_line else "")), account_id=account_id)
    with _chat_cancel_lock:
        _chat_cancellations[rid] = threading.Event()
    put_job(("task", rid, preset, note, urls, files, email, services, destinations,
             nextcloud_path, native_apps, immich_jobs, run_local_ai))
    return rid


def enqueue_chat(note, account_id=None, history=None):
    note = str(note or "").strip()[:4000]
    if not note:
        raise ValueError("Enter a message.")
    if history is None:
        history = []
    if not isinstance(history, list):
        raise ValueError("Chat history must be a list of messages.")
    messages = []
    for message in history[-10:]:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            raise ValueError("Chat history contains an invalid message.")
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("Chat history contains an invalid message.")
        messages.append({"role": message["role"], "content": content[:2000]})
    messages.append({"role": "user", "content": note})
    with _job_lock:
        with _lock:
            if state["worker_busy"] or state["paused"] or jobs.qsize():
                raise RuntimeError("The chatbot is unavailable while background work is active or paused.")
        rid = new_run("chat", "Chat", account_id=account_id)
        with _chat_cancel_lock:
            _chat_cancellations[rid] = threading.Event()
        jobs.put(("chat", rid, messages))
        _job_ready.set()
    return rid


# ---------- news briefing ----------
SCORE_SCHEMA = {"type": "object",
                "properties": {"importance": {"type": "integer"},
                               "topics": {"type": "array", "items": {"type": "string"}},
                               "summary": {"type": "string"}},
                "required": ["importance", "topics", "summary"]}
PROMPT_VERSION = "v1"
STOP = set("the and for with from that this are was were has have had its his her their says say said "
           "after over into about new will can could would more than not you your what how why who".split())


def fresh_items(s):
    if not (FRESH_URL and FRESH_USER and FRESH_PASS):
        raise RuntimeError("FreshRSS settings are missing in .env")
    base = FRESH_URL.rstrip("/") + "/api/greader.php"
    r = requests.post(base + "/accounts/ClientLogin",
                      data={"Email": FRESH_USER, "Passwd": FRESH_PASS}, timeout=30)
    r.raise_for_status()
    m = re.search(r"Auth=(\S+)", r.text)
    if not m:
        raise RuntimeError("FreshRSS login failed. Check the API password.")
    params = {"n": s["max_items"], "output": "json",
              "ot": int(time.time() - s["lookback_hours"] * 3600)}
    if not s["include_read"]:
        params["xt"] = "user/-/state/com.google/read"
    r = requests.get(base + "/reader/api/0/stream/contents/reading-list", params=params,
                     headers={"Authorization": f"GoogleLogin auth={m.group(1)}"}, timeout=90)
    r.raise_for_status()
    items = []
    for it in r.json().get("items", []):
        link = ((it.get("canonical") or it.get("alternate") or [{}])[0]).get("href", "")
        label = next((c.rsplit("/", 1)[-1] for c in it.get("categories", []) if "/label/" in c), "")
        body = (it.get("summary") or it.get("content") or {}).get("content", "")
        items.append({"id": it["id"], "title": (it.get("title") or "").strip(), "url": link,
                      "source": (it.get("origin") or {}).get("title", ""), "label": label,
                      "text": strip_html(body)[:3000]})
    return items


def title_tokens(title):
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 2 and w not in STOP}


def same_story(a, b):
    """Headlines about one event share several distinctive words, whatever else they add."""
    common = len(a & b)
    small = min(len(a), len(b))
    return small > 0 and ((common >= 3 and common / small >= 0.5) or (common >= 2 and common / small >= 0.8))


def cluster(items):
    """Group items that report the same story. More independent sources = bigger story."""
    groups = []
    for it in items:
        t = title_tokens(it["title"])
        for g in groups:
            if same_story(t, g["tokens"]):
                g["members"].append(it)
                break
        else:
            groups.append({"tokens": t, "members": [it]})
    out = []
    for g in groups:
        rep = max(g["members"], key=lambda m: len(m["text"]))
        out.append({"rep": rep, "coverage": len({m["source"] or m["id"] for m in g["members"]})})
    return out


def focus_hash(focuses):
    return hashlib.sha1((PROMPT_VERSION + json.dumps(focuses, sort_keys=True)).encode()).hexdigest()[:12]


def score_story(rep, focuses, fh):
    cached = sql("SELECT data FROM scores WHERE item_id=? AND fhash=?", (rep["id"], fh))
    if cached:
        return json.loads(cached[0]["data"])
    focus_lines = "\n".join(f"- {f['name']}: {f['description']}" for f in focuses) or "(none)"
    prompt = (
        "You are the news editor for one reader. Judge this story.\n"
        "importance, 0 to 10: 10 = a major event with wide, lasting impact that any informed person should "
        "know today; 7 = a significant development in its field; 4 = minor or routine; 0 to 2 = clickbait, "
        "ads, listicles, opinion fluff, gossip. New developments beat commentary on old news.\n\n"
        f"Title: {rep['title']}\nSource: {rep['source']}"
        + (f" (feed category: {rep['label']})" if rep["label"] else "")
        + f"\nText: {rep['text'][:1500]}\n\nFocus areas (use only these names):\n{focus_lines}\n\n"
        "Return JSON. importance: integer. topics: the focus area names this story clearly belongs to "
        "(may be empty). summary: at most 2 plain sentences saying what happened, no hype.")
    d = json.loads(chat(prompt, TEXT_MODEL, schema=SCORE_SCHEMA))
    wanted = {str(t).lower() for t in d.get("topics", [])}
    res = {"importance": num(d["importance"], 0, 10, 0),
           "topics": [f["name"] for f in focuses if f["name"].lower() in wanted],
           "summary": str(d["summary"]).strip()}
    sql("INSERT OR REPLACE INTO scores VALUES(?,?,?)", (rep["id"], fh, json.dumps(res)))
    return res


def assemble(scored, s):
    """scored: dicts with rep, coverage, importance, topics, summary, score. Returns [(heading, [items])]."""
    ranked = sorted(scored, key=lambda x: -x["score"])
    top = [x for x in ranked if x["score"] >= s["min_importance"]][:s["top_n"]]
    used = {x["rep"]["id"] for x in top}
    sections = [("Top stories", top)]
    floor = max(s["min_importance"] - 2, 1)
    for f in s["focuses"]:
        pool = [x for x in ranked if f["name"] in x["topics"] and x["rep"]["id"] not in used and x["score"] >= floor]
        pick = pool[:f["count"]]
        used.update(x["rep"]["id"] for x in pick)
        sections.append((f["name"], pick))
    return sections


def render_briefing(sections, n_articles, n_stories, when):
    esc = html.escape
    h = ['<div style="font-family:system-ui,-apple-system,sans-serif;max-width:680px;margin:0 auto;'
         'color:#1a1a1a;line-height:1.45">',
         f'<h1 style="font-size:22px;margin:0 0 4px">Your briefing</h1>'
         f'<div style="color:#666;font-size:13px;margin-bottom:18px">{esc(when)} · read {n_articles} '
         f'articles, {n_stories} distinct stories</div>']
    t = [f"Your briefing, {when}", f"Read {n_articles} articles, {n_stories} distinct stories.", ""]
    for heading, items in sections:
        if not items:
            continue
        h.append(f'<h2 style="font-size:17px;margin:22px 0 8px;border-bottom:1px solid #ddd;'
                 f'padding-bottom:4px">{esc(heading)}</h2>')
        t += [heading.upper(), ""]
        for x in items:
            r = x["rep"]
            meta = " · ".join(p for p in [r["source"], f"{x['score']:.1f}/10",
                                          f"{x['coverage']} sources" if x["coverage"] > 1 else ""] if p)
            title = esc(r["title"] or "(no title)")
            head = (f'<a href="{esc(r["url"])}" style="color:#0b57d0;text-decoration:none;font-weight:600">'
                    f'{title}</a>') if r["url"] else f"<b>{title}</b>"
            h.append(f'<p style="margin:0 0 14px">{head}<br><span style="color:#666;font-size:12px">'
                     f'{esc(meta)}</span><br>{esc(x["summary"])}</p>')
            t += [f"{r['title']} ({meta})", x["summary"], r["url"], ""]
    if not any(items for _, items in sections):
        h.append("<p>Nothing met your importance threshold today.</p>")
        t.append("Nothing met your importance threshold today.")
    h.append("</div>")
    return "".join(h), "\n".join(t)


def build_briefing(rid):
    with _lock:
        state["busy"] += 1
    try:
        r = get_run(rid)
        if not r or r["status"] not in ("queued", "running"):
            return
        s = get_briefing_settings(r.get("account_id"))
        update_briefing(rid, status="running", detail="Fetching articles from FreshRSS")
        items = fresh_items(s)
        if briefing_cancelled(rid):
            return
        when = datetime.datetime.now().strftime("%A %d %B %Y")
        if not items:
            html_out, text_out = render_briefing([("Top stories", [])], 0, 0, when)
            update_briefing(rid, status="ready", detail="No articles in the window", output=html_out, extra=text_out)
            aid = r.get("account_id")
            if aid is not None and r.get("auto") and not briefing_cancelled(rid):
                account_kv_set(aid, "last_build", datetime.date.today().isoformat())
            return
        groups = cluster(items)
        fh = focus_hash(s["focuses"])
        scored = []
        with pc_job(lambda t: update_briefing(rid, status="running", detail=t)):
            for n, g in enumerate(groups, 1):
                if briefing_cancelled(rid):
                    return
                update_briefing(rid, detail=f"Scoring story {n} of {len(groups)}")
                try:
                    res = score_story(g["rep"], s["focuses"], fh)
                except Exception as e:
                    log("skip story:", e)
                    continue
                score = min(10.0, res["importance"] + 0.5 * min(g["coverage"] - 1, 3))
                scored.append({**g, **res, "score": score})
        sql("DELETE FROM scores WHERE rowid NOT IN (SELECT rowid FROM scores ORDER BY rowid DESC LIMIT 5000)")
        sections = assemble(scored, s)
        shown = sum(len(i) for _, i in sections)
        html_out, text_out = render_briefing(sections, len(items), len(groups), when)
        if briefing_cancelled(rid):
            return
        update_briefing(rid, status="ready", output=html_out, extra=text_out,
                        detail=f"{shown} stories chosen from {len(items)} articles")
        aid = r.get("account_id")
        if aid is not None and r.get("auto") and not briefing_cancelled(rid):
            account_kv_set(aid, "last_build", datetime.date.today().isoformat())
    except Exception as e:
        log("briefing failed:", repr(e))
        update_briefing(rid, status="error", detail=str(e)[:500])
    finally:
        with _lock:
            state["busy"] -= 1
            state["last"] = time.time()


def send_briefing(rid):
    r = get_run(rid)
    if not r:
        raise RuntimeError("That briefing is not ready yet.")
    if r["status"] == "sent" and r["emailed"] == 1:
        return
    if r["status"] != "ready":
        raise RuntimeError("That briefing is not ready yet.")
    with _lock:
        r = get_run(rid)
        if r["status"] == "sent" and r["emailed"] == 1:
            return
        if r["status"] != "ready":
            raise RuntimeError("That briefing is not ready yet.")
        update_run(rid, status="sending")
    try:
        send_email(r["title"], r["extra"] or strip_html(r["output"]), r["output"], account_id=r.get("account_id"))
    except Exception as e:
        update_run(rid, status="ready", detail=f"Email failed: {e}")
        raise
    update_run(rid, status="sent", emailed=1)


def enqueue_briefing(auto=0, account_id=None):
    rid = new_run("briefing", "Briefing " + datetime.date.today().strftime("%a %d %b"), auto=auto, account_id=account_id)
    put_job(("build", rid))
    return rid


def briefing_cancelled(rid):
    rows = sql("SELECT status FROM runs WHERE id=? AND kind='briefing'", (rid,))
    return not rows or rows[0]["status"] == "cancelled"


def update_briefing(rid, **fields):
    if not fields:
        return
    with _lock:
        _db.execute(
            "UPDATE runs SET " + ",".join(f"{key}=?" for key in fields)
            + " WHERE id=? AND kind='briefing' AND status IN ('queued','running')",
            (*fields.values(), rid))
        _db.commit()


def cancel_briefing(rid, account_id=None):
    with _lock:
        if account_id is None:
            row = _db.execute(
                "SELECT status FROM runs WHERE id=? AND kind='briefing'", (rid,)).fetchone()
        else:
            row = _db.execute(
                "SELECT status FROM runs WHERE id=? AND kind='briefing' AND account_id=?",
                (rid, account_id)).fetchone()
        if not row:
            raise LookupError("Briefing not found.")
        if row["status"] not in ("queued", "running"):
            raise RuntimeError("Only queued or running briefings can be cancelled.")
        _db.execute(
            "UPDATE runs SET status='cancelled', detail='Cancelled by user' "
            "WHERE id=? AND kind='briefing' AND status IN ('queued','running')",
            (rid,))
        _db.commit()
        return True


# ---------- scheduler ----------
def tick(now=None):
    """Called every 30 seconds: starts the morning build, sends it on time, runs scheduled tasks."""
    now = now or datetime.datetime.now()
    today = now.date().isoformat()
    grace = datetime.timedelta(hours=3)
    for account in list_accounts():
        aid = account["id"]
        s = get_briefing_settings(aid)
        if s["enabled"]:
            hh, mm = map(int, s["deliver_time"].split(":"))
            deliver = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            start = deliver - datetime.timedelta(minutes=s["prep_minutes"])
            build_key = account_key(aid, "last_build")
            attempt_key = account_key(aid, "last_build_attempt")
            if start <= now <= deliver + grace:
                day_start = datetime.datetime.combine(now.date(), datetime.time.min).timestamp()
                next_day = datetime.datetime.combine(now.date() + datetime.timedelta(days=1),
                                                     datetime.time.min).timestamp()
                existing = sql(
                    "SELECT id,status FROM runs WHERE kind='briefing' AND account_id=? AND auto=1 "
                    "AND created>=? AND created<? ORDER BY id LIMIT 2", (aid, day_start, next_day))
                if existing:
                    if len(existing) == 1 and existing[0]["status"] == "error":
                        enqueue_briefing(auto=1, account_id=aid)
                else:
                    if kv_get(build_key) != today and kv_get(attempt_key) != today:
                        enqueue_briefing(auto=1, account_id=aid)
                        kv_set(attempt_key, today)
            if now >= deliver:
                for r in sql("SELECT id,created FROM runs WHERE kind='briefing' AND status='ready' AND auto=1 AND emailed=0 AND account_id=?", (aid,)):
                    run_date = datetime.datetime.fromtimestamp(r["created"]).date().isoformat()
                    if run_date != today:
                        continue
                    try:
                        send_briefing(r["id"])
                    except Exception as e:
                        update_run(r["id"], auto=0, detail=f"Email failed: {e}")
        for hook in tick_hooks:
            try:
                hook(aid, now)
            except Exception as e:
                log("scheduled integration failed:", e)
        for sc in get_schedules(aid):
            if not sc.get("enabled", True):
                continue
            hh, mm = map(int, sc["time"].split(":"))
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if now.weekday() in sc["days"] and due <= now <= due + grace and sc.get("last_run") != today:
                try:
                    queued = sc.get("queue") and queue_schedule
                    if queued:
                        queue_schedule(sc, aid)
                    else:
                        enqueue_task(sc["preset_id"], sc.get("note", ""), sc.get("urls", []), [],
                                     sc.get("email", True),
                                     title=sc["name"], account_id=aid,
                                     services=sc.get("services", []),
                                     destinations=sc.get("destinations", []),
                                     nextcloud_path=sc.get("nextcloud_path", ""),
                                     native_apps=sc.get("native_apps", []),
                                     immich_jobs=sc.get("immich_jobs", []),
                                     run_local_ai=sc.get("run_local_ai", True))
                    with _cfg_lock:
                        items = get_schedules(aid)
                        for item in items:
                            if item["id"] == sc["id"]:
                                item["last_run"] = today
                        account_kv_set(aid, "schedules", items)
                except Exception as e:
                    log("schedule failed:", e)


def worker_loop():
    while True:
        _job_ready.wait()
        with _job_lock:
            try:
                job = jobs.get_nowait()
            except queue.Empty:
                _job_ready.clear()
                continue
            if jobs.empty():
                _job_ready.clear()
            with _lock:
                state["worker_busy"] = True
        try:
            if state["paused"]:
                put_job(job)
                with _lock:
                    state["worker_busy"] = False
                time.sleep(1)
                continue
            if job[0] == "build":
                build_briefing(job[1])
            elif job[0] == "task":
                run_task(*job[1:])
            elif job[0] == "chat":
                run_chat(*job[1:])
            elif job[0] in job_handlers:
                job_handlers[job[0]](*job[1:])
        except Exception as e:
            log("worker error:", repr(e))
        finally:
            with _lock:
                state["worker_busy"] = False


def scheduler_loop():
    while True:
        try:
            tick()
        except Exception as e:
            log("scheduler error:", repr(e))
        time.sleep(30)


def init():
    aid = ensure_default_account(env("HUB_PASSWORD"), env("HUB_ACCOUNT_NAME", "admin"))
    sql("UPDATE runs SET account_id=? WHERE account_id IS NULL", (aid,))
    legacy = {
        "briefing": kv_get("briefing"),
        "general": kv_get("general"),
        "services": kv_get("services"),
        "presets": kv_get("presets"),
        "schedules": kv_get("schedules"),
    }
    for key, value in legacy.items():
        if value is not None and account_kv_get(aid, key) is None:
            account_kv_set(aid, key, value)
    today = datetime.date.today().isoformat()
    interrupted_briefings = sql(
        "SELECT id,created,status FROM runs WHERE kind='briefing' "
        "AND status IN ('queued','running','sending')"
    )
    for r in interrupted_briefings:
        run_date = (datetime.datetime.fromtimestamp(r["created"]).date().isoformat()
                    if r.get("created") else "")
        if run_date == today:
            if r["status"] == "sending":
                update_run(r["id"], status="ready", detail="Restarted before delivery; ready to retry")
            else:
                update_run(r["id"], status="queued", detail="Restarted; waiting to resume")
                put_job(("build", r["id"]))
        else:
            update_run(r["id"], status="error", detail="Interrupted by a restart")
    sql("UPDATE runs SET status='error', detail='Interrupted by a restart' "
        "WHERE kind!='briefing' AND status IN ('queued','running','sending')")
    get_presets(aid)
    set_paused(bool(kv_get("paused", False)))


def system_status(account_id=None):
    with _lock:
        busy = state["busy"]
        worker_busy = state["worker_busy"]
        paused = state["paused"]
        auto_poweroff_disabled = state["auto_poweroff_disabled"]
        queued = jobs.qsize()
    general = account_kv_get(account_id, "general", {}) if account_id is not None else (kv_get("general") or {})
    recipients = get_recipients(account_id) if MAIL_TO or (general or {}).get("recipients") else []
    with _health_lock:
        health = dict(_health)
    return {"pc_up": health["pc_up"], "pc_on": health["pc_on"],
            "email_ready": email_configured(), "recipients": recipients,
            "freshrss_ready": bool(FRESH_URL and FRESH_USER and FRESH_PASS),
            "text_model": TEXT_MODEL, "vision_model": VISION_MODEL, "pc_ip": PC_IP,
            "busy": busy, "worker_busy": worker_busy, "paused": paused, "queued": queued,
            "auto_poweroff_disabled": auto_poweroff_disabled,
            "active_sessions": health["active_sessions"],
            "session_check_ok": health["session_check_ok"],
            "session_state": health["session_state"],
            "health_checked": health["checked"] is not None}


def set_paused(paused):
    paused = bool(paused)
    with _lock:
        state["paused"] = paused
    kv_set("paused", paused)
    return state["paused"]


def set_auto_poweroff_disabled(disabled):
    with _lock:
        state["auto_poweroff_disabled"] = bool(disabled)
        return state["auto_poweroff_disabled"]
