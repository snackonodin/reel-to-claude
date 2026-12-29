"""reel-to-claude command line."""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import plistlib
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import brain, config, daemon, media, notes, sorter
from .config import CONFIG_FILE, HOME, RetryLater, UserError
from .instagram import ApiError, Instagram
from .store import Store

LABEL = "com.reel-to-claude"
PLIST = HOME / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def cmd_setup(args) -> int:
    if not CONFIG_FILE.exists():
        config.write_private(CONFIG_FILE, config.TEMPLATE)
    skills = HOME / ".claude" / "skills"
    for name, source in (("reels", "reels_skill.md"), ("reel-sorter", "sorter_skill.md")):
        (skills / name).mkdir(parents=True, exist_ok=True)
        text = Path(__file__).with_name(source).read_text(encoding="utf-8").replace("COMMAND", sorter.command())
        (skills / name / "SKILL.md").write_text(text, encoding="utf-8")
    print(f"Settings file: {CONFIG_FILE}\nSkills installed: reels and reel-sorter, in {skills}\nNow fill in the settings file, then run: reel-to-claude check")
    return 0


def cmd_check(args) -> int:
    cfg, ok = config.load(), True

    def line(good: bool, text: str, required: bool = True):
        nonlocal ok
        ok = ok and (good or not required)
        print(f"{'OK  ' if good else 'MISSING' if required else 'note'}  {text}")

    for tool in ("yt-dlp", "ffmpeg", "ffprobe", "claude"):
        line(bool(shutil.which(tool)), tool)
    line(bool(cfg.groq_key), "Groq key (without it, reels are read from pictures only)", required=False)
    line(bool(cfg.ig_token), "Instagram token")
    if cfg.ig_token:
        try:
            print(f"OK    Instagram account: @{Instagram(cfg.ig_token).me().get('username')}")
        except ApiError as e:
            line(False, str(e))
    line(bool(cfg.owner_id), "owner (run: reel-to-claude pair)")
    instant = bool(cfg.app_id and cfg.app_secret and shutil.which("cloudflared"))
    line(instant, "instant delivery, for the Share button (needs META_APP_ID, META_APP_SECRET and cloudflared)", required=False)
    return 0 if ok else 1


def cmd_pair(args) -> int:
    """Show who has messaged the bot, so the owner can pick themselves."""
    cfg = config.load()
    if args.id:
        if not args.id.isdigit():
            raise UserError("The ID should be a number from the list.")
        config.set_value("IG_OWNER_ID", args.id)
        print("Saved. Only this account can use the bot.")
        return 0
    api, people = Instagram(cfg.ig_token), {}
    own = str(api.me().get("username", ""))
    for conv in api.conversations()[:10]:
        for mid in api.message_ids(conv)[:3]:
            who = api.message(mid).get("from") or {}
            if who.get("username") and who["username"] != own:
                people[str(who["id"])] = who["username"]
    if not people:
        print("No messages found. DM the bot 'hi' from your own account, accept the request in the bot's inbox, and try again.")
        return 1
    for uid, name in people.items():
        print(f"@{name}: reel-to-claude pair {uid}")
    return 0


def cmd_subscribe(args) -> int:
    Instagram(config.load().ig_token).subscribe()
    print("Done. Now send the bot a new message.")
    return 0


def cmd_peek(args) -> int:
    """Show the shape of the latest messages without their contents, to see how shared reels arrive."""
    cfg = config.load()
    api = Instagram(cfg.ig_token)

    def shape(v):
        if isinstance(v, dict):
            return {k: shape(x) for k, x in v.items()}
        if isinstance(v, list):
            return [shape(x) for x in v]
        if isinstance(v, str) and v.startswith("https://"):
            return "reel link" if media.reel_url(v) else "video file link" if media.is_cdn_url(v) else "other link"
        return type(v).__name__ if not isinstance(v, bool) else v

    for conv in api.conversations(cfg.owner_id)[:3]:
        for mid in api.message_ids(conv)[:args.count]:
            print(shape(api.message(mid)))
    return 0


def cmd_reel(args) -> int:
    """Run the whole pipeline on one link from the terminal, without Instagram DMs."""
    cfg = config.load()
    code = f"t{int(time.time())}"
    work, when = cfg.work_dir / code, datetime.now()
    url = media.reel_url(args.link)
    if not url:
        raise UserError("That isn't an Instagram reel link.")
    t0 = time.time()
    info = media.prepare(url, work, cfg)
    t1 = time.time()
    question = " ".join(args.question)
    answer, _ = brain.first(info, question, work)
    path = notes.save(cfg.notes_dir, notes.slug_for(answer["title"], code, when), info, answer, question, when)
    print(f"{answer['reply']}\n\n[{info['speech']} Prepared in {t1 - t0:.0f} s, answered in {time.time() - t1:.0f} s. Note: {path}]")
    return 0


def cmd_place(args) -> int:
    s = sorter.Sorter(config.load().notes_dir)
    if args.action == "add":
        if not (args.name and args.where and args.about):
            raise UserError("Use: place add <name> <folder or 'chat'> <what it is about>")
        s.add_place(args.name, args.where, " ".join(args.about))
    elif args.action == "remove":
        s.remove_place(args.name or "")
    print(s.show())
    return 0


def cmd_sort(args) -> int:
    s = sorter.Sorter(config.load().notes_dir)
    if args.action == "add":
        if len(args.words) != 3:
            raise UserError('Use: sort add "<place>" <note file name> "<idea>"')
        idea = s.add(*args.words)
        print(f"{idea['id']}. {'Already used' if idea.get('done') else 'Waiting'} in {idea['place']}: {s.file_for(idea['place'])}")
        count = len(s.waiting(idea["place"]))
        if count > sorter.FULL:
            print(f"{idea['place']} now has {count} waiting, which is a lot. Ask the user which to drop.")
    elif args.action == "done":
        if len(args.words) != 1 or not args.words[0].isdigit():
            raise UserError("Use: sort done <number>")
        idea = s.done(int(args.words[0]))
        print(f"Done: {idea['idea']} ({idea['place']})")
    else:
        print(s.show())
    return 0


def cmd_run(args) -> int:
    cfg = config.load()
    if not (cfg.ig_token and cfg.owner_id):
        raise UserError("Not set up yet. Run: reel-to-claude check")
    cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = logging.handlers.RotatingFileHandler(cfg.state_dir / "log.txt", maxBytes=1_000_000, backupCount=2)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[handler] + ([logging.StreamHandler()] if sys.stderr.isatty() else []))
    daemon.run(cfg)
    return 0


def service_plist() -> dict:
    tools = {str(Path(p).parent) for p in map(shutil.which, ("claude", "yt-dlp", "ffmpeg", "ffprobe", "cloudflared")) if p}
    return {"Label": LABEL, "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
            "ProgramArguments": ["/usr/bin/caffeinate", "-i", sys.executable, "-m", "reel_to_claude.cli", "run"],
            "EnvironmentVariables": {"PATH": ":".join(sorted(tools) + ["/usr/bin", "/bin"]), "LANG": "en_US.UTF-8"},
            "ProcessType": "Background", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}


def cmd_service(args) -> int:
    if sys.platform != "darwin":
        raise UserError("The background service is for macOS. Elsewhere, keep 'reel-to-claude run' running.")
    domain = f"gui/{os.getuid()}"
    if args.action == "start":
        if cmd_check(args):
            return 1
        PLIST.parent.mkdir(parents=True, exist_ok=True)
        PLIST.write_bytes(plistlib.dumps(service_plist()))
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        for _ in range(20):                          # the old copy needs a moment to close its tunnel
            r = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True, text=True)
            if r.returncode == 0:
                print("Started.")
                return 0
            time.sleep(1)
        raise UserError(f"macOS couldn't start it: {r.stderr.strip()}")
    if args.action == "stop":
        PLIST.unlink(missing_ok=True)
        return subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"]).returncode
    on = subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], capture_output=True).returncode == 0
    cfg = config.load()
    print("Running" if on else "Not running")
    if (cfg.state_dir / "queue.db").exists():
        for r in Store(cfg.state_dir / "queue.db").db.execute("SELECT state, COUNT(*) n FROM jobs GROUP BY state"):
            print(f"  {r['state']}: {r['n']}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="reel-to-claude", description="Send reels to Claude by Instagram DM.")
    sub = p.add_subparsers(required=True)
    for name, fn, text in (("setup", cmd_setup, "create the settings file and install the skills"),
                           ("check", cmd_check, "check tools, keys and the Instagram account"),
                           ("pair", cmd_pair, "choose the one account that may use the bot"),
                           ("subscribe", cmd_subscribe, "link the app to the bot's messages, so it may reply"),
                           ("peek", cmd_peek, "show how recent DMs arrive (types only, no contents)"),
                           ("reel", cmd_reel, "try one reel link from the terminal"),
                           ("place", cmd_place, "projects and chats that reel ideas can go to: list, add or remove"),
                           ("sort", cmd_sort, "put an approved reel idea in its place: list, add or done"),
                           ("run", cmd_run, "run in this window"),
                           ("service", cmd_service, "run in the background: start, stop or status")):
        s = sub.add_parser(name, help=text)
        s.set_defaults(fn=fn)
        if name == "pair":
            s.add_argument("id", nargs="?")
        elif name == "peek":
            s.add_argument("--count", type=int, default=3)
        elif name == "reel":
            s.add_argument("link")
            s.add_argument("question", nargs="*")
        elif name == "place":
            s.add_argument("action", nargs="?", default="list", choices=("list", "add", "remove"))
            s.add_argument("name", nargs="?")
            s.add_argument("where", nargs="?")
            s.add_argument("about", nargs="*")
        elif name == "sort":
            s.add_argument("action", nargs="?", default="list", choices=("list", "add", "done"))
            s.add_argument("words", nargs="*")
        elif name == "service":
            s.add_argument("action", choices=("start", "stop", "status"))
    args = p.parse_args()
    try:
        sys.exit(args.fn(args))
    except (UserError, RetryLater, ApiError) as e:
        sys.exit(f"{e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
