"""A small SQLite queue, so a crash or reboot never loses a reel or answers it twice."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (mid TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, mid TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
  question TEXT NOT NULL DEFAULT '', created REAL NOT NULL, state TEXT NOT NULL DEFAULT 'new',
  attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0, noticed INTEGER NOT NULL DEFAULT 0,
  slug TEXT NOT NULL DEFAULT '', session TEXT NOT NULL DEFAULT '', info TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '', outbox TEXT NOT NULL DEFAULT '[]', sent INTEGER NOT NULL DEFAULT 0,
  sending INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS creators (name TEXT PRIMARY KEY, since REAL NOT NULL);
"""


class Store:
    """Job states: new -> ready (info saved) -> answered (outbox saved) -> done | failed."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        os.chmod(path, 0o600)

    def get(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value) -> None:
        self.db.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def is_seen(self, mid: str) -> bool:
        return self.db.execute("SELECT 1 FROM seen WHERE mid=?", (mid,)).fetchone() is not None

    def mark_seen(self, mid: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (mid,))

    @contextmanager
    def together(self):
        """Save everything inside, or nothing if we stop half way."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def add(self, mid: str, kind: str, created: float, url: str = "", question: str = "", outbox: list | None = None) -> None:
        """Queue a job. With an outbox there is nothing to work out, only to send."""
        self.mark_seen(mid)
        self.db.execute("INSERT INTO jobs(mid,kind,url,question,created,state,outbox) VALUES(?,?,?,?,?,?,?)",
                        (mid, kind, url, question, created, "answered" if outbox else "new", json.dumps(outbox or [])))

    def update(self, job_id: int, **values) -> None:
        values = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for k, v in values.items()}
        self.db.execute(f"UPDATE jobs SET {', '.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), job_id))

    def next_job(self) -> sqlite3.Row | None:
        """Oldest unfinished job, strictly in order, so a follow-up never overtakes its reel."""
        row = self.db.execute("SELECT * FROM jobs WHERE state NOT IN ('done','failed') ORDER BY id LIMIT 1").fetchone()
        return row if row and row["next_try"] <= time.time() else None

    def waiting_reel(self) -> sqlite3.Row | None:
        """The newest job, if it is a reel Claude hasn't answered yet. A question sent right after it belongs to it."""
        row = self.db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        return row if row and row["kind"] == "reel" and row["state"] in ("new", "ready") else None

    def latest_reel(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM jobs WHERE kind='reel' ORDER BY id DESC LIMIT 1").fetchone()

    def reel_before(self, job_id: int) -> sqlite3.Row | None:
        """The reel a follow-up is about: the latest one sent. None if that one failed, rather than guessing an older one."""
        row = self.db.execute("SELECT * FROM jobs WHERE kind='reel' AND id<? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
        return row if row and row["slug"] else None

    def creators(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM creators ORDER BY name").fetchall()

    def add_creator(self, name: str, since: float) -> None:
        self.db.execute("INSERT OR IGNORE INTO creators VALUES(?,?)", (name, since))

    def remove_creator(self, name: str) -> bool:
        return self.db.execute("DELETE FROM creators WHERE name=?", (name,)).rowcount > 0

    def has_url(self, url: str) -> bool:
        return self.db.execute("SELECT 1 FROM jobs WHERE url=?", (url,)).fetchone() is not None

    def answered_since(self, when: float) -> int:
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE created>=? AND state IN ('answered','done')", (when,)).fetchone()[0]
