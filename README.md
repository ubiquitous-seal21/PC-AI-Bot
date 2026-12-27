# PC-AI-Bot
Turns a gaming PC into a functional AI rig that only turns on when necessary.
# First-time setup: from two unused computers to a working PC-AI-Bot

Use this guide if neither computer has Docker, Ollama, SSH automation, Wake-on-LAN, or this hub installed. Run the sections in order. Do not skip a verification step. Stop if the expected result does not appear.

## You need

**Server computer**

- Ubuntu 22.04 or newer
- Ethernet or Wi-Fi
- A regular user account with sudo access
- A fixed IP address on the home router
- Docker access
- A phone or second computer for browser testing

**Gaming PC**

- Arch Linux
- An AMD GPU that Ollama/ROCm can use
- Ethernet connected to the motherboard (not Wi-Fi for Wake-on-LAN)
- About 15 GB of free disk space
- Keyboard/monitor access for BIOS, login, and testing

**Accounts and services**

- Router administrator access
- An email account that supports SMTP and app passwords
- FreshRSS running locally or reachable on the LAN
- A public GitHub repository or Git client access

Keep the hub off the public internet. During setup, use a VPN such as Tailscale or WireGuard if you need to reach it outside the home network.

---

## Phase 1: Record the network values

Perform these steps on both computers.

### 1.1 Find the server IP

On the Ubuntu server:

```bash
hostnamectl
ip -br link
ip -br addr
ip route
```

Record:

- `SERVER_IP`: the server's LAN IPv4 address
- `SERVER_INTERFACE`: the interface named in `ip route`, often `eth0` or `enp...`

Reserve this address in the router before continuing.

### 1.2 Find the PC IP and MAC address

On the Arch PC:

```bash
ip -br link
ip -br addr
```

Record:

- `PC_MAC`: the `ether` address next to your wired interface
- `PC_IP`: the wired IPv4 address
- `PC_INTERFACE`: the wired interface name
- `PC_USER`: the Linux account name used for SSH

Reserve `PC_IP` in the router using `PC_MAC`.

**Expected result:** both addresses remain unchanged after the PC and server are rebooted.

**Stop if:** the PC only has Wi-Fi, the addresses change after reboot, or the two computers are on different networks.

### 1.3 Reserve both addresses in the router

Open the router's address reservation/DHCP section and reserve:

- `SERVER_IP` for the server MAC
- `PC_IP` for `PC_MAC`

The exact router setting names vary. Do not add a router port-forward rule for port 8088.

**Verification:** reboot the router or renew the leases, then confirm both values with `ip -br addr`.

---

## Phase 2: Configure Wake-on-LAN and power control on the Arch PC

All commands in this phase run on the Arch PC.

### 2.1 Configure the BIOS

Enter BIOS/UEFI and set:

- Wake on LAN / PCIe wake: **Enabled**
- ErP / Deep Sleep / EuP: **Disabled**
- Boot device: **Arch Linux first**

Save and reboot.

### 2.2 Enable Wake-on-LAN on the network interface

```bash
sudo pacman -S --needed ethtool
sudo ethtool "$PC_INTERFACE"
```

The output must contain `Supports Wake-on: g` or a similar `g` capability.

Enable it persistently with NetworkManager:

```bash
nmcli -t -f NAME,DEVICE connection show --active
sudo nmcli connection modify "CONNECTION_NAME" 802-3-ethernet.wake-on-lan magic
sudo nmcli connection up "CONNECTION_NAME"
sudo ethtool "$PC_INTERFACE" | grep Wake-on
```

Replace `CONNECTION_NAME` with the connection name from the previous command.

**Go/no-go:** the final line must show `Wake-on: g`.

**Stop if:** it shows `d`, `Wake-on: d`, or the interface is missing.

### 2.3 Install Ollama

```bash
sudo pacman -S --needed ollama-rocm
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/override.conf >/dev/null <<'EOF'
[Service]
Environment="OLLAMA_HOST=0.0.0.0"
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now ollama
systemctl status --no-pager ollama
```

The status must be `active (running)`.

Test it locally:

```bash
curl http://127.0.0.1:11434
ollama list
```

You should see `Ollama is running` and an empty or populated model list.

### 2.4 Download the models

```bash
ollama pull qwen3:8b
ollama pull qwen2.5vl:7b
ollama run qwen3:8b "Reply with exactly five words"
ollama ps
```

`ollama ps` should show the model and a GPU percentage. If it shows CPU, stop and resolve GPU support before continuing.

Record the exact model names with:

```bash
ollama list
```

### 2.5 Enable SSH

```bash
sudo pacman -S --needed openssh
sudo systemctl enable --now sshd
sudo systemctl status --no-pager sshd
```

**Expected result:** `active (running)`.

Allow ports 22 and 11434 through a PC firewall if that firewall is enabled.

### 2.6 Allow controlled poweroff

```bash
echo "$USER ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff" | sudo tee /etc/sudoers.d/ai-poweroff
sudo chmod 440 /etc/sudoers.d/ai-poweroff
sudo visudo -cf /etc/sudoers.d/ai-poweroff
```

The final command must end with `parsed OK`.

**Safety gate:** do not enable automatic shutdown until the server has tested session detection and you have `IDLE_OFF_MIN=30` or higher.

---

## Phase 3: Configure FreshRSS

Perform these steps on the server or your normal PC using a browser.

### 3.1 Start or install FreshRSS

Record the URL you use to open FreshRSS, for example:

```text
FRESHRSS_URL=http://192.168.1.10:8080
```

Do not include `/api/` or `/api/greader.php`.

### 3.2 Enable API access

In FreshRSS:

1. Open **Settings**.
2. Open **Authentication**.
3. Enable **Allow API access**.
4. Open **Profile**.
5. Set a separate API password.

Record:

- `FRESHRSS_USER`
- `FRESHRSS_API_PASSWORD`

Open `<FRESHRSS_URL>/api/`. The Google Reader API result must say PASS.

**Stop if:** login fails or the API page is unavailable.

---

## Phase 4: Configure SMTP email

Use a dedicated mailbox when possible.

For Gmail:

1. Enable 2-Step Verification.
2. Open Google App Passwords.
3. Create an app password named `home-ai-hub`.
4. Copy the 16-character value once.

Record:

- `SMTP_USER`: full email address
- `SMTP_PASSWORD`: app password
- `MAIL_TO`: recipient email address

For Gmail:

```text
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURITY=starttls
```

For port 465 providers:

```text
SMTP_PORT=465
SMTP_SECURITY=ssl
```

Do not use your normal Gmail password.

---

## Phase 5: Install Docker on the Ubuntu server

Run these commands on the server.

### 5.1 Install Docker

```bash
sudo apt update
sudo apt install -y ca-certificates curl git
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
```

Log out and back in to the server. Reconnect over SSH, then verify:

```bash
docker version
docker compose version
```

**Stop if:** `docker compose version` is unavailable.

### 5.2 Clone this repository

```bash
cd ~
git clone https://github.com/ubiquitous-seal21/PC-AI-Bot.git ai
cd ~/ai
mkdir -p data ssh
ls -la
ls -la ai/hub
```

**Expected result:** `docker-compose.yml`, `.env.example`, `ai/hub/app.py`, `ai/hub/engine.py`, and `ai/hub/index.html` exist.

**Do not use an old archive or copy.** The Docker Compose file now builds `./ai/hub`.

---

## Phase 6: Create the SSH key

Run this on the Ubuntu server. The server will use this key only for the PC account and controlled commands.

```bash
cd ~/ai
mkdir -p ssh
chmod 700 ssh
ssh-keygen -t ed25519 -a 64 -N "" -f ssh/id_ed25519
chmod 600 ssh/id_ed25519
chmod 644 ssh/id_ed25519.pub
ssh-copy-id -i ssh/id_ed25519.pub "$PC_USER@$PC_IP"
ssh -i ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" hostname
```

Replace `PC_USER` and `PC_IP` before running the last two commands.

**Expected result:** the hostname prints without a password prompt.

Test the limited sudo command:

```bash
ssh -i ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" "sudo -n systemctl suspend --no-block"
```

Do not run this power test with work open. It is included to verify sudo access, but for a safer test use `sudo -n true` instead:

```bash
ssh -i ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" "sudo -n true"
```

**Expected result:** no output and exit code 0.

Protect the key:

```bash
chmod 700 ~/ai/ssh
chmod 600 ~/ai/ssh/id_ed25519
```

Never commit `ssh/` or `id_ed25519`.

---

## Phase 7: Create `.env`

Run:

```bash
cd ~/ai
cp .env.example .env
chmod 600 .env
nano .env
```

Enter real values. Example:

```dotenv
TZ=America/New_York
HUB_PASSWORD=use-a-long-random-password
HUB_ACCOUNT_NAME=admin
HUB_COOKIE_SECURE=true
HUB_BIND_ADDRESS=127.0.0.1
HUB_WAKE_HELPER_TOKEN=replace-with-openssl-rand-hex-32
WOL_HELPER_BIND_ADDRESS=172.17.0.1
WOL_HELPER_PORT=19877
PORT=8088
MAX_UPLOAD_MB=40

PC_MAC=AA:BB:CC:DD:EE:FF
PC_IP=192.168.1.100
PC_SSH_USER=your-arch-user
LAN_BROADCAST=255.255.255.255
IDLE_OFF_MIN=30

FRESHRSS_URL=http://192.168.1.10:8080
FRESHRSS_USER=your-freshrss-user
FRESHRSS_API_PASSWORD=your-freshrss-api-password

SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USER=you@example.com
SMTP_PASSWORD=your-app-password
MAIL_FROM=you@example.com
MAIL_TO=you@example.com

TEXT_MODEL=qwen3:8b
VISION_MODEL=qwen2.5vl:7b
OLLAMA_URL=http://192.168.1.100:11434
```

`HUB_ACCOUNT_NAME` and `HUB_PASSWORD` create and bootstrap the initial account
when upgrading an existing installation. The first upgrade stores this
credential in the account database. Later logins use the account's stored
password hash; the environment password is not used as a login fallback.
Account passwords and account-scoped settings remain in `data/hub.db`.

Rules:

- Use no quotes around values.
- Use a password of at least 8 characters.
- Set `IDLE_OFF_MIN=0` while testing to disable automatic shutdown.
- Keep `HUB_COOKIE_SECURE=true` when using HTTPS. Set it to `false` only when
  accessing the hub through a trusted encrypted VPN or an isolated trusted LAN.
- Keep `HUB_BIND_ADDRESS=127.0.0.1` unless a VPN or reverse proxy requires a
  different interface address. Do not bind the hub to a public interface.
- Replace `HUB_WAKE_HELPER_TOKEN` with the output of `openssl rand -hex 32`.
  Keep `WOL_HELPER_BIND_ADDRESS` set to the Docker bridge gateway shown by
  `ip -4 addr show docker0` (usually `172.17.0.1`).
- Set `OLLAMA_URL` explicitly if Ollama is not at `http://PC_IP:11434`.
- Set `LAN_BROADCAST` to your subnet broadcast, such as `192.168.1.255`, if 255.255.255.255 does not work.
- `PC_OFF_CMD` defaults to `sudo systemctl poweroff`; leave it at that value for poweroff.

Verify the file:

```bash
sed -E 's/(PASSWORD|PASSWD)=.*/\\1=<hidden>/' .env
ls -l .env
```

The permission line must show `600`.

---

## Phase 8: Start the hub

```bash
cd ~/ai
docker compose config
docker compose build
docker compose up -d
docker compose ps
docker compose logs --tail=100 ai-hub
```

**Expected result:** `ai-hub` and `ai-hub-wol-helper` are running, and the hub log contains `hub started on port 8088`.

The Wake-on-LAN helper runs as an unprivileged host-network container, listens
only on the configured Docker bridge address, and accepts only authenticated
requests to wake the configured PC. The main hub does not receive the Docker
socket.

Check a direct HTTP response:

```bash
curl -I http://127.0.0.1:8088/
```

**Expected result:** `HTTP/1.1 200 OK`.

**Stop if:** the container restarts, Docker reports a missing `.env`, or the build cannot find `ai/hub/Dockerfile`.

---

## Phase 9: Test Wake-on-LAN

Keep `IDLE_OFF_MIN=0` for this test.

On the server:

```bash
sudo apt install -y wakeonlan
wakeonlan "$(grep '^PC_MAC=' ~/ai/.env | cut -d= -f2)"
```

Or send through Docker:

```bash
cd ~/ai
docker compose exec ai-hub python -c "import engine; engine.send_magic(); print('magic packet sent')"
```

The PC should boot within two minutes.

From the server:

```bash
curl --max-time 10 http://PC_IP:11434
ssh -i ~/ai/ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" hostname
```

Replace `PC_IP` and `PC_USER`.

**Go/no-go:** Ollama answers and SSH prints the hostname.

**Stop if:** Ollama answers but SSH fails, or SSH works but Wake-on-LAN fails.

Power the PC back down only after this test:

```bash
ssh -i ~/ai/ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" "sudo -n systemctl poweroff"
```

This is a deliberate manual power-off command. Confirm no unsaved work is open first.

---

## Phase 10: Open and authenticate the hub

From the client computer, open an SSH tunnel to the server:

```bash
ssh -L 8088:127.0.0.1:8088 SERVER_USER@SERVER_IP
```

Then browse to `http://127.0.0.1:8088`. Keep the tunnel open while using the hub.

Log in with `HUB_PASSWORD`.

Verify:

- The **Ask** tab opens by default and the header shows the PC state.
- **Settings** lists email, recipients, FreshRSS, Ollama readiness, and worker status.

### Connect apps and schedule AI work

The hub currently has first-party connections for **Home Assistant, Nextcloud,
Immich, and Trilium Notes**. There is no generic local-service discovery or
Jellyfin integration. Each connection can provide data to the hub's local model,
dispatch a supported task to the app's own capability, or receive results;
these are distinct options rather than an automatic app-wide AI agent.

#### Add a service connection

1. Sign in to the hub and open **Settings → Connect AI data sources and
   destinations**.
2. Enter each app's base URL as reachable **from the hub container** (for
   example, a Docker service name and port), plus the app-specific credential
   and optional settings below. Do not put credentials in the URL.
3. Click **Save local services**. The app becomes selectable in **Ask** and
   scheduled tasks when its connection is configured. Secrets are stored per hub
   account in the local SQLite database and never returned to the browser;
   protect `data/` and its backups. Leave a secret blank to retain it, or use
   **Disconnect** to remove the connection.

Connection settings and capabilities:

- **Home Assistant** — Base URL, long-lived access token, and optional
  conversation agent ID. As a **source**, the hub reads up to 100 current entity
  states and selected attributes. As a **native scheduled task**, it sends the
  request to the configured Conversation agent (or Home Assistant's default
  agent). That agent can control devices or take other actions allowed by its
  configuration and permissions; review its access before enabling this.
  Results can also be delivered as persistent notifications.
- **Nextcloud** — Base URL, username, app password, source folder, result
  folder, and Assistant task type (default `core:text2text`). As a **source**,
  the hub reads supported text, Markdown, CSV, JSON, log, or PDF files directly
  inside the selected folder (up to six files, subject to size limits). As a
  **native scheduled task**, it submits the request through Nextcloud's OCS
  TextProcessing API and waits for the configured Assistant provider to finish.
  Choose an available task type if the default is not installed. Results can
  also be saved as Markdown in the configured result folder; create that folder
  in Nextcloud first.
- **Immich** — Base URL and API key. As a **source**, smart search finds up to
  six matching assets and provides metadata plus up to four image previews to
  the hub's local vision model. The hub can also write factual descriptions to
  matching photos that currently have no description. As a **native scheduled
  task**, it smart-searches up to 100 matching assets and queues selected
  built-in jobs: face refresh, metadata refresh, thumbnail regeneration, and
  video transcoding. These are fixed Immich jobs, not arbitrary prompt-driven
  assistant tasks; queued jobs continue asynchronously in Immich. The API key
  needs permission to create jobs (and `asset.update` for photo descriptions).
- **Trilium Notes** — Base URL and ETAPI token; set the parent note ID if you
  want to save results there. As a **source**, the hub searches notes and reads
  up to six matches. For **native scheduled work**, enable Trilium's HTTP MCP
  server in **Options → AI/LLM**, then enter its MCP endpoint URL. The hub's
  local model discovers and calls the available read/create/append-style tools;
  the filter is based on tool names/annotations, so keep the ETAPI token scoped
  appropriately. This uses the hub's local model with Trilium tools—it does not
  trigger Trilium's own chat UI. Results can also be created beneath the
  configured parent note.

#### Paperless-ngx AI

Paperless-ngx 3.0 or newer has its own AI features (suggestions, similar
documents and document chat). This runs them on the gaming PC's Ollama.

1. In **Settings → Connect AI data sources and destinations → Paperless-ngx**, enter the address (as reachable from
   the hub), an administrator username and password, and a two-factor code if
   you use one. Only the returned API token is stored, in `data/hub.db`.
2. Click **Use this PC's AI in Paperless**. This changes Paperless's application
   configuration: AI on, Ollama backend, `TEXT_MODEL`, and `OLLAMA_URL`. The
   Paperless server must be able to reach that address. If no embedding backend
   is set, it selects `huggingface`, which runs on the Paperless server.
3. Under **Automations → PC worker → Nightly maintenance**, turn on
   **Paperless-ngx AI tagging**.

The nightly run wakes the PC only if there are new documents. It adds tags and
fills a blank correspondent or document type. Replacing titles and creating new
tags, correspondents and types are off by default. Dates and storage paths are
never changed. It does not need the PC worker or `QUEUE_TOKEN`.

**Suggest** and chat inside Paperless do not wake the PC. Wake it from the hub
first, and note that automatic shutdown does not see that use.

#### Create a scheduled task

1. In **Ask**, choose **Schedule**, enter a name and preset, then set the time
   and days.
2. Enter a concrete request (for example, “Ask Home Assistant whether any
   windows are open and summarize the result”). Add links if needed.
3. Choose any **Service data to process** sources to give the hub's local model
   context. Separately choose **Run an app's own AI task** to dispatch work to
   the service's native capability. Immich requires selecting at least one of
   its listed jobs.
4. Leave **Also run the hub's local AI model** checked to have the local model
   process the request and native-task results. Uncheck it for native-only
   Home Assistant, Nextcloud, or Immich work. Trilium MCP requires the local
   model; reading connected sources, links, files, or writing Immich
   descriptions also requires it.
5. Optionally select result destinations and email, then click **Schedule**.

Recurring tasks scheduled within the **Nightly maintenance** window are listed in
that section automatically. The default window is 00:00–06:00 local time; change
the start or end time there to regroup existing and future schedules. This only
changes where schedules are listed, not when or how they run.

At the scheduled time, the hub wakes the PC, runs the selected work, and lets
the idle manager power it off afterwards when safe. Native app tasks run only
when explicitly selected; the hub does not scan connected apps for arbitrary
pending AI jobs or infer tasks on their behalf. The same source and result
connections can be used for immediate local-model runs from **Ask**.

The Settings status view distinguishes the PC being reachable from Ollama being ready. If
the PC is on but Ollama is unavailable, check the `ollama` service on the PC
instead of repeatedly sending Wake-on-LAN packets.
Health and desktop-session checks refresh in the background so a slow or
unreachable PC does not block hub requests. Chat retains recent messages
as context in the open page; reloading, logging out, or switching
accounts clears that context.

Keep automatic shutdown disabled:

```dotenv
IDLE_OFF_MIN=0
```

Recreate the container after changing `.env`:

```bash
cd ~/ai
docker compose up -d
```

---

## Phase 11: Test email

1. Open **Customize**.
2. Enter `MAIL_TO` or another test recipient.
3. Save.
4. Click **Send test email**.

Check the inbox and spam folder.

**Stop if:** SMTP reports an authentication or TLS error. Fix `.env`, then restart the container.

Do not test AI work yet.

---

## Phase 12: Test the PC wake and source work

With the PC off:

1. Open **Ask**.
2. Select **Ask anything**.
3. Enter `Reply with the number 1`.
4. Click **Run**.

Expected flow:

1. The run becomes queued.
2. The PC wake sequence starts.
3. Ollama receives the request.
4. The run displays `Done`.
5. The result is `1` or a short equivalent.

**Stop if:** Wake-on-LAN fails, Ollama is unreachable, or GPU memory is exhausted.

---

## Phase 13: Test briefing and scheduler work

1. Open **Briefing**.
2. Click **Build a briefing now**.
3. Wait for a `ready` run.
4. Review the rendered result.
5. Click **Email this briefing**.
6. Confirm the HTML/text email arrives.

Queued or running briefings can be stopped with **Cancel briefing**. A request
already in progress may finish its current model call, but its result will not
be saved or emailed after cancellation.

Then open **Customize** and set:

- A small `lookback_hours`, such as 24
- `top_n`, such as 5
- `min_importance`, such as 5
- A delivery time several minutes in the future

Save and observe the next 30-second scheduler tick.
If an automatic build fails, the scheduler retries it once while the delivery
window is open.

**Stop if:** FreshRSS authentication fails or no article API is configured.

---

## Phase 14: Enable desktop safety

This phase requires the PC to be on.

On the server:

```bash
ssh -i ~/ai/ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" \
  "loginctl list-sessions --no-legend"
```

The server must print active sessions or fail clearly.

Open **System** and verify the displayed desktop-safety status.

Test with no unsaved work:

1. Set `IDLE_OFF_MIN=30`.
2. Restart the hub.
3. Remain logged into the Arch desktop.
4. Wait at least 31 minutes.
5. Confirm the PC **does not power off**.

Then log out of the desktop:

1. Remain with no active user session.
2. Confirm the hub-woken PC does power off after the configured idle period.

**Do not enable automatic shutdown** until both checks pass.

Manual **Power off the PC** remains an override and is always deliberate.

---

## Phase 15: Enable scheduled use

Only after email, wake, SSH, Ollama, briefing, and desktop-safety tests pass:

1. Set `IDLE_OFF_MIN=30` or longer.
2. In **Ask**, choose **Schedule**, select today's day, and set a time a few
   minutes ahead.
3. Confirm the run executes at that time.
4. Confirm it appears under **Nightly maintenance** if that time is in the
   configured window; otherwise it remains under **Tasks and runs**.
5. Confirm it emails once, then remove the test schedule.
6. Restart the container.
7. Confirm interrupted runs are visible in History.
8. Resume manually if the hub remains paused.

Test direct **Chatbot** only with no queued, running, or scheduled work.

---

## Phase 16: HTTPS/LAN-only decision

Choose one:

### Option A: Trusted LAN only

- Keep the port bound to loopback and access it through an SSH tunnel, or bind
  `HUB_BIND_ADDRESS` to a VPN interface address.
- Set `HUB_COOKIE_SECURE=false` only for access over an encrypted VPN or an
  isolated trusted LAN; HTTP does not protect credentials on an untrusted LAN.
- Do not forward port 8088.
- Use Tailscale or WireGuard for remote access.
- Use a strong `HUB_PASSWORD`.

### Option B: HTTPS reverse proxy

Before exposing HTTPS:

1. Install a reverse proxy on the server.
   If the proxy runs in Docker, connect it and `ai-hub` to the same external
   Docker network (`caddy_net` in `docker-compose.yml`).
2. Obtain a trusted local or public certificate.
3. Restrict the proxy to your LAN or VPN.
4. Set:

```dotenv
HUB_COOKIE_SECURE=true
```

5. Restart the container.
6. Test login over HTTPS.
7. Confirm an HTTP cookie is not accepted.

The Docker port is bound to loopback by default, so a reverse proxy on the
same Docker network can reach the service without exposing port 8088 on the
host's network interfaces. Do not expose this application without TLS and
network restrictions.

---

## Update an existing installation

On the always-on server:

```bash
cd ~/ai
git pull --ff-only
docker compose up -d --build --force-recreate
docker compose ps
docker compose logs --tail=100 ai-hub
```

Keep `IDLE_OFF_MIN=30` or higher until the rebuilt hub is running. Verify
automatic shutdown behavior on the Arch PC with the greeter or KDE lockscreen
active: it should power off after the configured idle period. If a real desktop
user session is unlocked and logind reports it as not idle, the PC should
remain on.

The update uses systemd-logind session class, SDDM's `sddm` account, and lock
and idle hints for greeter and desktop-session detection. A desktop session
blocks automatic shutdown only while it is unlocked and logind reports it as
not idle. An idle or locked session and the SDDM greeter do not block shutdown.
This also permits shutdown at the Gnomish SDDM greeter or while its Plasma
lockscreen is idle/locked. The System page distinguishes active, idle, locked,
greeter, and unavailable session checks. If logind cannot report sessions, the
hub assumes the PC is unused and allows automatic shutdown; use
`IDLE_OFF_MIN=0` if that assumption is unsafe for your setup. SSH must still
work to send the power-off command. Detection does not infer lock state from a
screen-locker process, which can remain running after the desktop is unlocked.
If the desktop is in use but detection fails, disable automatic power-off on
the System page. This switch applies to the current PC session and resets on
hub restart or the next time the hub wakes the PC; it does not change manual
power-off controls or the `IDLE_OFF_MIN` setting.
Rerun the setup verifier if SSH stops working:

```bash
./scripts/verify_setup.sh
```

## Updating Python dependencies

The Docker image installs only the exact, hash-verified packages in
`ai/hub/requirements.txt`. To intentionally update them, use Python 3.12 with
pip-tools and run:

```bash
pip-compile --generate-hashes --output-file=ai/hub/requirements.txt ai/hub/requirements.in
pip-audit -r ai/hub/requirements.txt
```

Review any package changes before rebuilding the image.

---

## Daily operations

Run the setup verifier after Docker and SSH are configured:

```bash
cd ~/ai
chmod 700 scripts/verify_setup.sh
./scripts/verify_setup.sh
```

The verifier prints `PASS` and `FAIL` lines. Do not enable automatic shutdown until every PC, Ollama, and SSH safety check is `PASS`.

```bash
# View status
cd ~/ai
docker compose ps
docker compose logs --tail=200 ai-hub

# Restart after .env changes
docker compose up -d --force-recreate

# Rebuild after code changes
docker compose up -d --build --force-recreate

# Stop the hub
docker compose down

# Start the hub again
docker compose up -d
```

PC and Ollama diagnostics:

```bash
ssh "$PC_USER@$PC_IP" "systemctl status --no-pager ollama"
ssh "$PC_USER@$PC_IP" "ollama ps"
ssh "$PC_USER@$PC_IP" "loginctl list-sessions"
```

---

## Backup

Back up:

```bash
cd ~
tar czf ai-backup.tgz ai/.env ai/data ai/ssh
chmod 600 ai-backup.tgz
```

Store the backup outside the server. Never upload `.env`, `ai/ssh`, or `ai-backup.tgz` to GitHub or chat.

---

## Rollback

To disable all AI and automatic shutdown immediately:

```dotenv
IDLE_OFF_MIN=0
```

Then open **Pause AI** in **Settings**.

To stop the server completely:

```bash
cd ~/ai
docker compose down
```

To stop the PC:

```bash
ssh -i ~/ai/ssh/id_ed25519 -o BatchMode=yes "$PC_USER@$PC_IP" "sudo -n systemctl poweroff"
```
