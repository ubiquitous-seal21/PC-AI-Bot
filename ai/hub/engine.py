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
import tempfile
import threading
import time
import uuid
from email.message import EmailMessage
from urllib.parse import urljoin, urlparse

import requests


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
  emailed INTEGER DEFAULT 0, auto INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS scores(item_id TEXT, fhash TEXT, data TEXT, PRIMARY KEY(item_id, fhash));
""")
run_columns = {r["name"] for r in _db.execute("PRAGMA table_info(runs)").fetchall()}
if "account_id" not in run_columns:
    _db.execute("ALTER TABLE runs ADD COLUMN account_id INTEGER")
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
        if kind:
            return sql(f"SELECT {cols} FROM runs WHERE kind=? AND account_id=? ORDER BY id DESC LIMIT ?", (kind, account_id, limit))
        return sql(f"SELECT {cols} FROM runs WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit))
    if kind:
        return sql(f"SELECT {cols} FROM runs WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit))
    return sql(f"SELECT {cols} FROM runs ORDER BY id DESC LIMIT ?", (limit,))


def recent_errors(account_id=None, limit=5):
    cols = "id,kind,title,created,detail"
    if account_id is None:
        return sql(f"SELECT {cols} FROM runs WHERE status='error' OR detail LIKE 'Email failed:%' "
                   "ORDER BY id DESC LIMIT ?", (limit,))
    return sql(f"SELECT {cols} FROM runs WHERE account_id=? "
               "AND (status='error' OR detail LIKE 'Email failed:%') ORDER BY id DESC LIMIT ?",
               (account_id, limit))


# ---------- settings, presets, schedules ----------
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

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
        item = {
            "id": str(raw.get("id") or uuid.uuid4().hex[:8]),
            "name": str(raw.get("name", "")).strip()[:80] or "Scheduled task",
            "preset_id": raw["preset_id"], "note": str(raw.get("note", ""))[:4000],
            "urls": [u.strip() for u in raw_urls if u.strip()][:5],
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
    pkt = magic_packet()
    addresses = []
    for addr in (LAN_BROADCAST, "255.255.255.255"):
        addr = str(addr).strip()
        if addr and addr not in addresses:
            addresses.append(addr)
    if not addresses:
        raise ValueError("LAN_BROADCAST is empty")

    if os.path.exists("/var/run/docker.sock"):
        try:
            image_result = run(["docker", "inspect", "ai-hub", "--format", "{{.Image}}"], 10)
            if image_result.returncode != 0:
                raise RuntimeError(image_result.stderr.strip() or "could not inspect ai-hub image")
            image = image_result.stdout.strip()
            mac = re.sub(r"[^0-9a-fA-F]", "", PC_MAC)
            code = (
                "import socket,sys;"
                "mac=bytes.fromhex(sys.argv[1]);"
                "packet=b'\\xff'*6+mac*16;"
                "addresses=[x for x in sys.argv[2:] if x];"
                "sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);"
                "sock.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1);"
                "[sock.sendto(packet,(addr,9)) for addr in addresses];"
                "sock.close()"
            )
            helper = run([
                "docker", "run", "--rm", "--network", "host",
                "--entrypoint", "python", image, "-c", code, mac, *addresses
            ], 20)
            if helper.returncode != 0:
                raise RuntimeError(helper.stderr.strip() or "host-network helper returned a failure")
            return
        except Exception as e:
            raise RuntimeError(f"Could not send Wake-on-LAN from the host network: {e}") from e

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for addr in addresses:
            s.sendto(pkt, (addr, 9))
        s.close()
        return
    except OSError as e:
        raise RuntimeError(f"Could not send Wake-on-LAN magic packet: {e}")


def ensure_pc(timeout=300):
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
        time.sleep(5)
        if ollama_up():
            if sent_wake:
                with _lock:
                    state["we_woke"] = True
            time.sleep(3)
            log("PC is up")
            return
    if host_up:
        raise RuntimeError("The PC is on, but Ollama is not responding. Check the Ollama service on the PC.")
    raise RuntimeError("The PC did not come up (Wake-on-LAN or Ollama problem)")


@contextlib.contextmanager
def pc_job(prog=None):
    with _power_lock:
        with _lock:
            state["busy"] += 1
        try:
            if prog:
                prog("Waking the PC" if not ollama_up() else "Thinking")
            ensure_pc()
            if prog:
                prog("Thinking")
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
        if idle and woke and power_off_pc_if_idle():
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
def chat(prompt, model, images=None, schema=None, num_ctx=8192, messages=None):
    if model.startswith("qwen3") and "vl" not in model and schema:
        prompt = "/no_think\n" + prompt
    msg = {"role": "user", "content": prompt}
    if images:
        msg["images"] = images
    payload = {"model": model, "messages": messages or [msg], "stream": False,
               "options": {"num_ctx": num_ctx, "temperature": 0.3}}
    if schema:
        payload["format"] = schema
    r = requests.post(f"{OLLAMA}/api/chat", json=payload, timeout=1800)
    r.raise_for_status()
    out = r.json()["message"]["content"]
    return re.sub(r"(?s)<think>.*?</think>", "", out).strip()


# ---------- sources: links, videos, files ----------
URL_RE = re.compile(r"https?://[^\s<>\"')]+")


def validate_public_url(url):
    """Require HTTP(S) and reject DNS names that resolve into private networks."""
    parsed = urlparse(str(url).strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("Only public HTTP and HTTPS links are allowed.")
    if parsed.username or parsed.password:
        raise RuntimeError("Links containing credentials are not allowed.")
    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise RuntimeError("Local and loopback links are not allowed.")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                                                            type=socket.SOCK_STREAM)}
    except socket.gaierror as e:
        raise RuntimeError(f"Could not resolve link host: {hostname}") from e
    if not addresses:
        raise RuntimeError("Could not resolve link host.")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if not ip.is_global:
            raise RuntimeError("Links to private, loopback, link-local, or reserved networks are not allowed.")
    return str(parsed.geturl())


def public_http_get(url, timeout=30):
    current = validate_public_url(url)
    for _ in range(5):
        r = requests.get(current, timeout=timeout, allow_redirects=False,
                         headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code in (301, 302, 303, 307, 308):
            location = r.headers.get("Location")
            if not location:
                r.raise_for_status()
            current = validate_public_url(urljoin(current, location))
            continue
        r.raise_for_status()
        return r
    raise RuntimeError("The link redirected too many times.")


def video_info(url):
    url = validate_public_url(url)
    try:
        p = run(["yt-dlp", "--skip-download", "--no-playlist", "--dump-single-json", url], 90)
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
    run(["yt-dlp", "--skip-download", "--no-playlist", "--write-subs", "--write-auto-subs",
         "--sub-langs", f"{SUB_LANG}.*,{SUB_LANG}", "--convert-subs", "srt",
         "-o", f"{d}/sub", url], 180)
    files = sorted(glob.glob(f"{d}/sub*.srt"))
    return srt_to_text(open(files[0], encoding="utf-8", errors="ignore").read()) if files else ""


_whisper = None


def transcribe(url, d):
    global _whisper
    url = validate_public_url(url)
    run(["yt-dlp", "--no-playlist", "-f", "ba/b", "-x", "--audio-format", "mp3",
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
    run(["yt-dlp", "--no-playlist", "-f", "wv*[height>=360]/wv*/w", "-o", f"{d}/video.%(ext)s", url], 900)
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
def run_task(rid, preset, note, urls, files, email):
    def prog(t):
        update_run(rid, status="running", detail=t)

    try:
        with pc_job(prog):
            prog("Collecting sources")
            all_urls = list(dict.fromkeys([u.strip() for u in urls if u.strip()] + URL_RE.findall(note)))[:5]
            sources = []
            for u in all_urls:
                prog(f"Reading {u[:70]}")
                sources.append(source_from_url(u, prog))
            for name, data in files:
                sources.append(source_from_file(name, data))
            images = [im for s in sources for im in s["images"]][:12]
            prompt = build_prompt(preset, note, sources)
            model = VISION_MODEL if images or preset.get("vision") else TEXT_MODEL
            out = chat(prompt, model, images or None, num_ctx=16384)
        update_run(rid, status="done", detail="", output=out)
        if email:
            try:
                r = get_run(rid)
                send_email(r["title"], out, text_as_html(out), account_id=r.get("account_id"))
                update_run(rid, emailed=1, detail="Emailed")
            except Exception as e:
                update_run(rid, detail=f"Email failed: {e}")
    except Exception as e:
        log("task failed:", repr(e))
        update_run(rid, status="error", detail=str(e)[:500])


def run_chat(rid, messages):
    def prog(t):
        update_run(rid, status="running", detail=t)
    try:
        prog("Waiting for the PC")
        with pc_job(prog):
            out = chat("", TEXT_MODEL, num_ctx=16384, messages=messages)
        update_run(rid, status="done", detail="", output=out)
    except Exception as e:
        log("chat failed:", repr(e))
        update_run(rid, status="error", detail=str(e)[:500])


def enqueue_task(preset_id, note, urls, files, email, title=None, account_id=None):
    preset = next((p for p in get_presets(account_id) if p["id"] == preset_id), None)
    if not preset:
        raise ValueError("Unknown preset")
    first_line = note.strip().split("\n")[0][:50] if note.strip() else ""
    rid = new_run("task", title or (preset["name"] + (": " + first_line if first_line else "")), account_id=account_id)
    put_job(("task", rid, preset, note, urls, files, email))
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
        for sc in get_schedules(aid):
            if not sc.get("enabled", True):
                continue
            hh, mm = map(int, sc["time"].split(":"))
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if now.weekday() in sc["days"] and due <= now <= due + grace and sc.get("last_run") != today:
                try:
                    enqueue_task(sc["preset_id"], sc.get("note", ""), sc.get("urls", []), [], True,
                                 title=sc["name"], account_id=aid)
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
