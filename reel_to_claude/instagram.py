"""Minimal client for Meta's official Instagram API (Instagram Login)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

BASE = "https://graph.instagram.com"              # tokens from "Instagram login" (IG...)
UNIFIED = "https://graph.facebook.com"            # tokens from "Unified login" (EA...)
VERSION = "v27.0"
MAX_TEXT = 1000                      # bytes, set by Instagram
FIELDS = ("id,created_time,from,to,message,attachments,shares,is_unsupported",
          "id,created_time,from,to,message,attachments,shares",
          "id,created_time,from,to,message,attachments",
          "id,created_time,from,to,message")


class ApiError(Exception):
    """Holds Meta's error text only. Never the URL, because that carries the token."""

    def __init__(self, status: int, code: int, message: str):
        super().__init__(f"Instagram API error {status}/{code}: {message}")
        self.status, self.code = status, code

    @property
    def bad_token(self) -> bool:
        return self.code == 190 or self.status == 401


class Instagram:
    def __init__(self, token: str):
        self.token = token
        self._fields = 0
        self._account = ""

    @property
    def unified(self) -> bool:
        return self.token.startswith("EA")

    @property
    def account(self) -> str:
        """The bot in URLs. With Unified login "me" is a system user, so the account's own ID is needed."""
        if not self.unified:
            return "me"
        if not self._account:
            self._account = str(self.me()["id"])
        return self._account

    def _call(self, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        query = urllib.parse.urlencode({**(params or {}), "access_token": self.token})
        req = urllib.request.Request(f"{UNIFIED if self.unified else BASE}/{path}?{query}", method="POST" if body else "GET",
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"} if body else {})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())["error"]
                raise ApiError(e.code, int(err.get("code", 0)), str(err.get("message", ""))[:300].replace(self.token, "[token]")) from None
            except (ValueError, KeyError, TypeError):
                raise ApiError(e.code, 0, "unreadable error") from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ApiError(0, 0, "network problem") from None

    def me(self) -> dict:
        if self.unified:
            found = self._call(f"{VERSION}/me/assigned_instagram_accounts", {"fields": "id,username"}).get("data", [])
            if len(found) != 1:
                raise ApiError(0, 0, f"this token covers {len(found)} Instagram accounts, but it should cover only the bot")
            return found[0]
        d = self._call(f"{VERSION}/me", {"fields": "user_id,username"})
        return d["data"][0] if d.get("data") else d          # Meta's docs show a list, so accept both shapes

    def conversations(self, user_id: str = "") -> list[str]:
        params = {"platform": "instagram", **({"user_id": user_id} if user_id else {})}
        return [c["id"] for c in self._call(f"{VERSION}/{self.account}/conversations", params).get("data", [])]

    def message_ids(self, conversation: str) -> list[str]:
        """Newest first. Only the latest 20 can be opened, so older ones are not worth listing."""
        data = self._call(f"{VERSION}/{conversation}", {"fields": "messages"})
        return [m["id"] for m in data.get("messages", {}).get("data", [])][:20]

    def message(self, mid: str) -> dict:
        while True:
            try:
                return self._call(f"{VERSION}/{mid}", {"fields": FIELDS[self._fields]})
            except ApiError as e:
                # Meta doesn't document every field for this login type: drop the ones it rejects.
                if e.code == 100 and "field" in str(e).lower() and self._fields < len(FIELDS) - 1:
                    self._fields += 1
                    continue
                raise

    def send(self, user_id: str, text: str) -> None:
        self._call(f"{VERSION}/{self.account}/messages", body={"recipient": {"id": user_id}, "message": {"text": text}})

    def recent_reels(self, username: str, count: int = 10) -> list[dict]:
        """A creator's latest reels. Works only for public business or creator accounts."""
        fields = f"business_discovery.username({username}){{media.limit({count}){{id,permalink,media_product_type,timestamp}}}}"
        media = self._call(f"{VERSION}/{self.account}", {"fields": fields})["business_discovery"].get("media", {})
        return [m for m in media.get("data", []) if m.get("media_product_type") == "REELS" and m.get("permalink")]

    def subscribe(self) -> None:
        """Link the app to the account's messages. Without this, replies were refused as "outside of allowed window"."""
        self._call(f"{VERSION}/{self.account}/subscribed_apps", {"subscribed_fields": "messages"}, {"subscribed_fields": "messages"})

    def refresh(self) -> str:
        return self._call("refresh_access_token", {"grant_type": "ig_refresh_token"})["access_token"]


def created(message: dict) -> float:
    try:
        return datetime.strptime(message["created_time"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (KeyError, ValueError):
        return time.time()


def urls_in(value) -> list[str]:
    """Every link anywhere in the attachments or shares, whatever shape Meta returns them in."""
    if isinstance(value, dict):
        return [u for v in value.values() for u in urls_in(v)]
    if isinstance(value, list):
        return [u for v in value for u in urls_in(v)]
    return [value] if isinstance(value, str) and value.startswith("https://") else []


def split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Split at sentence or word ends, counting bytes, and never inside a character."""
    text = text.strip()
    if len(text.encode()) <= limit:
        return [text]
    room, parts = limit - 8, []                      # 8 bytes for the "12/12 " prefix
    while text:
        if len(text.encode()) <= room:
            parts.append(text)
            break
        cut = text.encode()[:room].decode("utf-8", "ignore")
        for sep in ("\n\n", "\n", ". ", "\u0964 ", " "):
            i = cut.rfind(sep)
            if i > len(cut) // 2:
                cut = cut[:i + len(sep)]
                break
        parts.append(cut.strip())
        text = text[len(cut):].strip()
    return [f"{i}/{len(parts)} {p}" for i, p in enumerate(parts, 1)]
