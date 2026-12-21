"""Settings and shared error types. Secrets live in a private file, never in the repo."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
CONFIG_DIR = HOME / ".config" / "reel-to-claude"
CONFIG_FILE = CONFIG_DIR / "config.env"
ABOUT_FILE = CONFIG_DIR / "about-me.txt"
WATCH_ENV = HOME / ".config" / "watch" / ".env"      # reuse the claude-video Groq key if there is one

TEMPLATE = """# reel-to-claude settings. Keep this file private.
GROQ_API_KEY=
IG_TOKEN=
IG_OWNER_ID=
# Needed for reels sent with the Share button. Both are in the Meta app, under App settings > Basic.
META_APP_ID=
META_APP_SECRET=
# Most reels answered per day, and longest reel in seconds.
DAILY_LIMIT=40
MAX_SECONDS=600
# Reels from creators you add by DM ("add @name"): most per day, and the topics to keep.
FEED_DAILY=5
FEED_TOPICS=
"""


class UserError(Exception):
    """A final failure. The text is safe to show in the DM."""


class RetryLater(Exception):
    """Temporary failure. `when` is a Unix time, `notice` is an optional message for the owner."""

    def __init__(self, reason: str, when: float, notice: str | None = None):
        super().__init__(reason)
        self.when, self.notice = when, notice


def read_env(path: Path) -> dict[str, str]:
    values = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def set_value(key: str, value: str) -> None:
    text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else TEMPLATE
    lines = [l for l in text.splitlines() if l.split("=", 1)[0].strip() != key]
    write_private(CONFIG_FILE, "\n".join(lines + [f"{key}={value}"]) + "\n")


@dataclass
class Config:
    groq_key: str = ""
    ig_token: str = ""
    owner_id: str = ""
    app_id: str = ""
    app_secret: str = ""
    daily_limit: int = 40
    max_seconds: int = 600
    feed_daily: int = 5
    feed_topics: str = ""
    notes_dir: Path = field(default_factory=lambda: HOME / "reels")
    state_dir: Path = field(default_factory=lambda: HOME / ".local" / "state" / "reel-to-claude")

    @property
    def work_dir(self) -> Path:
        return self.state_dir / "work"


def load() -> Config:
    v = read_env(CONFIG_FILE)
    return Config(
        groq_key=v.get("GROQ_API_KEY") or read_env(WATCH_ENV).get("GROQ_API_KEY", ""),
        ig_token=v.get("IG_TOKEN", ""),
        owner_id=v.get("IG_OWNER_ID", ""),
        app_id=v.get("META_APP_ID", ""),
        app_secret=v.get("META_APP_SECRET", ""),
        daily_limit=int(v.get("DAILY_LIMIT") or 40),
        max_seconds=int(v.get("MAX_SECONDS") or 600),
        feed_daily=int(v.get("FEED_DAILY") or 5),
        feed_topics=v.get("FEED_TOPICS", ""),
    )
