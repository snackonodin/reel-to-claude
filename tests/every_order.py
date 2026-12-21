"""Try every order in which things can happen to the bot, instead of only the ones we thought of.

This runs the real Bot and Store code against a pretend Instagram. From each situation it tries every next event:
a message is sent, Meta delivers it (or never does, or delivers it twice), the bot polls, works, or time passes. It also
stops the bot dead before every single database write and before and after every message it sends, then restarts it.
From every situation reached, it lets things settle and checks the rules in `broken_rules`.

Run it alone with:  python tests/every_order.py
"""
from __future__ import annotations

import sqlite3
import sys
import time as real_time
import types
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reel_to_claude import brain, daemon, media, notes, store  # noqa: E402
from reel_to_claude.config import Config  # noqa: E402

OWNER, BOT = "111", "999"
START = int(real_time.time()) // 86400 * 86400 + 43200       # midday, so no run crosses midnight
A, B = (f"https://www.instagram.com/reel/{c * 10}/" for c in "AB")


class Crash(BaseException):
    pass


@dataclass(frozen=True)
class World:
    """Everything outside the bot's database."""
    now: int = START
    sent: tuple = ()             # when each planned message was sent
    hooks: tuple = ()            # how often Meta delivered each one
    inbox: tuple = ()            # delivered, but not yet looked at by the bot
    replies: tuple = ()          # (time, text) the owner received
    crashed: bool = False
    trace: tuple = field(default=(), compare=False)


class Clock:
    now = START

    def time(self):
        return self.now


CLOCK = Clock()


class Db:
    """The real database, plus a chance to stop the program before any write."""

    def __init__(self, conn, fuse):
        self.conn, self.fuse = conn, fuse

    def execute(self, sql, *args):
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "COMMIT")):
            self.fuse()
        return self.conn.execute(sql, *args)


def message(plan, i, sent, route):
    kind, text = plan[i]
    when = datetime.fromtimestamp(sent[i], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    m = {"id": f"{route}{i}", "from": {"id": OWNER}, "created_time": when, "message": "" if kind == "share" else text}
    if kind == "share" and route == "hook":
        m["attachments"] = [{"type": "ig_reel", "payload": {"url": text}}]
    if kind == "share" and route == "poll":
        m["is_unsupported"] = True
    return m | ({"instant": True} if route == "hook" else {})


class Run:
    """One bot process, loaded from a saved situation."""

    def __init__(self, plan, world, blob, ready, crash_at=None):
        self.plan, self.world, self.effects, self.crash_at = plan, world, 0, crash_at
        self.inbox, self.replies = list(world.inbox), list(world.replies)
        CLOCK.now = world.now
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.deserialize(blob[0])
        conn.row_factory = sqlite3.Row
        self.conn = conn
        s = store.Store.__new__(store.Store)
        s.db = Db(conn, self.fuse)
        self.bot = daemon.Bot(Config(owner_id=OWNER, daily_limit=999), self, s, self, types.SimpleNamespace(ready=ready))

    def fuse(self):
        self.effects += 1
        if self.effects == self.crash_at:
            raise Crash

    # the parts of Instagram and the receiver that the bot uses
    def take(self):
        got, self.inbox = self.inbox, []
        return [message(self.plan, i, self.world.sent, "hook") for i in got]

    def conversations(self, user_id=""):
        return ["c"]

    def message_ids(self, conv):
        ids = [(t, 0, f"poll{i}") for i, t in enumerate(self.world.sent)] + \
              [(t, 1 + n, f"reply{n}") for n, (t, _) in enumerate(self.replies)]
        return [i for *_, i in sorted(ids, reverse=True)][:20]

    def message(self, mid):
        if mid.startswith("reply"):
            when, text = self.replies[int(mid[5:])]
            return {"id": mid, "from": {"id": BOT}, "message": text,
                    "created_time": datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")}
        return message(self.plan, int(mid[4:]), self.world.sent, "poll")

    def send(self, user_id, text):
        assert user_id == OWNER
        self.fuse()
        self.replies.append((CLOCK.now, text))
        self.fuse()

    def do(self, name):
        crashed = False
        try:
            {"intake": self.bot.intake, "poll": self.bot.poll, "work": self.bot.work}[name]()
        except Crash:
            crashed = True
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            self.inbox = []                                  # memory is lost
        w, blob = self.world, self.conn.serialize()
        rows = tuple(tuple(sorted(map(tuple, self.conn.execute(f"SELECT * FROM {t}")), key=repr)) for t in ("seen", "jobs"))
        self.conn.close()
        return replace(w, inbox=tuple(self.inbox), replies=tuple(self.replies), crashed=w.crashed or crashed,
                       trace=w.trace + (name + (f" (stopped at step {self.crash_at})" if crashed else ""),)), \
            (blob, hash(rows)), self.effects


def settle(plan, world, blob, ready):
    """No more events: time passes and the bot catches up."""
    run, quiet = Run(plan, world, blob, ready), 0
    for _ in range(20):
        before = len(run.replies)
        CLOCK.now += 120
        run.bot.intake()
        run.bot.poll()
        while run.bot.work():
            pass
        quiet = quiet + 1 if len(run.replies) == before else 0
        stuck = run.conn.execute("SELECT COUNT(*) FROM jobs WHERE state!='done'").fetchone()[0]
        if quiet >= 2 and not stuck:
            break
    run.conn.close()
    return replace(world, replies=tuple(run.replies)), stuck


def broken_rules(plan, world, stuck):
    texts = [t for _, t in world.replies]
    if stuck:
        yield "a job never finished"
    for i in range(len(world.sent)):
        kind, text = plan[i]
        if kind == "question":
            if not any(text in t for t in texts) and daemon.NO_REEL not in texts:
                yield f"question {i} was silently dropped"
            continue
        answers = sum(t.startswith(f"answer {text}") for t in texts)
        if answers > 1:
            yield f"reel {i} was answered {answers} times"
        if answers == 0 and daemon.UNSUPPORTED not in texts:
            yield f"reel {i} was silently dropped"
        if answers == 0 and (kind == "link" or world.hooks[i]) and not world.crashed:
            yield f"reel {i} arrived with its link but was never answered"


def explore(plan, ready=True, crashes=True, retries=1, waits=2, limit=60_000, plant=None):
    """Return (situations checked, first broken rule or None)."""
    keep = {(daemon, "time"): daemon.time, (store, "time"): store.time, (media, "prepare"): media.prepare,
            (brain, "first"): brain.first, (brain, "follow_up"): brain.follow_up, (notes, "save"): notes.save,
            (notes, "add_follow_up"): notes.add_follow_up}
    daemon.time = store.time = CLOCK
    media.prepare = lambda url, work, cfg: {"url": url}
    brain.first = lambda info, q, work: ({"title": "t", "reply": f"answer {info['url']} {q}", "summary": ""}, "s")
    brain.follow_up = lambda info, summary, q, work, s: ({"reply": f"more {info['url']} {q}"}, s)
    notes.save = notes.add_follow_up = lambda *a, **k: None
    if plant:
        owner, name, broken = plant
        keep[owner, name] = getattr(owner, name)
        setattr(owner, name, broken)
    try:
        conn = sqlite3.connect(":memory:")
        conn.executescript(store.SCHEMA + "INSERT INTO meta VALUES('started','1');")
        start = (World(hooks=(0,) * len(plan)), (conn.serialize(), 0))
        todo, known = deque([start]), {(start[0], 0)}
        while todo:
            world, blob = todo.popleft()
            end, stuck = settle(plan, world, blob, ready)
            for rule in broken_rules(plan, end, stuck):
                return len(known), f"{rule}\n  what happened: {' -> '.join(world.trace) or 'nothing'} -> (settles)\n  replies: {end.replies}"
            nexts, n = [], len(world.sent)
            if n < len(plan):
                nexts.append((replace(world, now=world.now + 5, sent=world.sent + (world.now + 5,),
                                      trace=world.trace + (f"owner sends {n} ({plan[n][0]})",)), blob))
            for i in range(n):
                if world.hooks[i] <= retries and i not in world.inbox:
                    hooks = world.hooks[:i] + (world.hooks[i] + 1,) + world.hooks[i + 1:]
                    nexts.append((replace(world, hooks=hooks, inbox=world.inbox + (i,),
                                          trace=world.trace + (f"Meta delivers {i}",)), blob))
            if world.now < START + 5 * len(plan) + 61 * waits:
                nexts.append((replace(world, now=world.now + 61, trace=world.trace + ("a minute passes",)), blob))
            for name in ("intake", "poll", "work"):
                w, b, effects = Run(plan, world, blob, ready).do(name)
                nexts.append((w, b))
                if crashes and not world.crashed:
                    nexts += [Run(plan, world, blob, ready, k).do(name)[:2] for k in range(1, effects + 1)]
            for item in nexts:
                f = (item[0], item[1][1])
                if f not in known:
                    known.add(f)
                    todo.append(item)
            if len(known) > limit:
                return len(known), "too many situations: make the plan smaller"
        return len(known), None
    finally:
        for (module, name), value in keep.items():
            setattr(module, name, value)


PLANS = {
    "one shared reel": dict(plan=[("share", A)]),
    "one shared reel, tunnel down": dict(plan=[("share", A)], ready=False),
    "one pasted link": dict(plan=[("link", A)]),
    "shared reel, then a question": dict(plan=[("share", A), ("question", "is it free")], retries=0, waits=1, crashes=False),
}


@contextmanager
def no_transaction(self):
    yield


# Bugs put in on purpose. If the checker misses one, the checker itself is broken.
PLANTED = {
    "stopping half way loses a message": dict(PLANS["one shared reel"], plant=(store.Store, "together", no_transaction)),
    "both routes are answered": dict(PLANS["one pasted link"], plant=(daemon.Bot, "known", lambda self, m: False)),
    "resends without looking": dict(PLANS["one pasted link"], plant=(daemon.Bot, "already_sent", lambda self, text, since: False)),
}


def check(title: str) -> tuple[bool, str]:
    """Run one plan or planted bug. The first value is True if it went as it should."""
    t, planted = real_time.time(), title in PLANTED
    count, problem = explore(**(PLANTED if planted else PLANS)[title])
    good = bool(problem) == planted and "too many" not in (problem or "")
    result = f"caught: {problem}" if planted and problem else problem or ("MISSED" if planted else "no broken rule")
    return good, f"{'ok ' if good else 'BAD'} {'planted: ' if planted else ''}{title} ({count:,} situations, {real_time.time() - t:.0f} s)\n  {result}"


if __name__ == "__main__":
    with ProcessPoolExecutor(2) as pool:
        results = list(pool.map(check, [*PLANS, *PLANTED]))
    print("\n".join(text for _, text in results))
    sys.exit(not all(good for good, _ in results))
