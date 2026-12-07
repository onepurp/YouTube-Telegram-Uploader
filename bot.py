#!/usr/bin/env python3
"""
YouTube -> Telegram uploader
============================

Watches a YouTube channel (or playlist) and posts every new video to a Telegram
channel, including videos larger than the 50 MB Bot-API limit (up to ~2 GB via
Telethon / MTProto).

All settings come from environment variables or a `.env` file - see
`.env.example`. No secrets live in this file.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv is optional; plain environment variables still work
    pass

import yt_dlp
from telethon import TelegramClient, errors, helpers
from telethon.tl import custom, functions
from telethon.tl import types as tl_types
from telethon.tl.types import DocumentAttributeVideo
from yt_dlp.utils import DownloadCancelled, YoutubeDLError

log = logging.getLogger("uploader")

# Telegram limits (measured in UTF-16 code units, which is what Telegram counts)
CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096
FOLLOWUP_CHUNK = 3500  # description continuation messages, safely below the limit
MIN_DESCRIPTION_IN_CAPTION = 40


# =============================================================================
# Configuration
# =============================================================================
class ConfigError(Exception):
    pass


def _get(name: str, default: Any = None, cast=str, required: bool = False) -> Any:
    raw = os.getenv(name, "").strip()
    if not raw:
        if required:
            raise ConfigError(f"Missing required setting {name} (see .env.example)")
        return default
    try:
        return cast(raw)
    except ValueError:
        raise ConfigError(f"Invalid value for {name}: {raw!r}") from None


def _int_or_username(raw: str):
    """Channel IDs are ints like -1001234567890; public channels may be '@name'."""
    try:
        return int(raw)
    except ValueError:
        return raw


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    channel: Any  # int or "@username"
    youtube_url: str
    data_dir: Path
    check_interval: int  # seconds
    delay_between_uploads: int  # seconds
    max_height: int
    max_file_bytes: int
    max_attempts: int
    initial_backfill: Optional[int]  # None = upload the entire back catalogue
    oldest_first: bool
    content: str  # all | videos | shorts | streams
    upload_parallelism: int  # file parts in flight at once (1 = Telethon's stock uploader)
    prefetch: int  # videos downloaded ahead while the previous one uploads
    download_threads: int  # parallel fragment downloads inside yt-dlp
    scan_limit: int
    admin_chat_id: Optional[int]
    js_runtime: Optional[str]

    @classmethod
    def from_env(cls) -> "Config":
        backfill_raw = str(_get("INITIAL_BACKFILL", "all")).lower()
        try:
            backfill = None if backfill_raw == "all" else int(backfill_raw)
        except ValueError:
            raise ConfigError("INITIAL_BACKFILL must be a number or 'all'") from None

        content = str(_get("CONTENT", "all")).lower()
        if content not in CONTENT_PREFIX:
            raise ConfigError(f"CONTENT must be one of: {', '.join(CONTENT_PREFIX)}")

        return cls(
            api_id=_get("API_ID", cast=int, required=True),
            api_hash=_get("API_HASH", required=True),
            bot_token=_get("TELEGRAM_BOT_TOKEN", required=True),
            channel=_get("TELEGRAM_CHANNEL_ID", cast=_int_or_username, required=True),
            youtube_url=_get("YOUTUBE_CHANNEL_URL", required=True),
            data_dir=Path(_get("DATA_DIR", str(Path(__file__).resolve().parent))).expanduser().resolve(),
            check_interval=_get("CHECK_INTERVAL_MINUTES", 60, int) * 60,
            delay_between_uploads=max(0, _get("DELAY_BETWEEN_UPLOADS_SECONDS", 2, int)),
            max_height=_get("MAX_HEIGHT", 1080, int),
            max_file_bytes=_get("MAX_FILE_MB", 1950, int) * 1024 * 1024,
            max_attempts=_get("MAX_ATTEMPTS", 5, int),
            initial_backfill=backfill,
            oldest_first=_get("UPLOAD_ORDER", "oldest").lower() != "newest",
            content=content,
            upload_parallelism=max(1, _get("UPLOAD_PARALLELISM", 8, int)),
            prefetch=max(0, _get("PREFETCH", 1, int)),
            download_threads=max(1, _get("DOWNLOAD_THREADS", 8, int)),
            scan_limit=_get("SCAN_LIMIT", 30, int),
            admin_chat_id=_get("ADMIN_CHAT_ID", None, int),
            js_runtime=_get("JS_RUNTIME", None, str),
        )


# =============================================================================
# Pure helpers (no I/O - easy to test)
# =============================================================================
def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def fit_len(text: str, limit: int) -> int:
    """Largest prefix length (in chars) whose UTF-16 size is <= limit."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return i
    return len(text)


def split_text(text: str, limit: int) -> tuple[str, str]:
    """Split `text` into (head, tail) with head <= `limit` UTF-16 units,
    preferring to break on a newline, then on a space."""
    fit = fit_len(text, limit)
    if fit >= len(text):
        return text, ""
    # fit+1: a whitespace char right at the cut point is a perfectly clean break
    cut = text.rfind("\n", 0, fit + 1)
    if cut < fit * 0.6:
        cut = text.rfind(" ", 0, fit + 1)
    if cut <= 0:
        cut = fit
    return text[:cut].rstrip(), text[cut:].lstrip()


def chunk_text(text: str, limit: int) -> list[str]:
    chunks = []
    while text:
        head, text = split_text(text, limit)
        if not head:  # safety: never loop forever
            head, text = text[:limit], text[limit:]
        chunks.append(head)
    return chunks


def format_duration(seconds: Any) -> str:
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_date(yyyymmdd: Optional[str]) -> str:
    if not yyyymmdd:
        return ""
    try:
        return datetime.strptime(yyyymmdd, "%Y%m%d").strftime("%B %d, %Y").replace(" 0", " ")
    except ValueError:
        return yyyymmdd


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def build_caption(info: dict) -> tuple[str, list[str]]:
    """Return (caption_html, followup_messages_html).

    Telegram captions are capped at 1024 characters, but YouTube descriptions
    are often far longer. We fill the caption as far as it goes and send the
    rest of the description as reply messages, so nothing is lost.
    """
    title = " ".join((info.get("title") or "Untitled").split())[:200]
    url = info.get("webpage_url") or f"https://www.youtube.com/watch?v={info.get('id', '')}"
    meta = " · ".join(
        part
        for part in (
            f"📅 {format_date(info.get('upload_date'))}" if info.get("upload_date") else "",
            f"⏱ {format_duration(info.get('duration'))}" if info.get("duration") else "",
        )
        if part
    )
    footer = "\n".join(part for part in (meta, f"🔗 {url}") if part)
    description = (info.get("description") or "").strip()

    # two "\n\n" separators (4 chars) + one "…" + a little slack
    budget = CAPTION_LIMIT - utf16_len(title) - utf16_len(footer) - 4 - 1 - 2

    head, tail = "", description
    if description and budget >= MIN_DESCRIPTION_IN_CAPTION:
        head, tail = split_text(description, budget)
        if tail:
            head += "…"

    parts = [f"<b>{_esc(title)}</b>"]
    if head:
        parts.append(_esc(head))
    parts.append(_esc(footer))
    caption = "\n\n".join(parts)

    followups: list[str] = []
    if tail:
        followups = [_esc(c) for c in chunk_text(tail, FOLLOWUP_CHUNK)]
        followups[0] = ("… " if head else "<b>Description</b>\n\n") + followups[0]
    return caption, followups


# Every channel has hidden "uploads" playlists: the channel ID with its "UC" prefix
# swapped. Unlike the Videos *tab* they are complete and in strict chronological order.
#   UU   = everything (videos + Shorts + past live streams)  <- matches the count YouTube shows
#   UULF = long-form videos only   UUSH = Shorts only   UULV = live streams only
CONTENT_PREFIX = {"all": "UU", "videos": "UULF", "shorts": "UUSH", "streams": "UULV"}
_EXPLICIT_SOURCE = re.compile(
    r"/(videos|shorts|streams|live|playlists|podcasts|releases)/?$|/playlist\?|[?&]list="
)
_CHANNEL_ID = re.compile(r"^UC[\w-]{22}$")
_CHANNEL_ID_IN_URL = re.compile(r"/channel/(UC[\w-]{22})")


def is_explicit_source(url: str) -> bool:
    """True if the user already pointed at one tab or playlist (use it as-is)."""
    url = url.strip()
    if "list=" in url or "/playlist?" in url:
        return True
    return bool(_EXPLICIT_SOURCE.search(url.split("?")[0].rstrip("/")))


def channel_id_from_url(url: str) -> Optional[str]:
    m = _CHANNEL_ID_IN_URL.search(url)
    return m.group(1) if m else None


def uploads_playlist_url(channel_id: str, content: str = "all") -> str:
    if not _CHANNEL_ID.match(channel_id):
        raise ValueError(f"Not a channel ID: {channel_id!r}")
    return f"https://www.youtube.com/playlist?list={CONTENT_PREFIX[content]}{channel_id[2:]}"


def flatten_entries(info: Optional[dict]) -> list[dict]:
    """Flatten (possibly nested) playlist entries into a flat list of videos."""
    out: list[dict] = []
    for entry in (info or {}).get("entries") or []:
        if not entry:
            continue
        if entry.get("_type") == "playlist" or "entries" in entry:
            out.extend(flatten_entries(entry))
        elif entry.get("id"):
            out.append(entry)
    return out


class Deferred(Exception):
    """Not available *yet* (live stream, premiere). Retry later, don't count it."""


class AuthRequired(Exception):
    """YouTube wants a sign-in / bot check. Usually means stale cookies."""


class PermanentFailure(Exception):
    """Will never succeed (private, members-only, too large...)."""


class TransientFailure(Exception):
    """Might work next time; counts towards MAX_ATTEMPTS."""


def classify_error(message: str) -> str:
    m = message.lower()
    if "confirm your age" in m or "age-restricted" in m:
        return "retry"
    if any(s in m for s in ("not a bot", "sign in to confirm", "use --cookies")):
        return "auth"
    if any(s in m for s in ("premieres in", "live event will begin", "this live event")):
        return "defer"
    if any(
        s in m
        for s in (
            "private video",
            "members-only",
            "members only",
            "join this channel",
            "video unavailable",
            "has been removed",
            "no longer available",
        )
    ):
        return "permanent"
    return "retry"


def translate_ytdlp_error(exc: Exception) -> Exception:
    kind = classify_error(str(exc))
    cls = {
        "auth": AuthRequired,
        "defer": Deferred,
        "permanent": PermanentFailure,
    }.get(kind, TransientFailure)
    return cls(str(exc))


# =============================================================================
# State (SQLite) - replaces uploaded_videos.txt, keeps retry counters
# =============================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id          TEXT PRIMARY KEY,
    status      TEXT NOT NULL,           -- uploaded | skipped | failed | abandoned
    title       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    message_id  INTEGER,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""
DONE_STATUSES = ("uploaded", "skipped", "abandoned")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, db_path: Path, legacy_txt: Optional[Path] = None):
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.db.commit()
        if not self.initialized and legacy_txt and legacy_txt.exists():
            self._import_legacy(legacy_txt)

    def _import_legacy(self, path: Path) -> None:
        ids = [line.strip() for line in path.read_text().splitlines() if line.strip()]
        if not ids:
            return
        self.db.executemany(
            "INSERT OR IGNORE INTO videos(id, status, updated_at) VALUES (?, 'uploaded', ?)",
            [(i, _now()) for i in ids],
        )
        self.db.commit()
        self.set_initialized()
        log.info("Imported %d video IDs from %s", len(ids), path.name)

    @property
    def initialized(self) -> bool:
        row = self.db.execute("SELECT value FROM meta WHERE key='initialized'").fetchone()
        return bool(row)

    def get_meta(self, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))
        self.db.commit()

    def set_initialized(self) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('initialized', '1')")
        self.db.commit()

    def done_ids(self) -> set[str]:
        marks = ",".join("?" * len(DONE_STATUSES))
        rows = self.db.execute(f"SELECT id FROM videos WHERE status IN ({marks})", DONE_STATUSES)
        return {r[0] for r in rows}

    def mark_uploaded(self, vid: str, title: str, message_id: Optional[int]) -> None:
        self.db.execute(
            "INSERT INTO videos(id, status, title, message_id, updated_at) VALUES (?, 'uploaded', ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status='uploaded', title=excluded.title, "
            "message_id=excluded.message_id, last_error=NULL, updated_at=excluded.updated_at",
            (vid, title, message_id, _now()),
        )
        self.db.commit()

    def mark_skipped(self, entries: list[dict]) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO videos(id, status, title, updated_at) VALUES (?, 'skipped', ?, ?)",
            [(e["id"], e.get("title"), _now()) for e in entries],
        )
        self.db.commit()

    def record_failure(
        self, vid: str, title: str, error: str, max_attempts: int, permanent: bool = False
    ) -> bool:
        """Record a failed attempt. Returns True if the video is now abandoned."""
        row = self.db.execute("SELECT attempts FROM videos WHERE id=?", (vid,)).fetchone()
        attempts = (row[0] if row else 0) + 1
        abandoned = permanent or attempts >= max_attempts
        self.db.execute(
            "INSERT INTO videos(id, status, title, attempts, last_error, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status=excluded.status, title=excluded.title, "
            "attempts=excluded.attempts, last_error=excluded.last_error, updated_at=excluded.updated_at",
            (vid, "abandoned" if abandoned else "failed", title, attempts, error[:500], _now()),
        )
        self.db.commit()
        return abandoned

    def failed_entries(self) -> list[dict]:
        """Videos that failed but may still be retried (oldest failure first)."""
        rows = self.db.execute(
            "SELECT id, title FROM videos WHERE status='failed' ORDER BY updated_at"
        )
        return [{"id": r[0], "title": r[1]} for r in rows]

    def requeue_skipped(self) -> int:
        """Forget which videos were skipped on the first run so they get uploaded."""
        cur = self.db.execute("DELETE FROM videos WHERE status='skipped'")
        self.db.commit()
        return cur.rowcount

    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) FROM videos GROUP BY status")
        return {status: n for status, n in rows}

    def recent_uploads(self, n: int = 5) -> list[tuple[str, str]]:
        rows = self.db.execute(
            "SELECT id, COALESCE(title, '') FROM videos WHERE status='uploaded' "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?", (n,)
        )
        return list(rows)

    def close(self) -> None:
        self.db.close()


# =============================================================================
# Media helpers (blocking - always called through asyncio.to_thread)
# =============================================================================
def probe_video(path: Path) -> tuple[int, int, int]:
    """Return (duration_seconds, width, height) using ffprobe; zeros on failure."""
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout
        data = json.loads(out)
        stream = data["streams"][0]
        return int(float(data["format"]["duration"])), int(stream["width"]), int(stream["height"])
    except Exception as exc:  # noqa: BLE001 - metadata is best-effort
        log.warning("ffprobe failed for %s: %s", path.name, exc)
        return 0, 0, 0


def make_thumbnail(src: Path, dst: Path) -> Optional[Path]:
    """Telegram wants a JPEG thumbnail, max 320px per side and ~200 KB."""
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
                "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
                "-frames:v", "1", "-q:v", "5", str(dst),
            ],
            check=True, timeout=60,
        )
        return dst if dst.exists() else None
    except Exception as exc:  # noqa: BLE001
        log.warning("Thumbnail generation failed: %s", exc)
        return None


# Network problems that are worth retrying
NETWORK_ERRORS = (
    ConnectionError, OSError, asyncio.TimeoutError, errors.ServerError, errors.TimedOutError,
)
UPLOAD_PART_SIZE = 512 * 1024  # the largest part Telegram accepts -> fewest round trips
BIG_FILE_BYTES = 10 * 1024 * 1024  # above this Telegram wants SaveBigFilePart


def _read_part(path: Path, offset: int, size: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


def _md5_file(path: Path):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest


async def _send_part(client, request, index: int) -> None:
    for attempt in range(1, 6):
        try:
            if not await client(request):
                raise RuntimeError(f"Telegram rejected upload part {index}")
            return
        except errors.FloodWaitError as exc:
            await asyncio.sleep(exc.seconds + 1)
        except NETWORK_ERRORS:
            if attempt == 5:
                raise
            await asyncio.sleep(min(2 ** attempt, 15))
    raise TransientFailure(f"Upload part {index} kept hitting flood waits")


async def fast_upload(client, path: Path, parallelism: int = 8, progress=None):
    """Upload a file with many parts in flight at once and return a handle for send_file().

    Telethon's own uploader sends one part, waits for Telegram's answer, then sends the
    next - so its speed is capped at (part size / round-trip time), whatever your
    bandwidth, and it uses small 128-256 KB parts for files under 750 MB. Here several
    512 KB parts travel over the same connection at the same time.
    """
    size = path.stat().st_size
    if size == 0:
        raise ValueError("cannot upload an empty file")
    parts = -(-size // UPLOAD_PART_SIZE)
    is_big = size > BIG_FILE_BYTES
    file_id = helpers.generate_random_long()
    md5 = None if is_big else await asyncio.to_thread(_md5_file, path)
    progress_state = {"next": 0, "sent": 0}

    async def worker() -> None:
        while True:
            index = progress_state["next"]
            if index >= parts:
                return
            progress_state["next"] = index + 1
            data = await asyncio.to_thread(
                _read_part, path, index * UPLOAD_PART_SIZE, UPLOAD_PART_SIZE
            )
            if is_big:
                request = functions.upload.SaveBigFilePartRequest(file_id, index, parts, data)
            else:
                request = functions.upload.SaveFilePartRequest(file_id, index, data)
            await _send_part(client, request, index)
            progress_state["sent"] += len(data)
            if progress:
                progress(progress_state["sent"], size)

    workers = [asyncio.create_task(worker()) for _ in range(max(1, min(parallelism, parts)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise

    if is_big:
        return tl_types.InputFileBig(file_id, parts, path.name)
    return custom.InputSizedFile(file_id, parts, path.name, md5=md5, size=size)


class _YDLLogger:
    """Route yt-dlp's output into our logger (quiet unless something is wrong)."""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        log.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        log.error("yt-dlp: %s", msg)


def _node_is_recent_enough() -> bool:
    """yt-dlp's YouTube solver needs Node >= 22 (distro packages are often older)."""
    try:
        out = subprocess.run(
            ["node", "--version"], capture_output=True, text=True, timeout=10
        ).stdout
        return int(out.strip().lstrip("v").split(".")[0]) >= 22
    except Exception:  # noqa: BLE001
        return False


def detect_js_runtime() -> Optional[str]:
    """yt-dlp needs an external JS runtime for YouTube. Deno is its default;
    if only another one is installed we have to enable it explicitly."""
    if shutil.which("deno"):
        return "deno"
    if shutil.which("node") and _node_is_recent_enough():
        return "node"
    if shutil.which("bun"):
        return "bun"
    if shutil.which("qjs"):
        return "quickjs"
    return None


# =============================================================================
# The uploader
# =============================================================================
@dataclass
class Prepared:
    """A video that has been downloaded and is waiting to be uploaded (or has failed)."""

    entry: dict
    vid: str
    title: str
    info: Optional[dict] = None
    path: Optional[Path] = None
    meta: tuple = (0, 0, 0)
    thumb: Optional[Path] = None
    error: Optional[BaseException] = None


class Uploader:
    def __init__(self, cfg: Config, with_telegram: bool = True):
        self.cfg = cfg
        self.downloads = cfg.data_dir / "downloads"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.cookies = cfg.data_dir / "youtube_cookies.txt"
        self.state = State(cfg.data_dir / "state.db", cfg.data_dir / "uploaded_videos.txt")
        self._channel_id: Optional[str] = None
        self.js_runtime = cfg.js_runtime or detect_js_runtime()
        self.client = (
            TelegramClient(
                str(cfg.data_dir / "bot"),
                cfg.api_id,
                cfg.api_hash,
                connection_retries=10,
                retry_delay=5,
                flood_sleep_threshold=120,
                receive_updates=False,  # we only send; don't process incoming updates
            )
            if with_telegram
            else None
        )
        self.entity: Any = None
        self.abort = threading.Event()  # tells yt-dlp to stop on shutdown
        self._stop_downloads = threading.Event()  # ... or when a cycle ends early
        self._last_auth_alert = 0.0

    # ---- yt-dlp ----------------------------------------------------------
    def _ydl_opts(self, **extra: Any) -> dict:
        opts: dict[str, Any] = {
            "quiet": True,
            "noprogress": True,
            "logger": _YDLLogger(),
            "progress_hooks": [self._abort_hook],
            "retries": 10,
            "fragment_retries": 10,
            "socket_timeout": 30,
        }
        if self.cookies.exists():
            opts["cookiefile"] = str(self.cookies)
        if self.js_runtime:
            opts["js_runtimes"] = {self.js_runtime: {}}
        opts.update(extra)
        return opts

    def _abort_hook(self, _status: dict) -> None:
        if self.abort.is_set() or self._stop_downloads.is_set():
            raise DownloadCancelled("download cancelled")

    def _format_selector(self) -> str:
        """Prefer H.264 + AAC in MP4 (plays everywhere in Telegram), cap the
        resolution and keep the video stream below the Telegram size limit."""
        cap_mb = int(self.cfg.max_file_bytes / 1024 / 1024 * 0.92)  # leave room for audio
        h = f"[height<={self.cfg.max_height}]"
        size = f"[filesize<?{cap_mb}M][filesize_approx<?{cap_mb}M]"
        return (
            f"bv*{h}{size}[vcodec^=avc1]+ba[ext=m4a]"
            f"/b{h}{size}[ext=mp4]"
            f"/bv*{h}{size}+ba"
            f"/b{h}{size}"
            f"/wv*+wa/w"
        )

    def _lookup_channel_id(self, url: str) -> str:
        """Resolve @handle / custom URLs to the UC... channel ID (one extra request)."""
        opts = self._ydl_opts(extract_flat="in_playlist", skip_download=True, playlistend=1)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url.split("?")[0].rstrip("/"), download=False)
        except DownloadCancelled:
            raise
        except YoutubeDLError as exc:
            raise translate_ytdlp_error(exc) from exc
        candidates = [(info or {}).get("channel_id")] + [
            e.get("channel_id") for e in flatten_entries(info)
        ]
        for cid in candidates:
            if cid and _CHANNEL_ID.match(cid):
                return cid
        raise TransientFailure(f"Could not determine the channel ID for {url}")

    def scan_source_url(self, content: Optional[str] = None) -> str:
        """URL to list: the user's own tab/playlist, or the channel's uploads playlist."""
        url = self.cfg.youtube_url.strip()
        if is_explicit_source(url):
            return url
        if not self._channel_id:
            self._channel_id = channel_id_from_url(url) or self._lookup_channel_id(url)
            log.info("Channel ID: %s", self._channel_id)
        return uploads_playlist_url(self._channel_id, content or self.cfg.content)

    def scan_channel(self, limit: Optional[int], content: Optional[str] = None) -> list[dict]:
        """Flat, fast listing of the channel's uploads, newest first."""
        extra: dict[str, Any] = {"extract_flat": "in_playlist", "skip_download": True}
        if limit:
            extra["playlistend"] = limit
        try:
            source = self.scan_source_url(content)
            with yt_dlp.YoutubeDL(self._ydl_opts(**extra)) as ydl:
                info = ydl.extract_info(source, download=False)
        except DownloadCancelled:
            raise
        except YoutubeDLError as exc:
            raise translate_ytdlp_error(exc) from exc
        seen, out = set(), []
        for entry in flatten_entries(info):
            if entry["id"] not in seen:
                seen.add(entry["id"])
                out.append(entry)
        return out

    def _video_url(self, vid: str) -> str:
        return f"https://www.youtube.com/watch?v={vid}"

    def acquire(self, vid: str) -> tuple[dict, Path]:
        """Extract metadata ONCE, refuse live streams, then download - in a single pass.

        (Extracting twice - once for metadata, once for the download - costs several
        seconds per video: every extraction contacts YouTube and runs its JS challenge.)
        """
        opts = self._ydl_opts(
            format=self._format_selector(),
            outtmpl=str(self.downloads / f"{vid}.%(ext)s"),
            merge_output_format="mp4",
            writethumbnail=True,
            postprocessors=[{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
            concurrent_fragment_downloads=self.cfg.download_threads,
        )
        url = self._video_url(vid)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise TransientFailure("yt-dlp returned no information for this video")
                if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                    raise Deferred(f"live_status={info.get('live_status')}")
                try:
                    result = ydl.process_ie_result(info, download=True)
                except (KeyError, TypeError, AttributeError) as exc:
                    log.warning("Re-using extracted info failed (%r); extracting again", exc)
                    result = ydl.extract_info(url, download=True)
        except DownloadCancelled:
            raise
        except YoutubeDLError as exc:
            raise translate_ytdlp_error(exc) from exc

        path: Optional[Path] = None
        for item in (result or info).get("requested_downloads") or []:
            if item.get("filepath"):
                path = Path(item["filepath"])
        if not path or not path.exists():
            path = self.downloads / f"{vid}.mp4"
        if not path.exists():
            raise TransientFailure("yt-dlp finished but no output file was found")
        if path.stat().st_size > self.cfg.max_file_bytes:
            mb = path.stat().st_size / 1024 / 1024
            raise PermanentFailure(
                f"Video is {mb:.0f} MB, above the {self.cfg.max_file_bytes / 1024 / 1024:.0f} MB limit"
            )
        return info, path

    def _find_thumbnail_source(self, vid: str) -> Optional[Path]:
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            candidate = self.downloads / f"{vid}{ext}"
            if candidate.exists():
                return candidate
        return None

    def _cleanup(self, vid: str) -> None:
        for p in self.downloads.iterdir():
            if p.name.startswith(vid + "."):
                try:
                    p.unlink()
                except OSError as exc:
                    log.warning("Could not delete %s: %s", p, exc)

    def _prepare_media(self, vid: str, path: Path) -> tuple[tuple[int, int, int], Optional[Path]]:
        meta = probe_video(path)
        thumb_src = self._find_thumbnail_source(vid) or path
        thumb = make_thumbnail(thumb_src, self.downloads / f"{vid}.thumb.jpg")
        return meta, thumb

    # ---- Telegram --------------------------------------------------------
    async def _send_video(
        self, path: Path, caption: str, info: dict, meta: tuple[int, int, int], thumb: Optional[Path]
    ) -> int:
        duration, width, height = meta
        duration = duration or int(info.get("duration") or 0)
        width = width or int(info.get("width") or 0)
        height = height or int(info.get("height") or 0)
        size_mb = path.stat().st_size / 1024 / 1024

        last_pct = {"v": -10}

        def progress(sent: int, total: int) -> None:
            pct = int(sent * 100 / total) if total else 0
            if pct >= last_pct["v"] + 10:
                last_pct["v"] = pct - pct % 10
                log.info("  upload %d%%", pct)

        started = time.monotonic()
        parallel = self.cfg.upload_parallelism > 1
        handle: Any = None  # result of the parallel upload; reused if only send_file has to be retried
        message = None
        for attempt in range(1, 4):
            try:
                if parallel and handle is None:
                    try:
                        handle = await fast_upload(
                            self.client, path, self.cfg.upload_parallelism, progress
                        )
                    except errors.FloodWaitError:
                        raise
                    except NETWORK_ERRORS:
                        raise
                    except Exception as exc:  # noqa: BLE001 - never lose a video to an optimisation
                        log.warning("Parallel upload failed (%s); using the standard uploader", exc)
                        parallel = False
                message = await self.client.send_file(
                    self.entity,
                    handle if handle is not None else str(path),
                    caption=caption,
                    parse_mode="html",
                    thumb=str(thumb) if thumb else None,
                    supports_streaming=True,
                    attributes=[
                        DocumentAttributeVideo(
                            duration=duration, w=width, h=height, supports_streaming=True
                        )
                    ],
                    progress_callback=progress if handle is None else None,
                )
                break
            except errors.FloodWaitError as exc:
                log.warning("Flood wait: sleeping %ss", exc.seconds)
                await asyncio.sleep(exc.seconds + 1)
            except NETWORK_ERRORS as exc:
                if attempt == 3:
                    raise
                wait = 15 * attempt
                log.warning("Upload attempt %d failed (%s); retrying in %ds", attempt, exc, wait)
                await asyncio.sleep(wait)
        if message is None:
            raise TransientFailure("Upload did not complete")

        elapsed = max(time.monotonic() - started, 0.001)
        log.info("Uploaded %.0f MB in %.1fs (%.1f MB/s)", size_mb, elapsed, size_mb / elapsed)
        return message.id

    async def _send_followups(self, message_id: int, followups: list[str]) -> None:
        for i, text in enumerate(followups):
            try:
                if i:
                    await asyncio.sleep(1)  # be gentle with Telegram's rate limits
                await self.client.send_message(
                    self.entity, text, parse_mode="html", reply_to=message_id, link_preview=False
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not send description continuation: %s", exc)
                return

    async def notify_admin(self, text: str) -> None:
        if not self.cfg.admin_chat_id:
            return
        try:
            await self.client.send_message(self.cfg.admin_chat_id, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not notify admin: %s", exc)

    async def _alert_auth(self, detail: str) -> None:
        log.error(
            "YouTube asked for authentication. Refresh youtube_cookies.txt "
            "(see README). Details: %s", detail[:300],
        )
        now = asyncio.get_running_loop().time()
        if now - self._last_auth_alert > 6 * 3600:
            self._last_auth_alert = now
            await self.notify_admin(
                "⚠️ YouTube is asking for a sign-in. Please refresh youtube_cookies.txt."
            )

    # ---- Core flow ---------------------------------------------------------
    async def prepare(self, entry: dict, label: str = "") -> Prepared:
        """Stage 1: download + probe + thumbnail. Never raises for ordinary failures -
        they are stored in `.error` and handled in order by `publish`."""
        vid = entry["id"]
        title = entry.get("title") or vid
        prepared = Prepared(entry=entry, vid=vid, title=title)
        log.info("Downloading %s%s (%s)", label, title, vid)
        started = time.monotonic()
        try:
            info, path = await asyncio.to_thread(self.acquire, vid)
            prepared.info, prepared.path = info, path
            prepared.title = info.get("title") or title
            mb = path.stat().st_size / 1024 / 1024
            elapsed = max(time.monotonic() - started, 0.001)
            log.info("Downloaded %.0f MB in %.1fs (%.1f MB/s)", mb, elapsed, mb / elapsed)
            prepared.meta, prepared.thumb = await asyncio.to_thread(self._prepare_media, vid, path)
        except (asyncio.CancelledError, DownloadCancelled):
            self._cleanup(vid)
            raise
        except Exception as exc:  # noqa: BLE001
            prepared.error = exc
        return prepared

    async def publish(self, prepared: Prepared, label: str = "") -> str:
        """Stage 2: upload to Telegram and record the result.
        Returns: uploaded | failed | abandoned | deferred | auth"""
        vid, title = prepared.vid, prepared.title
        try:
            if prepared.error:
                raise prepared.error
            log.info("Uploading %s%s", label, title)
            caption, followups = build_caption(prepared.info)
            message_id = await self._send_video(
                prepared.path, caption, prepared.info, prepared.meta, prepared.thumb
            )

            # Record success *before* anything optional, so a failure while
            # posting the description continuation can never cause a re-upload.
            self.state.mark_uploaded(vid, title, message_id)
            log.info("SUCCESS: %s", vid)
            if followups:
                await self._send_followups(message_id, followups)
            return "uploaded"

        except Deferred as exc:
            log.info("Not ready yet (%s); will check again next cycle.", exc)
            return "deferred"
        except AuthRequired as exc:
            await self._alert_auth(str(exc))
            return "auth"
        except (PermanentFailure, TransientFailure) as exc:
            permanent = isinstance(exc, PermanentFailure)
            abandoned = self.state.record_failure(
                vid, title, str(exc), self.cfg.max_attempts, permanent=permanent
            )
            if abandoned:
                log.error("GIVING UP on %s: %s", vid, exc)
                await self.notify_admin(f"❌ Gave up on “{title}” ({vid}):\n{str(exc)[:300]}")
                return "abandoned"
            log.error("FAILED %s: %s (will retry next cycle)", vid, exc)
            return "failed"
        except (asyncio.CancelledError, DownloadCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 - never let one video kill the loop
            abandoned = self.state.record_failure(vid, title, repr(exc), self.cfg.max_attempts)
            log.exception("Unexpected error on %s (%s)", vid, "giving up" if abandoned else "will retry")
            return "abandoned" if abandoned else "failed"
        finally:
            self._cleanup(vid)

    async def process(self, entry: dict, label: str = "") -> str:
        """Download and upload one video, one stage after the other."""
        return await self.publish(await self.prepare(entry, label), label)

    async def pick_videos(self) -> Optional[list[dict]]:
        """Return the videos to upload in upload order, or None if the scan failed."""
        first_run = not self.state.initialized
        # Do one complete scan on the first run and whenever the source changed
        # (older versions only looked at the Videos tab, so Shorts/live streams
        # may be missing from the database even though other videos are known).
        catalogue_key = f"{self.cfg.content}|{self.cfg.youtube_url.strip()}"
        full_scan = first_run or self.state.get_meta("catalogue") != catalogue_key
        limit: Optional[int] = None if full_scan else self.cfg.scan_limit
        try:
            while True:
                entries = await asyncio.to_thread(self.scan_channel, limit)
                if full_scan or limit is None or len(entries) < limit:
                    break  # we saw the whole channel
                known = self.state.done_ids()
                if any(e["id"] in known for e in entries):
                    break  # the window overlaps what we already know: nothing was missed
                # Every scanned video is new, so there may be more behind them
                # (e.g. the bot was offline for a while). Look further back.
                limit = limit * 2 if limit < 4000 else None
                log.info("All %d scanned videos are new - widening the scan to find the rest.", len(entries))
        except AuthRequired as exc:
            await self._alert_auth(str(exc))
            return None
        except (Deferred, PermanentFailure, TransientFailure) as exc:
            log.error("Could not list the channel: %s", exc)
            return None

        if first_run and entries:
            keep = entries if self.cfg.initial_backfill is None else entries[: self.cfg.initial_backfill]
            skipped = entries[len(keep):]
            self.state.mark_skipped(skipped)
            self.state.set_initialized()
            log.info(
                "First run: found %d videos. Will upload %s, marked %d older ones as already seen.",
                len(entries), "all of them" if not skipped else len(keep), len(skipped),
            )

        if full_scan and entries:
            self.state.set_meta("catalogue", catalogue_key)

        done = self.state.done_ids()
        new = [e for e in entries if e["id"] not in done]  # channel order = newest first
        if full_scan and not first_run and new:
            log.info("Full catalogue scan: %d video(s) found that were never handled.", len(new))

        # Videos that failed earlier must be retried even when they have scrolled
        # out of the scan window (important during a long back-catalogue upload).
        seen = {e["id"] for e in new}
        retries = [e for e in self.state.failed_entries() if e["id"] not in seen]

        queue = list(reversed(new)) if self.cfg.oldest_first else list(new)
        return retries + queue

    async def run_cycle(self) -> None:
        log.info("Checking channel for new videos (content: %s)", self.cfg.content)
        videos = await self.pick_videos()
        if videos is None:
            return
        if not videos:
            log.info("No new videos.")
            return
        total = len(videos)
        log.info(
            "%d video(s) queued, %s first.  First: %s | Last: %s",
            total, "oldest" if self.cfg.oldest_first else "newest",
            videos[0].get("title") or videos[0]["id"], videos[-1].get("title") or videos[-1]["id"],
        )

        # Pipeline: while video N uploads, video N+1 (.. N+PREFETCH) is already downloading.
        # `slots` bounds how many videos exist on disk at once (uploading + prefetched).
        # Order is preserved: videos are prepared, queued and uploaded strictly in sequence.
        slots = asyncio.Semaphore(self.cfg.prefetch + 1)
        ready: asyncio.Queue = asyncio.Queue()
        stop = asyncio.Event()

        async def producer() -> None:
            for i, entry in enumerate(videos, 1):
                await slots.acquire()
                if stop.is_set():
                    return
                await ready.put((i, await self.prepare(entry, f"[{i}/{total}] ")))

        producer_task = asyncio.create_task(producer())
        try:
            for _ in range(total):
                item = await self._next_ready(ready, producer_task)
                if item is None:
                    break
                i, prepared = item
                outcome = await self.publish(prepared, f"[{i}/{total}] ")
                slots.release()
                if outcome == "auth":
                    log.warning("Stopping this cycle until the cookie problem is fixed.")
                    break
                if outcome in ("uploaded", "failed", "abandoned") and i < total:
                    await asyncio.sleep(self.cfg.delay_between_uploads)
            else:
                log.info("Queue finished.")
        finally:
            # Stop the producer (also aborts a download that is still running),
            # then delete anything downloaded but never uploaded.
            stop.set()
            self._stop_downloads.set()
            slots.release()
            await asyncio.gather(producer_task, return_exceptions=True)
            self._stop_downloads.clear()
            while not ready.empty():
                _, leftover = ready.get_nowait()
                self._cleanup(leftover.vid)

    @staticmethod
    async def _next_ready(ready: asyncio.Queue, producer_task: asyncio.Task):
        """Next prepared video, or None if the producer ended without delivering one."""
        getter = asyncio.ensure_future(ready.get())
        try:
            await asyncio.wait({getter, producer_task}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            getter.cancel()
            raise
        if getter.done():
            return getter.result()
        getter.cancel()
        if not ready.empty():
            return ready.get_nowait()
        if producer_task.done() and producer_task.exception():
            raise producer_task.exception()
        return None

    async def run(self) -> None:
        for leftover in self.downloads.iterdir():  # temp files from an earlier crash
            try:
                leftover.unlink()
            except OSError:
                pass
        await self.client.start(bot_token=self.cfg.bot_token)
        me = await self.client.get_me()
        log.info("Logged in as @%s", me.username)
        try:
            self.entity = await self.client.get_entity(self.cfg.channel)
        except (ValueError, errors.RPCError) as exc:
            raise SystemExit(
                f"Cannot access the Telegram channel {self.cfg.channel!r}: {exc}\n"
                "Make sure the ID is correct and the bot is an administrator of the channel."
            ) from exc
        try:
            perms = await self.client.get_permissions(self.entity, me)
            if not (perms.is_admin or perms.is_creator):
                log.warning("The bot does not look like an admin of the channel - posting may fail.")
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not check bot permissions: %s", exc)

        while True:
            try:
                await self.run_cycle()
            except (asyncio.CancelledError, DownloadCancelled):
                raise
            except Exception:  # noqa: BLE001
                log.exception("Check cycle crashed; will try again next time")
            log.info("Next check in %d minutes.", self.cfg.check_interval // 60)
            await asyncio.sleep(self.cfg.check_interval)

    async def close(self) -> None:
        try:
            await self.client.disconnect()
        finally:
            self.state.close()


# =============================================================================
# Entry point
# =============================================================================
def setup_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    file_handler = RotatingFileHandler(
        data_dir / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, console])
    logging.getLogger("telethon").setLevel(logging.WARNING)


def preflight(cfg: Config) -> None:
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if missing:
        sys.exit(
            f"Missing required program(s): {', '.join(missing)}. "
            "Install ffmpeg (see README) and try again."
        )
    if not (cfg.js_runtime or detect_js_runtime()):
        log.warning(
            "No usable JavaScript runtime found (Deno, or Node >= 22). Current yt-dlp needs one "
            "for YouTube - downloads may fail or miss formats. See README."
        )
    if importlib.util.find_spec("cryptg") is None:
        log.warning(
            "cryptg is not installed: Telegram encryption runs in pure Python (~12 MB/s per core at best). "
            "Run `pip install cryptg` for a massive upload speed-up."
        )
    if not (cfg.data_dir / "youtube_cookies.txt").exists():
        log.warning("No youtube_cookies.txt found - YouTube may block requests from servers.")
    log.info("yt-dlp %s | JS runtime: %s", yt_dlp.version.__version__,
             cfg.js_runtime or detect_js_runtime() or "none")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Upload new YouTube videos to a Telegram channel.")
    ap.add_argument("--status", action="store_true",
                    help="show what has been uploaded/skipped/failed, then exit")
    ap.add_argument("--scan", action="store_true",
                    help="list what the bot sees on the channel (videos / Shorts / live) and what is "
                         "still waiting to be uploaded, then exit")
    ap.add_argument("--requeue-skipped", action="store_true",
                    help="mark videos skipped on the first run as pending so they get uploaded, then exit")
    return ap.parse_args(argv)


def run_maintenance(cfg: Config, args: argparse.Namespace) -> int:
    state = State(cfg.data_dir / "state.db", cfg.data_dir / "uploaded_videos.txt")
    try:
        if args.requeue_skipped:
            n = state.requeue_skipped()
            print(f"{n} skipped video(s) will be uploaded on the next run.")
            if n:
                print("Note: they are posted after the videos already in your channel.")
        counts = state.counts()
        print("State:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty")
        for vid, title in state.recent_uploads():
            print(f"  last uploaded: {vid}  {title}")
    finally:
        state.close()
    return 0


def run_scan_report(cfg: Config) -> int:
    """Diagnostic: compare what YouTube lists with what the database has handled."""
    up = Uploader(cfg, with_telegram=False)

    def grab(content: str):
        try:
            return up.scan_channel(None, content=content)
        except Exception as exc:  # noqa: BLE001 - report, don't crash
            return exc

    try:
        everything = grab("all")
        if isinstance(everything, Exception):
            print(f"Could not list the channel: {everything}", file=sys.stderr)
            return 1
        print(f"Source : {up.scan_source_url('all')}")
        print(f"Total  : {len(everything)} video(s) found")

        kind: dict[str, str] = {}
        if not is_explicit_source(cfg.youtube_url):
            for content, label in (("videos", "video"), ("shorts", "short"), ("streams", "live")):
                part = grab(content)
                if isinstance(part, Exception):
                    print(f"  {content:8}: not available ({str(part)[:80]})")
                    continue
                print(f"  {content:8}: {len(part)}")
                for e in part:
                    kind[e["id"]] = label

        status = dict(up.state.db.execute("SELECT id, status FROM videos"))
        waiting = [e for e in everything if status.get(e["id"]) not in DONE_STATUSES]
        handled = {s: sum(1 for e in everything if status.get(e["id"]) == s) for s in DONE_STATUSES}
        print("Handled: " + ", ".join(f"{s}={n}" for s, n in handled.items()))
        print(f"Waiting: {len(waiting)} (will be uploaded by the bot)")
        for e in list(reversed(waiting))[:50]:
            tag = kind.get(e["id"], "?")
            print(f"  [{tag:5}] {status.get(e['id'], 'new'):6} {e.get('title') or ''}  ({e['id']})")
        if len(waiting) > 50:
            print(f"  ... and {len(waiting) - 50} more")
        print("\nNot included by YouTube's public uploads list: private, unlisted, deleted and "
              "members-only videos.")
    finally:
        up.state.close()
    return 0


async def amain(args: argparse.Namespace) -> int:
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if args.scan:
        return run_scan_report(cfg)
    if args.status or args.requeue_skipped:
        return run_maintenance(cfg, args)
    setup_logging(cfg.data_dir)
    preflight(cfg)

    uploader = Uploader(cfg)
    loop = asyncio.get_running_loop()
    # Parallel part reading + yt-dlp + ffmpeg all use worker threads; the default pool
    # is only cpu_count+4 (5 on a 1-core VPS), which would starve the uploader.
    loop.set_default_executor(ThreadPoolExecutor(max_workers=32, thread_name_prefix="yt2tg"))
    main_task = asyncio.current_task()

    def request_shutdown() -> None:
        log.info("Shutdown requested - finishing up...")
        uploader.abort.set()
        main_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_shutdown)
        except (NotImplementedError, RuntimeError):  # Windows
            pass

    try:
        await uploader.run()
    except asyncio.CancelledError:
        pass
    finally:
        await uploader.close()
        log.info("Stopped.")
    return 0


def main() -> None:
    args = parse_args()
    try:
        sys.exit(asyncio.run(amain(args)))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
