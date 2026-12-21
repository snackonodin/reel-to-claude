"""Instant delivery from Meta. Reels shared with Instagram's Share button only carry their link this way.

A tiny server on this computer (127.0.0.1 only) is reached through a free Cloudflare quick tunnel. The tunnel's
address changes whenever it restarts, so each new one is registered with Meta automatically.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("reel-to-claude")
MAX_BODY = 1_000_000
TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
GRAPH = "https://graph.facebook.com/v27.0"


def signed(body: bytes, header: str, secret: str) -> bool:
    want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(want.encode(), header.encode("utf-8", "replace"))


def messages_in(event) -> list[dict]:
    """Turn a webhook event into the same shape the API gives for a message."""
    found = []
    entries = event.get("entry") if isinstance(event, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        items = entry.get("messaging") if isinstance(entry, dict) else None
        for item in items if isinstance(items, list) else []:
            m = item.get("message") if isinstance(item, dict) else None
            if not isinstance(m, dict) or not m.get("mid") or m.get("is_echo") or m.get("is_deleted"):
                continue
            try:
                when = datetime.fromtimestamp(int(item["timestamp"]) / 1000, timezone.utc)
                sender = str(item["sender"]["id"])
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
            found.append({"instant": True, "id": str(m["mid"]), "from": {"id": sender}, "message": str(m.get("text") or ""),
                          "created_time": when.strftime("%Y-%m-%dT%H:%M:%S+0000"),
                          "attachments": m.get("attachments") or [], "is_unsupported": bool(m.get("is_unsupported"))})
    return found


class Receiver:
    """Checks every request's signature, then hands messages to the main loop through `inbox`."""

    def __init__(self, app_secret: str):
        self.secret, self.verify = app_secret, secrets.token_urlsafe(24)
        self.inbox: queue.Queue[dict] = queue.Queue(maxsize=500)
        self.wake = threading.Event()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 15

            def log_message(self, *args):
                pass                                  # requests are never logged

            def answer(self, code: int, text: str = ""):
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(text.encode())))
                self.end_headers()
                self.wfile.write(text.encode())

            def do_GET(self):
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                token = q.get("hub.verify_token", [""])[0]
                if hmac.compare_digest(token.encode(), receiver.verify.encode()):
                    self.answer(200, q.get("hub.challenge", ["ok"])[0][:200])
                else:
                    self.answer(404)

            def do_POST(self):
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    size = 0
                if not 0 < size <= MAX_BODY:
                    return self.answer(413)
                body = self.rfile.read(size)
                if not signed(body, self.headers.get("X-Hub-Signature-256") or "", receiver.secret):
                    return self.answer(403)
                try:
                    for m in messages_in(json.loads(body)):
                        receiver.inbox.put_nowait(m)
                except ValueError:
                    return self.answer(400)
                except queue.Full:
                    return self.answer(503)           # Meta tries again later
                receiver.wake.set()
                self.answer(200)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def take(self) -> list[dict]:
        got = []
        while True:
            try:
                got.append(self.inbox.get_nowait())
            except queue.Empty:
                return got


class Tunnel(threading.Thread):
    """Keeps a tunnel open and Meta pointed at it."""

    def __init__(self, receiver: Receiver, app_id: str, app_secret: str):
        super().__init__(daemon=True)
        self.receiver, self.app_id, self.app_secret = receiver, app_id, app_secret
        self.ready = False
        self.proc: subprocess.Popen | None = None

    def run(self) -> None:
        wait = 10
        while True:
            try:
                self.session()
                wait = 10
            except Exception as e:                    # the bot keeps working by polling
                log.warning("tunnel: %s", e)
                wait = min(wait * 2, 900)
            self.ready = False
            self.stop()
            time.sleep(wait)

    def session(self) -> None:
        url = self.open()
        self.register(url)
        self.ready = True
        log.info("instant delivery is on")
        failures = 0
        while self.proc.poll() is None:
            time.sleep(120)
            failures = 0 if self.alive(url) else failures + 1
            if failures >= 3:
                raise RuntimeError("stopped answering, opening a new one")
        raise RuntimeError("closed, opening a new one")

    def open(self) -> str:
        program = shutil.which("cloudflared")
        if not program:
            raise RuntimeError("cloudflared is not installed")
        self.proc = subprocess.Popen([program, "tunnel", "--no-autoupdate", "--config", "/dev/null",
                                      "--url", f"http://127.0.0.1:{self.receiver.port}"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        found: queue.Queue[str] = queue.Queue()

        def read(pipe):                               # keep reading, or the program would block
            for line in pipe:
                m = TUNNEL_URL.search(line)
                if m and "api.trycloudflare" not in m.group():
                    found.put(m.group())
        threading.Thread(target=read, args=(self.proc.stderr,), daemon=True).start()
        try:
            return found.get(timeout=60)
        except queue.Empty:
            raise RuntimeError("no address from Cloudflare") from None

    def alive(self, url: str) -> bool:
        try:
            query = urllib.parse.urlencode({"hub.verify_token": self.receiver.verify, "hub.challenge": "ok"})
            with urllib.request.urlopen(f"{url}/?{query}", timeout=20) as r:
                return r.read() == b"ok"
        except (urllib.error.URLError, OSError):
            return False

    def register(self, url: str) -> None:
        """Meta calls the address back straight away, and a new one needs a few seconds to work."""
        data = urllib.parse.urlencode({"object": "instagram", "callback_url": url + "/", "fields": "messages",
                                       "include_values": "true", "verify_token": self.receiver.verify,
                                       "access_token": f"{self.app_id}|{self.app_secret}"}).encode()
        error = ""
        for _ in range(8):
            time.sleep(8)
            try:
                with urllib.request.urlopen(f"{GRAPH}/{self.app_id}/subscriptions", data=data, timeout=40) as r:
                    if json.loads(r.read()).get("success"):
                        return
            except urllib.error.HTTPError as e:
                try:
                    error = str(json.loads(e.read())["error"]["message"])[:200].replace(self.app_secret, "[secret]")
                except (ValueError, KeyError, TypeError):
                    error = f"HTTP {e.code}"
            except (urllib.error.URLError, OSError, ValueError):
                error = "network problem"
        raise RuntimeError(f"Meta didn't accept the address: {error}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
