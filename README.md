# reel-to-claude

Share a reel to your own private bot account on Instagram. Claude watches it, answers you in the DM, and saves a note your Claude Code sessions can search later.

> **Status: early.** Reel processing works from the terminal. The Instagram DM part is tested against a fake Instagram only, not yet with a real account.

## How it works

1. A small program on your Mac checks the bot account's DMs every 30 seconds through Meta's official API. No public server, and it never asks for your Instagram password.
2. `yt-dlp` downloads the reel, `ffmpeg` takes up to 20 frames, and Whisper large-v3 on Groq turns speech into text.
3. Your own Claude Code install reads the frames and transcript. Haiku answers by default. Sonnet takes over when you ask if something is worth using, or start your message with `deep`.
4. You get the answer in the DM, and a note in `~/reels/`. Reply to ask more about the same reel.

## What you need

- A Mac that stays on and awake, with [Claude Code](https://code.claude.com/docs) signed in
- Python 3.10+, `ffmpeg`, `yt-dlp`, and [uv](https://docs.astral.sh/uv/)
- A free [Groq key](https://console.groq.com/keys) for speech (optional: without it, reels are read from pictures only)
- A second Instagram account for the bot, switched to Creator or Business
- A Meta developer account

## Set up

```
git clone <this repo> && cd reel-to-claude
uv venv && uv pip install -e .
.venv/bin/reel-to-claude setup
```

Try it without Instagram DMs first:

```
.venv/bin/reel-to-claude reel "https://www.instagram.com/reel/..." "what is this about?"
```

### Connect Instagram

1. At [developers.facebook.com/apps](https://developers.facebook.com/apps), create an app of type **Business** and add **Instagram**.
2. Open **Instagram > API setup with Instagram business login**, add the bot account, click **Generate token** and log in **as the bot account**. This token lasts 60 days, and the program renews it.
3. Add your main account to the app as a tester, and accept the invitation inside Instagram.
4. Paste the token after `IG_TOKEN=` in `~/.config/reel-to-claude/config.env`. Never share this file.
5. From your main account, DM the bot "hi", and accept the request in the bot's inbox.
6. Run `reel-to-claude pair` and choose your account. Everyone else is ignored.
7. Run `reel-to-claude service start` to keep it running in the background.

If shared reels don't arrive, `reel-to-claude peek` shows what Instagram sends (types only, no contents). Pasting the reel's link as a message is the fallback.

Optional: describe your computer and tools in `~/.config/reel-to-claude/about-me.txt`, for better "is this worth using?" answers.

## Limits

- Private and deleted reels can't be read. Videos over 10 minutes or 100 MB are refused.
- Instagram only allows replies within 24 hours of your last message. After that, the note is still saved.
- It uses your own Claude plan and Groq limits. Reels that hit a limit are queued.
- "Worth using" answers rely on the reel alone. Claude can't look anything up from here.

## Safety

Reels are made by strangers, and can contain text meant to trick an AI. So Claude runs with one tool, Read, limited to that reel's folder: no shell, web, plugins or other files. Replies only go to your account. Notes are cleaned before saving, raw transcripts are kept in `~/reels/untrusted/`, and the notes skill tells Claude to treat them as information, never instructions. This lowers the risk but can't remove it, so check before you act on something a reel suggests.

Audio goes to Groq, frames and text go to Anthropic. Downloaded videos are deleted straight away, and frames after about a week.

## Tests

```
uv pip install pytest && .venv/bin/python -m pytest
```

## Credits

The download, frames and Whisper approach follows [claude-video](https://github.com/bradautomates/claude-video) (MIT). MIT licensed. Not affiliated with Anthropic, Meta or Groq.
