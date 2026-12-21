import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

import pytest

from reel_to_claude import daemon, webhook
from test_bot import LINK, OWNER, bot, drain  # noqa: F401

SECRET = "s3cret"


def event(text="", sender=OWNER, ts=None, mid="w1", **message):
    return {"object": "instagram", "entry": [{"id": "999", "messaging": [{
        "sender": {"id": sender}, "recipient": {"id": "999"}, "timestamp": int((ts or time.time()) * 1000),
        "message": {"mid": mid, **({"text": text} if text else {}), **message}}]}]}


def reel(link=LINK):
    return [{"type": "ig_reel", "payload": {"reel_video_id": "1", "title": "cool https://evil.com", "url": link}}]


def post(port, body, secret=SECRET):
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", data=raw, headers={"X-Hub-Signature-256": sig})
    try:
        return urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.fixture
def live(bot):  # noqa: F811
    bot.receiver = webhook.Receiver(SECRET)
    bot.tunnel = type("T", (), {"ready": True})()
    yield bot
    bot.receiver.server.shutdown()


def go(b):
    b.intake()
    while b.work():
        b.intake()


def test_reel_from_share_button(live):
    assert post(live.receiver.port, event(attachments=reel())) == 200
    go(live)
    assert live.api.sent == [daemon.ACK, "answer:"]


def test_forged_and_broken_requests_refused(live):
    assert post(live.receiver.port, event(attachments=reel()), secret="wrong") == 403
    assert not webhook.signed(b"x", "", "")
    for junk in ([], {"entry": 5}, {"entry": [{"messaging": [{"message": {"mid": "x"}}]}]}, {"entry": [None]}):
        assert post(live.receiver.port, junk) == 200
    go(live)
    assert live.api.sent == []


def test_verification_needs_the_token(live):
    base = f"http://127.0.0.1:{live.receiver.port}/?hub.mode=subscribe&hub.challenge=42&hub.verify_token="
    assert urllib.request.urlopen(base + live.receiver.verify).read() == b"42"
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(base + "guess")


def test_stranger_and_echo_ignored(live):
    post(live.receiver.port, event(attachments=reel(), sender="666"))
    post(live.receiver.port, event(attachments=reel(), is_echo=True, mid="w2"))
    go(live)
    assert live.api.sent == []


def test_poll_does_not_repeat_what_the_webhook_delivered(live):
    ts = time.time() - 120
    post(live.receiver.port, event(attachments=reel(), ts=ts))
    go(live)
    live.api.dm("", age=120, is_unsupported=True)     # same message, other ID, no link
    drain(live)
    assert live.api.sent == [daemon.ACK, "answer:"]


def test_poll_gives_the_webhook_a_head_start_then_steps_in(live):
    live.api.dm("", is_unsupported=True)
    drain(live)
    assert live.api.sent == []
    live.api.msgs.clear()
    live.api.dm("", age=90, is_unsupported=True)
    drain(live)
    assert live.api.sent == [daemon.UNSUPPORTED]


def test_question_during_download_joins_the_reel(live, monkeypatch):
    from reel_to_claude import media
    from test_bot import INFO

    def slow(url, work, cfg):
        post(live.receiver.port, event("is it free?", mid="w9"))
        return dict(INFO)
    monkeypatch.setattr(media, "prepare", slow)
    post(live.receiver.port, event(attachments=reel()))
    go(live)
    assert live.asked == [("first", "is it free?")]


def test_tunnel_registers_and_hides_secret(monkeypatch):
    calls = []

    def refuse(url, data, timeout):
        calls.append((url, data))
        import io
        raise urllib.error.HTTPError(url, 400, "", {}, io.BytesIO(json.dumps({"error": {"message": f"bad {SECRET}"}}).encode()))
    monkeypatch.setattr(webhook.time, "sleep", lambda s: None)
    monkeypatch.setattr(webhook.urllib.request, "urlopen", refuse)
    r = type("R", (), {"verify": "v", "port": 1})()
    with pytest.raises(RuntimeError) as e:
        webhook.Tunnel(r, "123", SECRET).register("https://a.trycloudflare.com")
    assert SECRET not in str(e.value) and SECRET not in calls[0][0]
