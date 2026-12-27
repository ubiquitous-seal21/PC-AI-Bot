"""Minimal authenticated Wake-on-LAN service for host-network deployment."""
import hmac
import ipaddress
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("HUB_WAKE_HELPER_TOKEN", "")
MAC = os.environ.get("PC_MAC", "")
BROADCAST = os.environ.get("LAN_BROADCAST", "255.255.255.255")
BIND_ADDRESS = os.environ.get("WOL_HELPER_BIND_ADDRESS", "172.17.0.1")
PORT = int(os.environ.get("WOL_HELPER_PORT", "19877"))

if not re.fullmatch(r"[0-9a-fA-F]{64,}", TOKEN):
    raise SystemExit("HUB_WAKE_HELPER_TOKEN must be a random hex secret of at least 32 bytes.")
if not re.fullmatch(r"(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}", MAC):
    raise SystemExit("PC_MAC must be a six-byte hardware address.")
try:
    broadcast_ip = ipaddress.ip_address(BROADCAST)
    bind_ip = ipaddress.ip_address(BIND_ADDRESS)
    if broadcast_ip.version != 4 or bind_ip.version != 4 or not 1 <= PORT <= 65535:
        raise ValueError
except ValueError as error:
    raise SystemExit("Wake helper requires valid IPv4 broadcast/bind addresses and a valid port.") from error

_last_wake = 0.0
_wake_lock = threading.Lock()
PACKET = b"\xff" * 6 + bytes.fromhex(re.sub(r"[:-]", "", MAC)) * 16
DESTINATIONS = list(dict.fromkeys((str(broadcast_ip), "255.255.255.255")))


def send_packet():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for destination in DESTINATIONS:
            sock.sendto(PACKET, (destination, 9))


class WakeHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/wake":
            self.send_error(404)
            return
        provided = self.headers.get("Authorization", "").encode("utf-8", errors="replace")
        expected = f"Bearer {TOKEN}".encode("ascii")
        if not hmac.compare_digest(provided, expected):
            self.send_error(401)
            return
        global _last_wake
        with _wake_lock:
            now = time.monotonic()
            if _last_wake and now - _last_wake < 3:
                self.send_error(429, "Wake-on-LAN requests are rate limited.")
                return
            _last_wake = now
        try:
            send_packet()
        except OSError:
            self.send_error(502, "Could not send the Wake-on-LAN packet.")
            return
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    ThreadingHTTPServer((BIND_ADDRESS, PORT), WakeHandler).serve_forever()
