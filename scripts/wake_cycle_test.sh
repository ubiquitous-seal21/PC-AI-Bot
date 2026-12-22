#!/usr/bin/env bash
# Phase 1: suspend the PC and wake it again, N times in a row. Run on the server.
# This really suspends the PC. Save your work first.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

setting() { sed -n "s/^$1=//p" .env 2>/dev/null | head -n1; }
PC_IP="${PC_IP:-$(setting PC_IP)}"
PC_USER="${PC_USER:-$(setting PC_SSH_USER)}"
CYCLES="${CYCLES:-10}"
TIMEOUT="${TIMEOUT:-120}"
SETTLE="${SETTLE:-20}"
POLL="${POLL:-3}"
WAKE_CMD="${WAKE_CMD:-docker compose exec -T ai-hub python -c 'import engine; engine.send_magic()'}"
[ -n "$PC_IP" ] && [ -n "$PC_USER" ] || { echo "Set PC_IP and PC_SSH_USER in .env"; exit 2; }

remote() { ssh -i ssh/id_ed25519 -o BatchMode=yes -o ConnectTimeout=3 "$PC_USER@$PC_IP" "$@" </dev/null; }

wait_for() { # up|down
  local end=$((SECONDS + TIMEOUT))
  while [ "$SECONDS" -lt "$end" ]; do
    if remote true >/dev/null 2>&1; then [ "$1" = up ] && return 0; else [ "$1" = down ] && return 0; fi
    sleep "$POLL"
  done
  return 1
}

remote true || { echo "FAIL: cannot SSH to the PC before starting"; exit 1; }
for i in $(seq 1 "$CYCLES"); do
  # The connection often drops as the PC suspends, so judge by reachability instead.
  remote "sudo -n /usr/bin/systemctl suspend" || true
  wait_for down || { echo "FAIL cycle $i: PC never went to sleep"; exit 1; }
  sleep "$SETTLE"
  if remote true >/dev/null 2>&1; then echo "FAIL cycle $i: PC woke by itself"; exit 1; fi
  eval "$WAKE_CMD" || { echo "FAIL cycle $i: could not send the wake packet"; exit 1; }
  started=$SECONDS
  wait_for up || { echo "FAIL cycle $i: no SSH within ${TIMEOUT}s of waking"; exit 1; }
  echo "OK cycle $i/$CYCLES (awake after $((SECONDS - started))s)"
  sleep "$SETTLE"
done
echo "PASS: $CYCLES wake/sleep cycles in a row"
