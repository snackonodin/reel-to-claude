"""Get a reel onto disk and turn it into still frames and a transcript."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .config import RetryLater, UserError

MAX_BYTES = 100_000_000
MAX_FRAMES = 20
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3"
CDN_SUFFIXES = (".cdninstagram.com", ".fbcdn.net")
CDN_HOSTS = ("lookaside.fbsbx.com",)
BAD_REEL = "I couldn't download that reel. It may be private, deleted or blocked. Check the link, or try another reel."


def reel_url(text: str) -> str | None:
    """First Instagram reel or post link in the text, rebuilt from its shortcode. None if there is none."""
    for raw in re.findall(r"https://[^\s<>\"']+", text or ""):
        try:
            u = urllib.parse.urlsplit(raw)
            port = u.port
        except ValueError:
            continue
        if u.hostname not in ("instagram.com", "www.instagram.com") or u.username or port:
            continue
        m = re.match(r"^/(?:[A-Za-z0-9_.]+/)?(reel|reels|p)/([A-Za-z0-9_-]{5,40})(?:/|$)", u.path)
        if m:
            return f"https://www.instagram.com/{'p' if m[1] == 'p' else 'reel'}/{m[2]}/"
    return None


def is_cdn_url(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname or ""
        return (u.scheme == "https" and not u.username and u.port in (None, 443)
                and (host in CDN_HOSTS or host.endswith(CDN_SUFFIXES)))
    except ValueError:
        return False


def run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Run without a shell; on timeout kill the whole process group."""
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, errors="replace", start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise RetryLater(f"{cmd[0]} timed out", time.time() + 120) from None
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


class _CdnOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_cdn_url(newurl):
            raise UserError(BAD_REEL)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_cdn(url: str, dest: Path) -> dict:
    opener = urllib.request.build_opener(_CdnOnly)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r, open(dest, "wb") as f:
            total = 0
            while chunk := r.read(1 << 16):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise UserError("That video is too big for me (over 100 MB).")
                f.write(chunk)
    except urllib.error.HTTPError:
        raise UserError(BAD_REEL) from None        # signed links expire, so retrying the same one is pointless
    except (urllib.error.URLError, OSError):
        raise RetryLater("video download failed", time.time() + 120) from None
    return {}


def _download_page(url: str, dest: Path, max_seconds: int) -> dict:
    r = run(["yt-dlp", "--ignore-config", "--no-plugin-dirs", "--use-extractors", "Instagram", "--no-playlist",
             "--max-filesize", str(MAX_BYTES), "--match-filters", f"duration<=?{max_seconds}",
             "--socket-timeout", "20", "--retries", "2", "-f", "bv*[height<=1280]+ba/b[height<=1280]/bv*+ba/b",
             "--merge-output-format", "mp4", "--no-simulate", "--dump-json", "--no-progress",
             "-o", str(dest).replace("%", "%%"), "--", url], timeout=240)
    if not dest.exists():
        err = r.stderr.lower()
        if any(s in err for s in ("timed out", "resolve", "connection", "unreachable", "429", "rate-limit")):
            raise RetryLater("Instagram download failed", time.time() + 300)
        if "does not pass filter" in (r.stdout + r.stderr).lower():
            raise UserError(f"That video is too long for me (limit {max_seconds // 60} minutes).")
        raise UserError(BAD_REEL)
    try:
        info = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        info = {}
    return {"caption": info.get("description") or "", "creator": info.get("channel") or info.get("uploader") or ""}


def probe(video: Path) -> tuple[float, bool]:
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(video)], 30)
    try:
        d = json.loads(r.stdout)
        kinds = {s.get("codec_type") for s in d.get("streams", [])}
        if "video" not in kinds:
            raise ValueError
        return float(d["format"]["duration"]), "audio" in kinds
    except (ValueError, KeyError):
        raise UserError("I got that post, but it isn't a video I can read.") from None


def frames(video: Path, out: Path, duration: float) -> list[tuple[str, float]]:
    """Evenly spaced stills: one per second for short reels, at most MAX_FRAMES."""
    n = max(3, min(MAX_FRAMES, int(duration)))
    result = []
    for i in range(n):
        t = duration * (i + 0.5) / n
        name = f"frame_{i + 1:02d}.jpg"
        r = run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                 "-vf", "scale='min(720,iw)':-2", "-q:v", "4", str(out / name)], 60)
        if r.returncode == 0 and (out / name).exists():
            result.append((name, t))
    if not result:
        raise UserError("I downloaded that reel but couldn't read its pictures.")
    return result


def transcribe(video: Path, tmp: Path, key: str) -> tuple[str, str]:
    """Return (timestamped transcript, language). Empty text means no speech was found."""
    audio = tmp / "audio.mp3"
    r = run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video), "-vn", "-ar", "16000", "-ac", "1",
             "-b:a", "64k", str(audio)], 120)
    if r.returncode or not audio.exists():
        return "", ""
    boundary = uuid.uuid4().hex
    body = b""
    for k, v in (("model", GROQ_MODEL), ("response_format", "verbose_json"), ("temperature", "0")):
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.mp3"\r\n'
             "Content-Type: audio/mpeg\r\n\r\n").encode() + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(GROQ_URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "reel-to-claude/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                wait = float(e.headers.get("Retry-After") or 600)
            except ValueError:
                wait = 600
            raise RetryLater("Groq limit reached", time.time() + wait + 5,
                             "The speech-to-text limit is used up for now. I've queued your reel.") from None
        if e.code in (401, 403):
            raise UserError("The Groq key was refused, so I can't hear reels. Check GROQ_API_KEY on the Mac.") from None
        raise RetryLater(f"Groq error {e.code}", time.time() + 300) from None
    except (urllib.error.URLError, OSError, ValueError):
        raise RetryLater("Groq unreachable", time.time() + 120) from None
    return format_segments(data)


def format_segments(data: dict) -> tuple[str, str]:
    """Drop segments Whisper itself doubts: on music and silence it tends to invent words."""
    lines = []
    for s in data.get("segments") or []:
        text = (s.get("text") or "").strip()
        if text and not (s.get("no_speech_prob", 0) > 0.6 and s.get("avg_logprob", 0) < -0.7):
            lines.append(f"[{int(s['start']) // 60:02d}:{int(s['start']) % 60:02d}] {text}")
    return "\n".join(lines), (data.get("language") or "") if lines else ""


def prepare(url: str, work: Path, cfg) -> dict:
    """Download `url`, fill `work` with frames, and return what we know. The video itself is not kept."""
    tmp = cfg.state_dir / "tmp" / work.name
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, mode=0o700)
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        video = tmp / "video.mp4"
        page = reel_url(url)
        if page:
            info = _download_page(page, video, cfg.max_seconds)
        elif is_cdn_url(url):
            info = _download_cdn(url, video)
        else:
            raise UserError("I can only read Instagram reel links.")
        duration, has_audio = probe(video)
        if duration > cfg.max_seconds:
            raise UserError(f"That video is too long for me (limit {cfg.max_seconds // 60} minutes).")
        shots = frames(video, work, duration)
        transcript, language, speech = "", "", "The reel has no sound."
        if has_audio and not cfg.groq_key:
            speech = "Sound was not transcribed: no Groq key is set."
        elif has_audio:
            transcript, language = transcribe(video, tmp, cfg.groq_key)
            speech = "Transcribed." if transcript else "There is sound, but no clear speech was found."
        return {"url": page or "", "duration": round(duration), "frames": shots, "transcript": transcript,
                "language": language, "speech": speech, "caption": info.get("caption", "")[:3000],
                "creator": info.get("creator", "")[:80]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
