import json
import time
from datetime import datetime, timezone

import pytest

from reel_to_claude import brain, daemon, media
from reel_to_claude.config import Config, RetryLater, UserError
from reel_to_claude.instagram import ApiError
from reel_to_claude.store import Store

OWNER, BOT = "111", "999"
LINK = "https://www.instagram.com/reel/ABCDE12345/"
INFO = {"url": LINK, "duration": 5, "frames": [["frame_01.jpg", 1.0]], "transcript": "", "language": "",
        "speech": "The reel has no sound.", "caption": "", "creator": "someone"}


class FakeApi:
    token = "t"

    def __init__(self):
        self.msgs, self.sent, self.fail_send = [], [], None

    def dm(self, text="", sender=OWNER, age=0, **extra):
        when = datetime.fromtimestamp(time.time() - age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
        self.msgs.insert(0, {"id": f"m{len(self.msgs)}", "from": {"id": sender}, "message": text, "created_time": when, **extra})

    def conversations(self, user_id=""):
        return ["c"]

    def message_ids(self, conv):
        return [m["id"] for m in self.msgs[:20]]

    def message(self, mid):
        return next(m for m in self.msgs if m["id"] == mid)

    def send(self, user_id, text):
        assert user_id == OWNER
        if self.fail_send:
            err, self.fail_send = self.fail_send, None
            raise err
        self.sent.append(text)
        self.dm(text, sender=BOT)


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "prepare", lambda url, work, cfg: dict(INFO))
    asked = []

    def first(info, question, work):
        asked.append(("first", question))
        return {"title": "A tool", "reply": f"answer:{question}", "summary": "s", "key_points": [], "tools": [], "verdict": "none"}, "sess"

    def follow(info, summary, question, work, session):
        asked.append(("follow", question))
        return {"reply": f"more:{question}"}, session

    monkeypatch.setattr(brain, "first", first)
    monkeypatch.setattr(brain, "follow_up", follow)
    cfg = Config(owner_id=OWNER, notes_dir=tmp_path / "reels", state_dir=tmp_path / "state")
    b = daemon.Bot(cfg, FakeApi(), Store(tmp_path / "state" / "q.db"))
    b.asked = asked
    b.poll()
    return b


def drain(b):
    b.poll()
    while b.work():
        pass


def test_reel_then_follow_up_saves_note(bot):
    bot.api.dm(LINK + " is it free?")
    drain(bot)
    assert bot.api.sent == [daemon.ACK, "answer:is it free?"]
    bot.api.dm("and on mac?")
    drain(bot)
    assert bot.api.sent[-1] == "more:and on mac?"
    note = next(p for p in bot.cfg.notes_dir.glob("*.md") if p.name != "INDEX.md").read_text()
    assert "Follow-up" in note and LINK in note
    drain(bot)
    assert len(bot.api.sent) == 3                     # nothing is answered twice


def test_question_sent_right_after_reel_joins_it(bot):
    bot.api.dm(LINK)
    bot.api.dm("what app is this")
    drain(bot)
    assert bot.asked == [("first", "what app is this")]


@pytest.mark.parametrize("extra", [
    {"shares": {"data": [{"link": LINK}]}},
    {"attachments": {"data": [{"type": "ig_reel", "payload": {"url": "https://scontent-del1.cdninstagram.com/v.mp4?x=1"}}]}},
])
def test_shared_reel_in_any_shape(bot, extra):
    bot.api.dm("", **extra)
    drain(bot)
    assert bot.api.sent[-1] == "answer:"


def test_stranger_gets_nothing(bot):
    bot.api.dm(LINK, sender="666")
    drain(bot)
    assert bot.api.sent == [] and bot.asked == []


def test_old_messages_ignored_on_first_run(tmp_path):
    api = FakeApi()
    api.dm(LINK)
    b = daemon.Bot(Config(owner_id=OWNER, state_dir=tmp_path), api, Store(tmp_path / "q.db"))
    b.poll()
    assert b.work() is False and api.sent == []


def test_unsupported_share_and_other_links(bot):
    bot.api.dm("", is_unsupported=True)
    bot.api.dm("https://example.com/reel/ABCDE12345/")
    drain(bot)
    assert bot.api.sent == [daemon.UNSUPPORTED, "I can only read Instagram reel links."]


def test_two_reels_stay_separate_and_in_order(bot):
    bot.api.dm(LINK + " one")
    bot.api.dm(LINK.replace("ABCDE", "FGHIJ") + " two")
    drain(bot)
    assert [s for s in bot.api.sent if s != daemon.ACK] == ["answer:one", "answer:two"]
    assert len(list(bot.cfg.notes_dir.glob("2*.md"))) == 2


def test_failed_reel_is_explained_and_follow_up_does_not_use_an_older_one(bot, monkeypatch):
    bot.api.dm(LINK)
    drain(bot)

    def private(*a):
        raise UserError(media.BAD_REEL)
    monkeypatch.setattr(media, "prepare", private)
    bot.api.dm(LINK)
    drain(bot)
    assert bot.api.sent[-1] == media.BAD_REEL
    bot.api.dm("what was it?")
    drain(bot)
    assert bot.api.sent[-1] == daemon.NO_REEL


def test_limit_queues_with_one_notice(bot, monkeypatch):
    real, state = brain.first, {"limited": True}

    def limited(*a):
        if state["limited"]:
            raise RetryLater("limit", time.time() - 1, "queued")
        return real(*a)
    monkeypatch.setattr(brain, "first", limited)
    bot.api.dm(LINK)
    bot.poll()
    for _ in range(6):
        bot.work()
    assert bot.api.sent == [daemon.ACK, "queued"]
    state["limited"] = False
    drain(bot)
    assert bot.api.sent[-1] == "answer:"


def test_gives_up_after_repeated_errors(bot, monkeypatch):
    def broken(*a):
        raise RetryLater("x", 0)
    monkeypatch.setattr(brain, "first", broken)
    bot.api.dm(LINK)
    drain(bot)
    assert "couldn't finish" in bot.api.sent[-1] and len(bot.api.sent) == 2


@pytest.mark.parametrize("arrived", [True, False])
def test_crash_while_sending(bot, arrived):
    """Stopped between sending and saving: resend only if the message never arrived."""
    bot.api.dm(LINK)
    bot.poll()
    job = bot.store.next_job()
    bot.answer(job)
    bot.store.update(job["id"], sending=1)
    if arrived:
        bot.api.send(OWNER, "answer:")
    drain(bot)
    assert bot.api.sent.count("answer:") == 1


def test_network_drop_while_sending_retries(bot):
    bot.api.dm(LINK)
    bot.poll()
    bot.api.fail_send = ApiError(0, 0, "network problem")
    bot.work()
    job = bot.store.db.execute("SELECT * FROM jobs").fetchone()
    assert job["state"] == "answered" and job["next_try"] > time.time()
    bot.store.update(job["id"], next_try=0)
    drain(bot)
    assert bot.api.sent.count("answer:") == 1 and len(bot.asked) == 1


def test_too_late_to_reply_still_saves_note(bot):
    bot.api.dm(LINK, age=25 * 3600)
    drain(bot)
    assert bot.api.sent == [] and list(bot.cfg.notes_dir.glob("2*.md"))


def test_daily_limit(bot):
    bot.cfg.daily_limit = 1
    bot.api.dm(LINK)
    drain(bot)
    bot.api.dm(LINK)
    drain(bot)
    assert "daily limit" in bot.api.sent[-1]


def test_same_link_again_with_a_question_is_a_follow_up(bot):
    bot.api.dm(LINK)
    drain(bot)
    bot.api.dm(LINK + " , how does this work?")
    drain(bot)
    assert bot.asked == [("first", ""), ("follow", "how does this work?")]


def test_same_link_again_before_the_answer_joins_it(bot):
    bot.api.dm(LINK)
    bot.api.dm(LINK + " is it free?")
    drain(bot)
    assert bot.asked == [("first", "is it free?")]


# ---- reels from creators the owner adds by DM

def feed_bot(bot, monkeypatch, reels, keep=True):
    bot.api.reels = reels
    bot.api.recent_reels = lambda name, count=10: [r for r in bot.api.reels if r.get("of", name) == name]
    monkeypatch.setattr(brain, "on_topic", lambda info, topics, work: (keep, "coding" if keep else "cooking"))
    return bot


def reel(n, age=0, of="dev"):
    when = datetime.fromtimestamp(time.time() - age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    return {"id": str(n), "of": of, "permalink": f"https://www.instagram.com/reel/FEED{n:05d}/", "timestamp": when,
            "media_product_type": "REELS"}


def test_creator_commands(bot, monkeypatch):
    feed_bot(bot, monkeypatch, [])
    for text in ("add @dev", "list", "remove @dev", "remove @dev"):
        bot.api.dm(text)
    drain(bot)
    assert bot.api.sent[0].startswith("Added @dev.") and bot.api.sent[1:] == ["Creators I check: @dev", "Removed @dev.",
                                                                            "@dev wasn't on the list."]


def test_creator_that_cant_be_seen(bot):
    def hidden(name, count=10):
        raise ApiError(400, 110, "not a business account")
    bot.api.recent_reels = hidden
    bot.api.dm("add @someone")
    drain(bot)
    assert "can't see @someone" in bot.api.sent[-1] and not bot.store.creators()


def test_only_new_reels_once_no_dm_and_a_note(bot, monkeypatch):
    feed_bot(bot, monkeypatch, [reel(1, age=3600)])               # posted before it was added: ignored
    bot.store.add_creator("dev", time.time() - 60)
    bot.api.reels.append(reel(2))
    for _ in range(2):
        bot.store.put("feed_checked", 0)
        bot.feed()
        drain(bot)
    assert bot.api.sent == [] and bot.asked == [("first", daemon.FEED_QUESTION)]
    assert len(list(bot.cfg.notes_dir.glob("2*.md"))) == 1
    log = (bot.cfg.notes_dir / "FEED.md").read_text()
    assert "kept: coding" in log and "FEED00002" in log and "FEED00001" not in log


def test_off_topic_is_skipped_without_watching(bot, monkeypatch):
    feed_bot(bot, monkeypatch, [reel(3)], keep=False)
    bot.store.add_creator("dev", time.time() - 60)
    bot.feed()
    drain(bot)
    assert bot.asked == [] and bot.api.sent == [] and not list(bot.cfg.notes_dir.glob("2*.md"))
    assert "skipped: cooking" in (bot.cfg.notes_dir / "FEED.md").read_text()


def test_daily_cap_and_reels_already_sent_by_the_owner(bot, monkeypatch):
    bot.cfg.feed_daily = 2
    feed_bot(bot, monkeypatch, [reel(n) for n in range(4, 9)])
    bot.store.add_creator("dev", time.time() - 60)
    bot.api.dm(media.reel_url(reel(4)["permalink"]))             # the owner sent this one already
    drain(bot)
    bot.feed()
    kinds = [r["kind"] for r in bot.store.db.execute("SELECT kind FROM jobs")]
    assert kinds == ["reel", "feed", "feed"]


def test_a_question_after_a_creator_reel_is_about_the_owners_reel(bot, monkeypatch):
    feed_bot(bot, monkeypatch, [])
    bot.api.dm(LINK)
    drain(bot)
    bot.api.reels.append(reel(9))
    bot.store.add_creator("dev", time.time() - 60)
    bot.feed()
    bot.api.dm("is it free?")
    drain(bot)
    assert bot.api.sent[-1] == "more:is it free?"
