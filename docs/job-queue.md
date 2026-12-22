# Job queue and PC worker

The hub stores jobs in `data/jobs.db` and sends Wake-on-LAN. A worker on the PC
asks for work, so the PC needs no inbound port for the queue.

Use **Ask** to chat, run work immediately, queue it for the PC, or create a
recurring task. The **Automations** page brings schedules and queued work
together; use **Open** on a running job to follow its response in Ask. Queued
requests can include links, connected services, and files up to 15 MB total.
The worker calls Ollama on its own PC. Scheduled work can use connected sources
and links; app-native actions and Immich caption delivery must run on the hub.
Nightly Immich photo descriptions and Linkding bookmark tagging are configured
under PC worker maintenance. The Immich API key needs `asset.read`, `asset.view`
and `asset.update`.

## 1. Test power control (Phase 1)

On the PC, allow suspend without a password:

    echo "$USER ALL=(root) NOPASSWD: /usr/bin/systemctl suspend" | sudo tee /etc/sudoers.d/ai-suspend
    sudo chmod 440 /etc/sudoers.d/ai-suspend
    sudo visudo -cf /etc/sudoers.d/ai-suspend

Save your work, then on the server:

    ./scripts/wake_cycle_test.sh

It needs Wake-on-LAN and SSH set up as in the main README (Phases 2, 6 and 8).

## 2. Enable the queue (server)

Add to `.env` (token from `openssl rand -hex 32`), then
`docker compose up -d --build --force-recreate`:

    QUEUE_TOKEN=...
    NTFY_URL=http://your-ntfy/ai-queue

## 3. Install the worker (PC)

    sudo install -D -m 755 worker/worker.py /opt/ai-worker/worker.py
    sudo install -m 644 worker/ai-worker.service /etc/systemd/system/
    printf 'HUB_URL=http://SERVER_IP:8088\nQUEUE_TOKEN=...\n' | sudo tee /etc/ai-worker.env >/dev/null
    sudo chmod 600 /etc/ai-worker.env
    sudo systemctl daemon-reload && sudo systemctl enable --now ai-worker

## 4. Try it

    export T=your-token
    curl -s -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
      -d '{"type":"dummy","payload":{"seconds":60},"urgent":true}' http://SERVER_IP:8088/api/queue/jobs
    curl -s -H "Authorization: Bearer $T" http://SERVER_IP:8088/api/queue/jobs/1

`sudo systemctl kill -s KILL ai-worker` during the job: after about a minute it
is requeued and picked up again.

## Rules

- Urgent jobs wake the PC at once. Others wait for 02:00 (server `TZ`) or 20 queued jobs.
- An awake PC with a running worker takes any queued job immediately.
- A heartbeat silent for 60 s or a job error counts as a failure. Three mark the job failed and alert ntfy.
- Stopping the worker normally returns its job without counting a failure.
- The hub's **Pause AI** switch also pauses the queue.

Whisper, game detection, automatic suspend and "keep awake" are not built yet.
Until automatic suspend exists, a PC woken by the queue stays on.
