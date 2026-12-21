"""Check the DMs, work through the queue one job at a time, reply to the owner only."""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import re
import shutil
import signal
import sys
import time
from datetime import datetime, timezone

from . import brain, media, notes, webhook
from .config import Config, RetryLater, UserError, set_value
from .instagram import ApiError, Instagram, created, split_text, urls_in
from .store import Store

log = logging.getLogger("reel-to-claude")
POLL = 30
MAX_ATTEMPTS = 4
REPLY_WINDOW = 23.5 * 3600           # Instagram closes the window 24 hours after the owner's message
KEEP_FRAMES = 7 * 86400
HEAD_START = 60                      # polling waits this long, so instant delivery comes first
ACK = "\U0001F916 Got it, watching this reel now."
UNSUPPORTED = ("Instagram didn't let me see that one. On the reel, tap Share, then Copy link, "
               "and paste the link here as a message.")
NO_REEL = "Send me a reel first, then ask me anything about it."
FEED_EVERY = 3 * 3600
COMMAND = re.compile(r"^\s*(add|remove|follow|unfollow)\s+@?([A-Za-z0-9_.]{1,30})\s*$|^\s*(creators|list)\s*$", re.I)
FEED_QUESTION = ("(Saved automatically from a creator the owner follows. Nobody asked a question: "
                 "the reply is a short summary for the owner's notes.)")


class Bot:
    def __init__(self, cfg: Config, api, store: Store, receiver=None, tunnel=None):
        self.cfg, self.api, self.store = cfg, api, store
        self.receiver, self.tunnel = receiver, tunnel

    # ---- reading DMs

    def poll(self) -> None:
        first_run = not self.store.get("started")
        fresh = []
        for conv in self.api.conversations(self.cfg.owner_id):
            for mid in self.api.message_ids(conv):
                if not self.store.is_seen(mid):
                    fresh.append(mid)
        for mid in reversed(fresh):                  # oldest first
            if first_run:
                self.store.mark_seen(mid)            # don't answer old chats on day one
            else:
                m = self.api.message(mid)
                if self.tunnel and self.tunnel.ready and time.time() - created(m) < HEAD_START:
                    break                            # this one and the newer ones: next time, if still needed
                self.receive(mid, m)
        if first_run:
            self.store.put("started", time.time())

    def intake(self) -> None:
        """Messages Meta has delivered instantly."""
        for m in self.receiver.take() if self.receiver else []:
            if not self.store.is_seen(m["id"]):
                self.receive(m["id"], m)

    def known(self, m: dict) -> bool:
        """True if this message already came by the other route. The two routes can give it different IDs."""
        second, text = int(created(m)), (m.get("message") or "").strip()
        here, other = ("hook", "poll") if m.get("instant") else ("poll", "hook")

        def key(route: str, when: int) -> str:
            return hashlib.sha256(f"{route}|{when}|{text}".encode()).hexdigest()
        if any(self.store.is_seen(key(other, second + d)) for d in (0, -1, 1)):
            return True
        if here == "hook" or not m.get("is_unsupported"):    # Meta may still deliver this one later, with its link
            self.store.mark_seen(key(here, second))
        return False

    def receive(self, mid: str, m: dict) -> None:
        with self.store.together():                  # stopping half way must not lose the message
            notice = self.sort(mid, m)
        if notice:
            self.say(created(m), notice)

    def sort(self, mid: str, m: dict) -> str | None:
        """Decide what a message is and queue it. Returns a quick notice to send, if any."""
        if str((m.get("from") or {}).get("id", "")) != self.cfg.owner_id or self.known(m):
            self.store.mark_seen(mid)                # strangers, the bot's own messages, and repeats
            return None
        text, when = (m.get("message") or "").strip(), created(m)
        links = urls_in(m.get("attachments")) + urls_in(m.get("shares"))
        url = next(filter(None, map(media.reel_url, [text, *links])), None) or next(filter(media.is_cdn_url, links), None)
        if url:
            question = " ".join(w for w in text.split() if not w.startswith("https://")).lstrip(" ,.;:-")
            last = self.store.latest_reel()
            if question and last and last["url"] == url and (last["slug"] or last["state"] in ("new", "ready")):
                self.ask(mid, when, question)        # same link again with a question: no need to watch it twice
                return None
            self.store.add(mid, "reel", when, url, question)
            return ACK
        if COMMAND.match(text):
            self.store.add(mid, "creator", when, question=text)
        elif "https://" in text and not links:
            self.store.add(mid, "notice", when, outbox=["I can only read Instagram reel links."])
        elif text:
            self.ask(mid, when, text)
        elif m.get("is_unsupported") or links or m.get("attachments") or m.get("shares"):
            self.store.add(mid, "notice", when, outbox=[UNSUPPORTED])
        else:
            log.info("message with nothing readable: fields %s", sorted(m))
            self.store.mark_seen(mid)
        return None

    def ask(self, mid: str, when: float, question: str) -> None:
        waiting = self.store.waiting_reel()
        if waiting:                                  # typed right after sharing the reel, before it was answered
            self.store.update(waiting["id"], question=f"{waiting['question']} {question}".strip())
            self.store.mark_seen(mid)
        else:
            self.store.add(mid, "ask", when, question=question)

    def feed(self) -> None:
        """Queue new reels from the owner's creators: no DM for them, they go to the notes and the morning review."""
        now = time.time()
        if now - float(self.store.get("feed_checked", "0")) < FEED_EVERY or not self.store.creators():
            return
        self.store.put("feed_checked", now)
        day = f"feed:{datetime.now():%Y-%m-%d}"
        for c in self.store.creators():
            try:
                reels = self.api.recent_reels(c["name"])
            except ApiError as e:
                if e.bad_token:
                    raise
                log.warning("couldn't check %s: %s", c["name"], e)
                continue
            for r in sorted(reels, key=lambda r: r.get("timestamp", "")):
                when, mid = created({"created_time": r.get("timestamp", "")}), f"feed:{r['id']}"
                url = media.reel_url(r["permalink"])
                if not url or when <= c["since"] or self.store.is_seen(mid) or self.store.has_url(url):
                    continue
                if int(self.store.get(day, "0")) >= self.cfg.feed_daily:
                    return
                with self.store.together():
                    self.store.add(mid, "feed", when, url, question=c["name"])
                    self.store.put(day, int(self.store.get(day, "0")) + 1)

    def creator(self, job) -> list[str]:
        m = COMMAND.match(job["question"])
        if m[3]:
            names = [c["name"] for c in self.store.creators()]
            return [("Creators I check: " + ", ".join("@" + n for n in names)) if names else
                    "No creators yet. Send \"add @name\" to add one."]
        name = m[2].lower()
        if m[1].lower() in ("remove", "unfollow"):
            gone = self.store.remove_creator(name)
            return [f"Removed @{name}." if gone else f"@{name} wasn't on the list."]
        try:
            self.api.recent_reels(name, 1)
        except ApiError as e:
            if e.bad_token or e.status in (0, 429) or e.status >= 500:
                raise
            return [f"I can't see @{name}'s reels. Instagram only shows them for public business or creator accounts."]
        self.store.add_creator(name, time.time())
        topics = self.cfg.feed_topics or brain.TOPICS.replace(";", ",")
        return [f"Added @{name}. I'll check every few hours, keep only reels about {topics}, "
                f"and put them in your morning review instead of messaging you."]

    def say(self, when: float, text: str) -> None:
        """Best-effort notice. Real answers go through the outbox instead."""
        if time.time() - when < REPLY_WINDOW:
            try:
                self.api.send(self.cfg.owner_id, text)
            except ApiError as e:
                log.warning("notice not sent: %s", e)

    # ---- working through the queue

    def work(self) -> bool:
        """Do one job. False if there was nothing to do."""
        job = self.store.next_job()
        if not job:
            return False
        try:
            if job["state"] != "answered":
                self.answer(job)
                job = self.store.db.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
            self.deliver(job)
        except RetryLater as e:
            self.later(job, e)
        except UserError as e:
            log.info("job %s failed: %s", job["id"], e)
            self.store.update(job["id"], state="answered", outbox=[str(e)], error=str(e))
        except ApiError as e:
            if e.bad_token:
                raise
            self.later(job, RetryLater(str(e), time.time() + 60))
        except Exception:
            log.exception("job %s broke", job["id"])
            self.later(job, RetryLater("unexpected error", time.time() + 60))
        return True

    def later(self, job, e: RetryLater) -> None:
        log.info("job %s will retry: %s", job["id"], e)
        attempts = job["attempts"] + (0 if e.notice else 1)      # waiting for a known limit isn't a failure
        if attempts >= MAX_ATTEMPTS:
            if job["state"] == "answered":
                self.store.update(job["id"], state="failed", error=str(e))
            else:
                self.store.update(job["id"], state="answered", error=str(e), next_try=0, attempts=0,
                                  outbox=["Sorry, I tried a few times and couldn't finish this one. Please send it again later."])
            return
        self.store.update(job["id"], attempts=attempts, next_try=e.when, error=str(e))
        if e.notice and not job["noticed"]:
            self.store.update(job["id"], noticed=1)
            self.say(job["created"], e.notice)

    def answer(self, job) -> None:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        if self.store.answered_since(today.timestamp()) >= self.cfg.daily_limit:
            raise RetryLater("daily limit", today.timestamp() + 86460, "That's the daily limit you set. I'll do this one tomorrow.")
        if job["kind"] == "creator":
            self.store.update(job["id"], state="answered", outbox=self.creator(job))
            return
        if job["kind"] == "ask":
            reel = self.store.reel_before(job["id"])
            if not reel:
                raise UserError(NO_REEL)
            result, session = brain.follow_up(json.loads(reel["info"]), reel["summary"], job["question"],
                                              self.cfg.work_dir / str(reel["id"]), reel["session"])
            notes.add_follow_up(self.cfg.notes_dir, reel["slug"], job["question"], result["reply"])
            self.store.update(reel["id"], session=session)
            self.store.update(job["id"], state="answered", outbox=split_text(result["reply"]), attempts=0)
            return
        work = self.cfg.work_dir / str(job["id"])
        if job["state"] == "new":
            info = media.prepare(job["url"], work, self.cfg)
            self.store.update(job["id"], state="ready", info=info)
        else:
            info = json.loads(job["info"])
        self.intake()                                # a question may have arrived while the reel was downloading
        question = self.store.db.execute("SELECT question FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        if job["kind"] == "feed":
            keep, topic = brain.on_topic(info, self.cfg.feed_topics, work)
            self.feed_log(job, keep, topic)
            if not keep:
                shutil.rmtree(work, ignore_errors=True)
                self.store.update(job["id"], state="done", error=f"skipped, about {topic}")
                return
            question = FEED_QUESTION
        result, session = brain.first(info, question, work)
        when = datetime.fromtimestamp(job["created"])
        slug = notes.slug_for(result["title"], str(job["id"]), when)
        notes.save(self.cfg.notes_dir, slug, info, result, question, when)
        self.store.update(job["id"], state="answered", slug=slug, session=session, summary=result["summary"],
                          outbox=[] if job["kind"] == "feed" else split_text(result["reply"]), attempts=0)

    def feed_log(self, job, keep: bool, topic: str) -> None:
        """One line per creator reel, kept or not, for the morning review."""
        path = self.cfg.notes_dir / "FEED.md"
        line = (f"- {datetime.now():%Y-%m-%d} @{job['question']} {'kept' if keep else 'skipped'}: "
                f"{notes.clean(topic, 80)} ({job['url']})\n")
        old = path.read_text(encoding="utf-8") if path.exists() else f"# Reels from your creators\n\n> {notes.MARK}\n\n"
        if job["url"] not in old:
            notes.write_private(path, old + line)

    def deliver(self, job) -> None:
        parts = json.loads(job["outbox"])
        for i in range(job["sent"], len(parts)):
            if time.time() - job["created"] > REPLY_WINDOW:
                self.store.update(job["id"], error="too late to reply; the note is saved")
                break
            if job["sending"] == i + 1 and self.already_sent(parts[i], job["created"]):
                self.store.update(job["id"], sent=i + 1)     # we stopped between sending and saving
                continue
            self.store.update(job["id"], sending=i + 1)
            self.api.send(self.cfg.owner_id, parts[i])
            self.store.update(job["id"], sent=i + 1)
        self.store.update(job["id"], state="done")

    def already_sent(self, text: str, since: float) -> bool:
        for conv in self.api.conversations(self.cfg.owner_id):
            for mid in self.api.message_ids(conv)[:6]:
                m = self.api.message(mid)
                if str((m.get("from") or {}).get("id", "")) != self.cfg.owner_id and (m.get("message") or "").strip() == text.strip() \
                        and created(m) >= int(since):
                    return True
        return False

    # ---- housekeeping

    def housekeeping(self) -> None:
        now = time.time()
        if not self.api.unified and now - float(self.store.get("token_refreshed", "0")) > 7 * 86400:
            try:
                self.api.token = self.api.refresh()
                set_value("IG_TOKEN", self.api.token)
                self.store.put("token_refreshed", now)
            except ApiError as e:                            # a token under 24 hours old can't be refreshed yet
                log.warning("token not refreshed: %s", e)
                self.store.put("token_refreshed", now - 6 * 86400)
        if self.cfg.work_dir.exists():
            for d in self.cfg.work_dir.iterdir():
                if d.is_dir() and now - d.stat().st_mtime > KEEP_FRAMES:
                    shutil.rmtree(d, ignore_errors=True)


def run(cfg: Config) -> None:
    cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(cfg.state_dir / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("reel-to-claude is already running.")
    receiver = tunnel = None
    if cfg.app_id and cfg.app_secret:
        receiver = webhook.Receiver(cfg.app_secret)
        tunnel = webhook.Tunnel(receiver, cfg.app_id, cfg.app_secret)
        tunnel.start()

        def leave(*_):
            tunnel.stop()
            sys.exit(0)
        signal.signal(signal.SIGTERM, leave)
    bot = Bot(cfg, Instagram(cfg.ig_token), Store(cfg.state_dir / "queue.db"), receiver, tunnel)
    log.info("started")
    last_care, wait = 0.0, POLL
    while True:
        try:
            if time.time() - last_care > 6 * 3600:
                bot.housekeeping()
                last_care = time.time()
            bot.intake()
            bot.poll()
            bot.feed()
            while bot.work():
                bot.intake()
                bot.poll()
            wait = POLL
        except ApiError as e:
            log.warning("%s", e)
            if e.bad_token:
                log.error("The Instagram token no longer works. Make a new one and put it in the config file.")
                wait = 3600
            else:
                wait = min(wait * 2, 600)
        if receiver:
            receiver.wake.wait(wait)
            receiver.wake.clear()
        else:
            time.sleep(wait)
