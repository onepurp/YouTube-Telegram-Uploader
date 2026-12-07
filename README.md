# YouTube → Telegram Uploader

Watches a YouTube channel and posts every new video to your Telegram channel — including big ones.
It uses [Telethon](https://github.com/LonamiWebs/Telethon) (MTProto) to upload files up to ~2 GB
instead of the 50 MB Bot-API limit, and [yt-dlp](https://github.com/yt-dlp/yt-dlp) + `ffmpeg` to download.

## Features

- **Automatic monitoring** – checks every hour by default (configurable).
- **Fast** – parallel upload of file parts, downloading the next video while the current one uploads, one metadata
  request per video, and no idle waiting (details in [Speed](#speed)).
- **Large files** – uploads up to ~2 GB; picks the best H.264/AAC MP4 that fits under the size limit.
- **Plays properly in Telegram** – real duration/resolution, streaming enabled, proper thumbnail.
- **Complete captions** – title, date, duration and link, with HTML-safe escaping. Telegram caps captions
  at 1024 characters, so a long description continues in a reply message instead of being lost or crashing the upload.
- **Never misses, never duplicates** – state is kept in SQLite. Failed videos are retried every cycle up to
  `MAX_ATTEMPTS`; a video is recorded as uploaded *before* any optional follow-up is sent.
- **Smart error handling** – live streams and premieres are postponed, private/members-only videos are skipped
  immediately, and expired cookies pause the run (and optionally ping you) instead of burning retries.
- **Whole channel, in order** – the first run uploads the entire back catalogue, **oldest → newest**, with `[3/120]`
  progress in the log (`UPLOAD_ORDER=newest` reverses it; `INITIAL_BACKFILL=5` posts only the newest 5).
- **Everything, not just the Videos tab** – scans the channel's complete uploads list, so Shorts and past live
  streams are included (`CONTENT=videos` to restrict). That's also what makes the count match the number YouTube shows.
- **Gap-proof** – if the bot was offline and more videos than `SCAN_LIMIT` appeared, the scan widens until it overlaps
  with what it already knows; failed videos are retried even if they've scrolled out of view.
- **No blocked event loop** – downloads run in worker threads, so Telegram connections stay healthy.
- **Graceful shutdown** – Ctrl-C / `SIGTERM` stop downloads cleanly and remove temp files.
- **No secrets in code** – everything is configured via `.env` / environment variables.

## Requirements

- Python 3.10+
- `ffmpeg` (includes `ffprobe`)
- A JavaScript runtime for yt-dlp: **Deno** (recommended) or Node.js ≥ 22. Current yt-dlp needs one to
  download from YouTube reliably.
- A Telegram bot token, and the bot added to your channel as an **administrator** with permission to post.

## Setup

### 1. Install

```bash
# Python packages
pip install -r requirements.txt

# ffmpeg
sudo apt-get update && sudo apt-get install -y ffmpeg      # Debian/Ubuntu
# brew install ffmpeg                                       # macOS
# Windows: https://ffmpeg.org/download.html (add the bin folder to PATH)

# Deno (JS runtime for yt-dlp)
curl -fsSL https://deno.land/install.sh | sh                # or: brew install deno
```

`cryptg` (in `requirements.txt`) is a native encryption helper and is the single biggest upload-speed factor: Telethon's
pure-Python fallback tops out around 12 MB/s per CPU core, `cryptg` removes that ceiling. If it fails to install on your
platform, delete that line from `requirements.txt` — the bot still works, just slower (it warns at startup).

### 2. Get your Telegram credentials

1. **API ID / API hash** – log in at [my.telegram.org](https://my.telegram.org) → *API development tools* → create an app.
2. **Bot token** – talk to [@BotFather](https://t.me/BotFather) and create a bot.
3. **Channel ID** – add the bot to your channel as an admin, forward a channel message to
   [@userinfobot](https://t.me/userinfobot), and note the ID (a negative number like `-1001234567890`).
   A public channel's `@username` also works.

### 3. Configure

```bash
cp .env.example .env
# then edit .env
```

| Variable | Default | Meaning |
|---|---|---|
| `API_ID`, `API_HASH` | – | Telegram app credentials (required) |
| `TELEGRAM_BOT_TOKEN` | – | Bot token (required) |
| `TELEGRAM_CHANNEL_ID` | – | Target channel ID or `@username` (required) |
| `YOUTUBE_CHANNEL_URL` | – | Channel to watch (required). A specific tab (`…/shorts`) or playlist URL is used as-is |
| `CONTENT` | `all` | `all` (videos + Shorts + live streams), `videos`, `shorts` or `streams` |
| `DATA_DIR` | folder of `bot.py` | Where state, session, logs, downloads and cookies live |
| `CHECK_INTERVAL_MINUTES` | `60` | Time between checks |
| `DELAY_BETWEEN_UPLOADS_SECONDS` | `2` | Pause between two uploads (Telegram flood-waits are handled automatically) |
| `UPLOAD_PARALLELISM` | `8` | File parts sent at once to Telegram (`1` = Telethon's standard uploader) |
| `PREFETCH` | `1` | Videos downloaded ahead while one uploads (`0` = one at a time). Disk holds up to `PREFETCH + 1` videos |
| `DOWNLOAD_THREADS` | `8` | Parallel fragment downloads inside yt-dlp |
| `MAX_HEIGHT` | `1080` | Highest resolution to download |
| `MAX_FILE_MB` | `1950` | Largest file to upload |
| `INITIAL_BACKFILL` | `all` | First run only: `all`, or the newest N existing videos to post |
| `UPLOAD_ORDER` | `oldest` | `oldest` (chronological) or `newest` first |
| `MAX_ATTEMPTS` | `5` | Failed attempts before a video is given up on |
| `SCAN_LIMIT` | `30` | How many recent videos to inspect on each check |
| `ADMIN_CHAT_ID` | – | Your user ID – get a message when a video is abandoned or cookies expire (start a chat with the bot first) |
| `JS_RUNTIME` | auto | Force `deno`, `node`, `bun` or `quickjs` |

### 4. YouTube cookies (recommended)

YouTube often blocks anonymous requests from servers ("Sign in to confirm you're not a bot").

1. Install a cookie-export extension such as **Get cookies.txt LOCALLY** (Chrome/Edge).
2. Log in to YouTube and export the cookies in Netscape format. Tip from the yt-dlp project: do this in a private/incognito
   window (log in, open `https://www.youtube.com/robots.txt`, export, then close the window) so YouTube doesn't rotate them
   afterwards. Consider using a secondary Google account.
3. Save the file as `youtube_cookies.txt` inside `DATA_DIR` (next to `bot.py` by default).

Cookies expire every few weeks or months. When they do, the bot logs an error and (if `ADMIN_CHAT_ID` is set) messages you.

### 5. Run

```bash
python bot.py
```

The bot logs in with your bot token (no interactive prompt), creates `bot.session`, and starts checking.
Logs go to the console and to `bot.log` (rotated automatically).

## Running 24/7

**systemd** (`/etc/systemd/system/yt2tg.service`):

```ini
[Unit]
Description=YouTube to Telegram uploader
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/yt2tg
ExecStart=/opt/yt2tg/.venv/bin/python bot.py
Restart=always
RestartSec=15
User=yt2tg

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now yt2tg
journalctl -u yt2tg -f
```

**Docker**:

```bash
cp .env.example .env            # fill it in
mkdir -p data && cp youtube_cookies.txt data/
docker compose up -d --build
docker compose logs -f
```

Everything persistent lives in `./data`. Rebuild now and then (`docker compose build --no-cache`) to pick up a newer
yt-dlp — see below.

## How it works

1. **Scan** – lists the newest `SCAN_LIMIT` entries of the channel's uploads playlist (fast, metadata only). The first run — and any run after you change `CONTENT`/the URL, or upgrade from a version that only read the Videos tab — lists *everything* once; later runs widen automatically if every scanned video is new.
2. **Filter** – anything not already uploaded/skipped/abandoned is a candidate. Retries come first, then the queue in `UPLOAD_ORDER` (oldest → newest by default, following the channel's own order).
3. **Download** (stage 1) – a single yt-dlp pass reads the metadata, postpones live streams and premieres, and downloads the best H.264 + AAC MP4 up to `MAX_HEIGHT` that fits under `MAX_FILE_MB`, merged with ffmpeg. Then `ffprobe` reads the real duration/size and a Telegram-sized thumbnail is built.
4. **Upload** (stage 2) – sends the file as a streamable video with its caption, using several parts in flight at once; retries network errors and honours flood-waits. **While this runs, stage 1 is already working on the next video(s)** — uploads still happen strictly in order.
5. **Record & clean up** – marks the video as uploaded, posts any description continuation, deletes the temp files.
6. **Sleep** until the next check.

## Speed

Where the time went before, and what changed:

| Bottleneck | Before | Now |
|---|---|---|
| Telegram encryption | pure Python, ~12 MB/s per core at best | `cryptg`, hundreds of MB/s (measured: ~70× faster) |
| Upload round trips | one 128–512 KB part, wait for the answer, repeat → speed capped at *part size ÷ ping* whatever your bandwidth (≈ 2–6 MB/s at 20–60 ms) | 8 parts of 512 KB in flight at once (`UPLOAD_PARALLELISM`) |
| Download and upload took turns | `download → upload → download → upload …` | the next video downloads while the current one uploads (`PREFETCH`) → total time approaches `max(download, upload)` instead of their sum |
| Two YouTube requests per video | metadata, then the download re-did the same work | one request |
| Fixed pauses | 30 s after every video (1 hour per 120 videos) | 2 s |

The log shows the real numbers for your machine, e.g. `Downloaded 84 MB in 6.2s (13.5 MB/s)` and
`Uploaded 84 MB in 4.1s (20.5 MB/s)`. Whichever is slower is your bottleneck. Tuning:

- **Upload is slower than download** (usual): the link to Telegram is the limit. Try `UPLOAD_PARALLELISM=16`; if you see
  flood-wait warnings, go back down. Lower `MAX_HEIGHT` (e.g. 720) to send smaller files.
- **Download is slower**: raise `PREFETCH` to 2–3 if you have the disk space (it keeps `PREFETCH + 1` videos on disk), and
  keep yt-dlp up to date.
- **Gains are limited by your server's bandwidth** — no software change can upload faster than the network allows. A VPS in
  the same region as the Telegram data centre it connects to (Europe/Amsterdam or Miami for most channels) helps.

## "The channel has 62 videos but the bot only found 59"

YouTube's channel count includes **Shorts and past live streams**, which are not on the *Videos* tab. Older versions of this
bot only read that tab; the current one reads the full uploads list. To see exactly what the bot sees and what is still
waiting:

```bash
python bot.py --scan
```

It prints the totals for videos / Shorts / live streams and lists every video that hasn't been handled yet. The first
time the new version starts, it does one complete rescan and uploads anything that was never handled — you don't need
to reset anything. Still short? Private, unlisted, deleted and members-only videos are never in YouTube's public
uploads list.

## "It only uploaded a few videos" / "No new videos"

That means the first run was limited (an older version defaulted to `INITIAL_BACKFILL=5`, or you set a number). The
videos it didn't post were recorded as *skipped*. Check with:

```bash
python bot.py --status
```

Then pick one:

- **Keep what's already in the channel and add the rest:** `python bot.py --requeue-skipped`, then start the bot normally.
  The older videos are posted *after* the ones already there, so the channel won't be in chronological order.
- **Redo everything in perfect order:** delete the already-posted videos in Telegram, stop the bot, delete `state.db`
  (and `uploaded_videos.txt` if it exists), make sure `INITIAL_BACKFILL` is unset or `all`, and start the bot again.

## Upgrading from the older scripts

- Delete `one_code.py`, `one_code_v2.py` and `one_code_final.py`; `bot.py` replaces them all.
- Put your settings in `.env` (the variable names match the old constants). Don't paste secrets into the code.
- Your existing `uploaded_videos.txt` is imported into `state.db` automatically on first start, so nothing is re-uploaded.
  An existing `bot.session` and `youtube_cookies.txt` in the same folder are reused.

## Keep yt-dlp fresh

YouTube changes often and old yt-dlp versions stop working. If downloads start failing:

```bash
pip install -U "yt-dlp[default]"
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Missing required program(s): ffmpeg, ffprobe` | Install ffmpeg (step 1) |
| Log says *No usable JavaScript runtime found* / formats missing | Install Deno (or Node ≥ 22); update yt-dlp |
| *Sign in to confirm you're not a bot* | Refresh `youtube_cookies.txt` (step 4) |
| `Cannot access the Telegram channel…` | Wrong ID, or the bot isn't an admin of the channel |
| A video keeps failing | See `last_error` in `state.db`: `sqlite3 state.db "select id,status,attempts,last_error from videos where status in ('failed','abandoned')"` |
| Channel count doesn't match what the bot found | `python bot.py --scan` (see above) |
| Only a few videos were uploaded / "No new videos" | See the section above (`--status`, `--requeue-skipped`) |
| Want to re-upload a video | `sqlite3 state.db "delete from videos where id='VIDEO_ID'"` |
| Slow uploads | Check the `MB/s` lines in the log and the [Speed](#speed) section; make sure `cryptg` is installed (the bot warns at startup if not) |

## Development

```bash
python -m unittest -v test_bot
```

The tests run offline (network and Telegram are mocked).

## Security

Never commit `.env`, `*.session`, `youtube_cookies.txt` or `state.db` (the provided `.gitignore` covers them).
A bot token or `.session` file gives full control of the bot/account — if one leaks, revoke it immediately
(`/revoke` in @BotFather).

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
