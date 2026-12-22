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


def visible_stream_text(text):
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


def ollama_stream(path, body, cancel, progress):
    req = urllib.request.Request(OLLAMA_URL + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    raw = ""
    with local.open(req, timeout=1800) as response:
        for line in response:
            if cancel.is_set():
                break
            if not line.strip():
                continue
            item = json.loads(line)
            raw += str((item.get("message") or {}).get("content", ""))
            progress(visible_stream_text(raw))
    return visible_stream_text(raw)


def run_ollama(payload, cancel, progress=None):
    model, images = payload["model"], payload.get("images") or []
    if images:
        # A text-only model ignores pictures and makes something up, so refuse.
        can = ollama("/api/show", {"model": model}).get("capabilities")
        if can is not None and "vision" not in can:
            raise RuntimeError(f"{model} cannot see images. Set VISION_MODEL to a vision model.")
    message = {"role": "user", "content": payload["prompt"]}
    if images:
        message["images"] = images
    request = {"model": model, "messages": [message], "stream": progress is not None,
               "options": {"num_ctx": payload.get("num_ctx", 8192), "temperature": 0.3}}
    if progress is not None:
        return ollama_stream("/api/chat", request, cancel, progress)
    reply = ollama("/api/chat", request)
    return re.sub(r"(?s)<think>.*?</think>", "", reply["message"]["content"]).strip()


HANDLERS = {"dummy": run_dummy, "ollama": run_ollama}


def work(job):
    cancel, outcome = threading.Event(), {}
    base, lease = f"jobs/{job['id']}/", {"lease": job["lease"]}
    last_progress = {"at": 0.0, "text": ""}

    def report_progress(text):
        now = time.monotonic()
        if not text or text == last_progress["text"] or now - last_progress["at"] < 0.8:
            return
        last_progress.update(at=now, text=text)
        if post(base + "progress", {**lease, "progress": text})[0] == 409:
            cancel.set()

    def target():
        try:
            handler = HANDLERS[job["type"]]
            if job["type"] == "ollama":
                outcome["result"] = handler(job["payload"], cancel, report_progress)
            else:
                outcome["result"] = handler(job["payload"], cancel)
        except Exception as e:
            outcome["error"] = repr(e)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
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
