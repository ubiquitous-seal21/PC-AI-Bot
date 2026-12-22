#!/usr/bin/env python3
"""PC-side worker: asks the hub for a job, runs it, returns the result.

Outbound connections only. Standard library only.
"""
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

HUB_URL = os.environ.get("HUB_URL", "").rstrip("/")
TOKEN = os.environ.get("QUEUE_TOKEN", "")
POLL = float(os.environ.get("POLL_SECONDS", "5"))
HEARTBEAT = float(os.environ.get("HEARTBEAT_SECONDS", "10"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")

stop = threading.Event()


def log(*a):
    print(*a, flush=True)


def post(path, body=None, timeout=30):
    """Return (status, parsed JSON or None). Status 0 means the hub was unreachable."""
    req = urllib.request.Request(
        HUB_URL + "/api/queue/" + path, data=json.dumps(body or {}).encode(), method="POST",
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            return r.status, json.loads(data) if data else None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, ValueError) as e:
        log("hub unreachable:", e)
        return 0, None


def run_dummy(payload, cancel):
    seconds = float(payload.get("seconds", 5))
    if cancel.wait(seconds):
        return None
    if payload.get("fail"):
        raise RuntimeError("dummy job asked to fail")
    return {"slept": seconds}


def ollama(path, body):
    req = urllib.request.Request(OLLAMA_URL + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with local.open(req, timeout=1800) as r:
        return json.loads(r.read())


def run_ollama(payload, cancel):
    model, images = payload["model"], payload.get("images") or []
    if images:
        # A text-only model ignores pictures and makes something up, so refuse.
        can = ollama("/api/show", {"model": model}).get("capabilities")
        if can is not None and "vision" not in can:
            raise RuntimeError(f"{model} cannot see images. Set VISION_MODEL to a vision model.")
    message = {"role": "user", "content": payload["prompt"]}
    if images:
        message["images"] = images
    reply = ollama("/api/chat", {"model": model, "messages": [message], "stream": False,
                                 "options": {"num_ctx": payload.get("num_ctx", 8192), "temperature": 0.3}})
    return re.sub(r"(?s)<think>.*?</think>", "", reply["message"]["content"]).strip()


HANDLERS = {"dummy": run_dummy, "ollama": run_ollama}


def work(job):
    cancel, outcome = threading.Event(), {}

    def target():
        try:
            outcome["result"] = HANDLERS[job["type"]](job["payload"], cancel)
        except Exception as e:
            outcome["error"] = repr(e)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    base, lease = f"jobs/{job['id']}/", {"lease": job["lease"]}
    next_beat = time.monotonic() + HEARTBEAT
    while thread.is_alive():
        thread.join(0.2)
        if stop.is_set():
            cancel.set()
            post(base + "release", lease)
            log("released job", job["id"])
            return
        if time.monotonic() >= next_beat:
            next_beat += HEARTBEAT
            if post(base + "heartbeat", lease)[0] == 409:
                cancel.set()
                log("lost the lease on job", job["id"])
                return
    if "error" in outcome:
        path, body = base + "fail", {**lease, "error": outcome["error"]}
    else:
        path, body = base + "complete", {**lease, "result": outcome["result"]}
    # Keep trying: the hub may be restarting. 409 means it gave the job to someone else.
    while not stop.is_set():
        status = post(path, body)[0]
        if status in (200, 409):
            log("job", job["id"], "reported, HTTP", status)
            return
        post(base + "heartbeat", lease)
        stop.wait(POLL)


def main():
    if not HUB_URL or not TOKEN:
        sys.exit("Set HUB_URL and QUEUE_TOKEN.")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log("worker polling", HUB_URL)
    while not stop.is_set():
        status, job = post("claim", timeout=300)  # the hub may be collecting files
        if status == 200 and job:
            log("claimed job", job["id"], job["type"])
            if job["type"] in HANDLERS:
                work(job)
            else:
                post(f"jobs/{job['id']}/fail", {"lease": job["lease"], "error": "Worker has no handler."})
                stop.wait(POLL)
        else:
            if status not in (0, 204):
                log("claim failed, HTTP", status)
            stop.wait(POLL)


if __name__ == "__main__":
    main()
