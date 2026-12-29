# reel-to-claude

Send a reel to your own private bot account on Instagram. Claude watches it, answers you in the DM, and saves a note your Claude Code sessions can search later.

> **Status: early.** Working on a real account since December 2026, both with Instagram's Share button and with pasted links.

## How it works

1. A small program on your Mac checks the bot account's DMs every 30 seconds through Meta's official API. It never asks for your Instagram password.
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

1. At [developers.facebook.com/apps](https://developers.facebook.com/apps), create an app with the use case **Manage messaging & content on Instagram**.
2. Open that use case, then **API setup with Unified login**. Create a business portfolio when it asks. It doesn't need verifying for your own account.
3. Under **Generate access tokens**, click **Add account** and invite the bot account as an **Instagram Tester**. As the bot, accept it at [Apps and websites](https://www.instagram.com/accounts/manage_access/) > **Tester invitations**. The bot account must be public.
4. Under **Configure your app**, create the configuration. In **Facebook Login for Business > Configurations**, edit it to keep only `instagram_basic` and `instagram_manage_messages` (add `instagram_manage_insights` for reels from creators you choose).
5. Click **Generate token** and paste it after `IG_TOKEN=` in `~/.config/reel-to-claude/config.env`. It's shown once and never expires, so never share this file.
6. Run `reel-to-claude subscribe`. We needed this before Instagram allowed replies.
7. From your main account, DM the bot "hi". Run `reel-to-claude pair` and choose your account. Everyone else is ignored.
8. Run `reel-to-claude service start` to keep it running in the background, then send a reel's link.

If a message doesn't get through, `reel-to-claude peek` shows what Instagram sends (types only, no contents).

### Use the Share button (instant delivery)

Instagram hides the link of a shared reel when DMs are read the normal way, and only includes it in webhooks. To receive those:

1. Install [cloudflared](https://github.com/cloudflare/cloudflared/releases). The program uses it to open a free tunnel, with no Cloudflare account, and points Meta at it.
2. In the Meta app, open **App settings > Basic**. Copy the App ID and App secret into `META_APP_ID=` and `META_APP_SECRET=` in the settings file.
3. Add a privacy policy link there, then publish the app on the **Publish** page. Meta only sends webhooks to published apps. The bot still answers only you.
4. Restart: `reel-to-claude service start`.

If the tunnel is down, the bot keeps checking DMs every 30 seconds, and pasted links still work.

### Reels from creators you choose

DM the bot `add @name`, `remove @name` or `list`. Every 3 hours it checks those creators for new reels, keeps only the ones about your topics, and saves notes without messaging you. A cheap Haiku check reads the transcript first, so off-topic reels are never watched. Set the topics with `FEED_TOPICS=` (default: programming, AI coding tools and UGC) and the daily maximum with `FEED_DAILY=` (default 5). Every reel checked is listed in `~/reels/FEED.md`.

This uses Meta's business discovery, so it only works for public business or creator accounts, and needs `instagram_manage_insights` in the configuration from step 4. Instagram doesn't let apps read who an account follows, which is why creators are added by DM.

### Sort ideas into your projects

Notes only help if the right session sees them. The `reel-sorter` skill, installed by `setup`, takes the ideas you approve and puts each one where it belongs, as a short message.

```
reel-to-claude place add "My app" ~/projects/my-app "Android app in Kotlin"
reel-to-claude place add "Video channel" chat "claude.ai project for Shorts"
reel-to-claude sort add "My app" 2026-12-30-some-reel-64.md "Retry the upload when ..."
reel-to-claude sort            # what is waiting, and where
reel-to-claude sort done 3     # used or dropped
```

- **A project folder** gets them in Claude Code's own memory for that folder (`~/.claude/projects/.../memory/`), so new sessions there see one line saying ideas are waiting. Nothing is added to your repository.
- **A claude.ai project or chat** gets a file in `~/reels/reports/`. Sync or upload that folder so the chat can read it.

Optional: describe your computer and tools in `~/.config/reel-to-claude/about-me.txt`, for better "is this worth using?" answers.

## Limits

- Private and deleted reels can't be read. Videos over 10 minutes or 100 MB are refused.
- Instagram only allows replies within 24 hours of your last message. After that, the note is still saved.
- It uses your own Claude plan and Groq limits. Reels that hit a limit are queued.
- "Worth using" answers rely on the reel alone. Claude can't look anything up from here.

## Safety

Reels are made by strangers, and can contain text meant to trick an AI. So Claude runs with one tool, Read, limited to that reel's folder: no shell, web, plugins or other files. Replies only go to your account. Instant delivery accepts only requests signed by Meta with your app's secret, and exposes nothing else on your computer. Notes are cleaned before saving, raw transcripts are kept in `~/reels/untrusted/`, and the notes skill tells Claude to treat them as information, never instructions. This lowers the risk but can't remove it, so check before you act on something a reel suggests.

Audio goes to Groq, frames and text go to Anthropic. Downloaded videos are deleted straight away, and frames after about a week.

## Tests

```
uv pip install pytest && .venv/bin/python -m pytest
```

## Credits

The download, frames and Whisper approach follows [claude-video](https://github.com/bradautomates/claude-video) (MIT). MIT licensed. Not affiliated with Anthropic, Meta or Groq.
