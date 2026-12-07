"""
Offline tests - no network, no real Telegram/YouTube.

    python -m unittest -v test_bot
"""
import asyncio
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ.update(
    API_ID="1",
    API_HASH="hash",
    TELEGRAM_BOT_TOKEN="1:token",
    TELEGRAM_CHANNEL_ID="-1001234567890",
    YOUTUBE_CHANNEL_URL="https://www.youtube.com/@example",
    DATA_DIR=TMP,
)

import bot  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class TextHelpers(unittest.TestCase):
    def test_split_prefers_newline_then_space(self):
        head, tail = bot.split_text("aaa bbb ccc\nddd eee", 15)
        self.assertEqual((head, tail), ("aaa bbb ccc", "ddd eee"))
        # a newline very early in the window is ignored in favour of a later space
        head, tail = bot.split_text("aaa bbb\nccc ddd eee", 12)
        self.assertEqual((head, tail), ("aaa bbb\nccc", "ddd eee"))
        head, tail = bot.split_text("aaaa bbbb cccc", 9)
        self.assertEqual((head, tail), ("aaaa bbbb", "cccc"))

    def test_split_hard_cut_without_spaces(self):
        head, tail = bot.split_text("x" * 50, 20)
        self.assertEqual((len(head), len(tail)), (20, 30))

    def test_split_counts_emoji_as_two_units(self):
        head, _ = bot.split_text("😀" * 20, 10)
        self.assertLessEqual(bot.utf16_len(head), 10)

    def test_chunks_reassemble(self):
        text = " ".join(f"word{i}" for i in range(2000))
        chunks = bot.chunk_text(text, 500)
        self.assertTrue(all(bot.utf16_len(c) <= 500 for c in chunks))
        self.assertEqual(" ".join(chunks).split(), text.split())

    def test_duration_and_date(self):
        self.assertEqual(bot.format_duration(75), "1:15")
        self.assertEqual(bot.format_duration(3725), "1:02:05")
        self.assertEqual(bot.format_duration(None), "0:00")
        self.assertEqual(bot.format_date("20260205"), "February 5, 2026")
        self.assertEqual(bot.format_date("garbage"), "garbage")


class Captions(unittest.TestCase):
    def info(self, **kw):
        base = dict(id="abc123", title="Hello", description="Short.", upload_date="20260102",
                    duration=125, webpage_url="https://www.youtube.com/watch?v=abc123")
        base.update(kw)
        return base

    def assert_valid(self, caption, followups):
        plain_len = bot.utf16_len(caption)  # html tags make this an over-estimate: still must fit
        self.assertLessEqual(plain_len - len("<b></b>"), bot.CAPTION_LIMIT)
        for f in followups:
            self.assertLessEqual(bot.utf16_len(f), bot.MESSAGE_LIMIT)

    def test_short_description_fits_inline(self):
        caption, followups = bot.build_caption(self.info())
        self.assertEqual(followups, [])
        self.assertIn("<b>Hello</b>", caption)
        self.assertIn("Short.", caption)
        self.assertIn("🔗 https://www.youtube.com/watch?v=abc123", caption)
        self.assertIn("2:05", caption)

    def test_long_description_is_split_not_lost(self):
        desc = " ".join(f"w{i}" for i in range(3000))
        caption, followups = bot.build_caption(self.info(description=desc))
        self.assert_valid(caption, followups)
        self.assertTrue(followups)
        self.assertTrue(followups[0].startswith("… "))
        # Every word must appear somewhere
        merged = caption + " " + " ".join(followups)
        for w in ("w0", "w1500", "w2999"):
            self.assertIn(w, merged)

    def test_html_is_escaped(self):
        caption, _ = bot.build_caption(self.info(title="A <b> & C", description="x < y & z"))
        self.assertIn("A &lt;b&gt; &amp; C", caption)
        self.assertIn("x &lt; y &amp; z", caption)

    def test_emoji_heavy_description_still_fits(self):
        caption, followups = bot.build_caption(self.info(description="😀" * 3000))
        self.assert_valid(caption, followups)

    def test_huge_title_and_no_description(self):
        caption, followups = bot.build_caption(self.info(title="T" * 5000, description=None))
        self.assert_valid(caption, followups)
        self.assertEqual(followups, [])

    def test_missing_fields_do_not_crash(self):
        caption, _ = bot.build_caption({"id": "zzz"})
        self.assertIn("Untitled", caption)


class UrlAndEntries(unittest.TestCase):
    def test_explicit_sources_are_used_as_is(self):
        e = bot.is_explicit_source
        self.assertTrue(e("https://www.youtube.com/@x/shorts"))
        self.assertTrue(e("https://www.youtube.com/@x/streams/"))
        self.assertTrue(e("https://www.youtube.com/@x/videos?view=0"))
        self.assertTrue(e("https://www.youtube.com/playlist?list=PL123"))
        self.assertFalse(e("https://www.youtube.com/@x"))
        self.assertFalse(e("https://www.youtube.com/@x?si=abc"))
        self.assertFalse(e("https://www.youtube.com/channel/UC" + "a" * 22))

    def test_uploads_playlist_urls(self):
        cid = "UCX6OQ3DkcsbYNE6H8uQQuVA"
        u = bot.uploads_playlist_url
        self.assertTrue(u(cid).endswith("list=UUX6OQ3DkcsbYNE6H8uQQuVA"))
        self.assertTrue(u(cid, "videos").endswith("list=UULFX6OQ3DkcsbYNE6H8uQQuVA"))
        self.assertTrue(u(cid, "shorts").endswith("list=UUSHX6OQ3DkcsbYNE6H8uQQuVA"))
        self.assertTrue(u(cid, "streams").endswith("list=UULVX6OQ3DkcsbYNE6H8uQQuVA"))
        with self.assertRaises(ValueError):
            u("notachannel")
        self.assertEqual(bot.channel_id_from_url(f"https://www.youtube.com/channel/{cid}"), cid)
        self.assertIsNone(bot.channel_id_from_url("https://www.youtube.com/@x"))

    def test_flatten_nested_entries(self):
        info = {"entries": [
            {"id": "a"},
            {"_type": "playlist", "entries": [{"id": "b"}, None, {"id": "c"}]},
            {"entries": [{"id": "d"}]},
            {"title": "no id"},
        ]}
        self.assertEqual([e["id"] for e in bot.flatten_entries(info)], ["a", "b", "c", "d"])
        self.assertEqual(bot.flatten_entries(None), [])

    def test_classify_error(self):
        c = bot.classify_error
        self.assertEqual(c("ERROR: Sign in to confirm you’re not a bot"), "auth")
        self.assertEqual(c("Sign in to confirm your age"), "retry")
        self.assertEqual(c("Premieres in 3 hours"), "defer")
        self.assertEqual(c("Private video. Sign in if you've been granted access"), "permanent")
        self.assertEqual(c("Join this channel to get access to members-only content"), "permanent")
        self.assertEqual(c("HTTP Error 503"), "retry")


class StateTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_legacy_import_marks_initialized(self):
        txt = self.dir / "uploaded_videos.txt"
        txt.write_text("aaa\nbbb\n\n")
        st = bot.State(self.dir / "s.db", txt)
        self.assertTrue(st.initialized)
        self.assertEqual(st.done_ids(), {"aaa", "bbb"})

    def test_fresh_state_is_not_initialized(self):
        st = bot.State(self.dir / "s.db", self.dir / "missing.txt")
        self.assertFalse(st.initialized)

    def test_failures_then_abandon(self):
        st = bot.State(self.dir / "s.db")
        self.assertFalse(st.record_failure("v", "t", "boom", max_attempts=3))
        self.assertNotIn("v", st.done_ids())  # still retried
        self.assertFalse(st.record_failure("v", "t", "boom", max_attempts=3))
        self.assertTrue(st.record_failure("v", "t", "boom", max_attempts=3))
        self.assertIn("v", st.done_ids())

    def test_permanent_failure_abandons_immediately(self):
        st = bot.State(self.dir / "s.db")
        self.assertTrue(st.record_failure("v", "t", "private", max_attempts=5, permanent=True))

    def test_uploaded_clears_failure(self):
        st = bot.State(self.dir / "s.db")
        st.record_failure("v", "t", "boom", max_attempts=5)
        st.mark_uploaded("v", "t", 42)
        self.assertIn("v", st.done_ids())


class Pipeline(unittest.TestCase):
    """Drive Uploader.process / pick_videos with everything external mocked."""

    def make(self, **env):
        d = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"DATA_DIR": str(d), "UPLOAD_PARALLELISM": "1", **env}):
            up = bot.Uploader(bot.Config.from_env())
        up.entity = "channel"
        up.client = mock.Mock()
        up.client.send_file = mock.AsyncMock(return_value=SimpleNamespace(id=99))
        up.client.send_message = mock.AsyncMock()
        return up

    def fake_acquire(self, up, vid, info):
        def _acquire(_vid):
            p = up.downloads / f"{vid}.mp4"
            p.write_bytes(b"x" * 1000)
            (up.downloads / f"{vid}.webp").write_bytes(b"y")
            return info, p
        return _acquire

    def test_success_marks_uploaded_and_cleans_up(self):
        up = self.make()
        info = dict(id="v1", title="T", description="d " * 2000, duration=10, upload_date="20260101")
        up.acquire = self.fake_acquire(up, "v1", info)
        up._prepare_media = lambda v, p: ((10, 1280, 720), None)
        outcome = run(up.process({"id": "v1", "title": "T"}))
        self.assertEqual(outcome, "uploaded")
        self.assertIn("v1", up.state.done_ids())
        self.assertEqual(list(up.downloads.iterdir()), [])  # temp files removed
        kwargs = up.client.send_file.call_args.kwargs
        self.assertEqual(kwargs["parse_mode"], "html")
        self.assertTrue(kwargs["supports_streaming"])
        self.assertGreaterEqual(up.client.send_message.await_count, 1)  # description continuation
        self.assertEqual(up.client.send_message.call_args.kwargs["reply_to"], 99)

    def test_followup_failure_does_not_cause_reupload(self):
        up = self.make()
        up.acquire = self.fake_acquire(up, "v1", dict(id="v1", title="T", description="d " * 2000))
        up._prepare_media = lambda v, p: ((10, 1, 1), None)
        up.client.send_message = mock.AsyncMock(side_effect=RuntimeError("boom"))
        self.assertEqual(run(up.process({"id": "v1"})), "uploaded")
        self.assertIn("v1", up.state.done_ids())

    def test_retry_then_give_up(self):
        up = self.make(MAX_ATTEMPTS="2")
        up.acquire = mock.Mock(side_effect=bot.TransientFailure("503"))
        self.assertEqual(run(up.process({"id": "v1"})), "failed")
        self.assertNotIn("v1", up.state.done_ids())
        self.assertEqual(run(up.process({"id": "v1"})), "abandoned")
        self.assertIn("v1", up.state.done_ids())

    def test_permanent_failure_gives_up_at_once(self):
        up = self.make()
        up.acquire = mock.Mock(side_effect=bot.PermanentFailure("members-only"))
        self.assertEqual(run(up.process({"id": "v1"})), "abandoned")

    def test_auth_error_does_not_burn_attempts(self):
        up = self.make()
        up.acquire = mock.Mock(side_effect=bot.AuthRequired("not a bot"))
        self.assertEqual(run(up.process({"id": "v1"})), "auth")
        self.assertNotIn("v1", up.state.done_ids())
        row = up.state.db.execute("SELECT * FROM videos WHERE id='v1'").fetchone()
        self.assertIsNone(row)

    def test_live_streams_are_deferred(self):
        up = self.make()
        up.acquire = mock.Mock(side_effect=bot.Deferred("live_status=is_upcoming"))
        self.assertEqual(run(up.process({"id": "v1"})), "deferred")
        self.assertNotIn("v1", up.state.done_ids())

    def test_oversize_video_is_permanent(self):
        up = self.make(MAX_FILE_MB="1")
        def dl(_v):
            p = up.downloads / "v1.mp4"
            p.write_bytes(b"x" * (2 * 1024 * 1024))
            raise bot.PermanentFailure("too big")
        up.acquire = dl
        self.assertEqual(run(up.process({"id": "v1"})), "abandoned")
        self.assertEqual(list(up.downloads.iterdir()), [])  # the big file was still cleaned up

    def test_first_run_backfills_only_latest_n(self):
        up = self.make(INITIAL_BACKFILL="2")
        entries = [{"id": f"v{i}"} for i in range(10, 0, -1)]  # newest first
        up.scan_channel = lambda limit: entries
        picked = run(up.pick_videos())
        self.assertEqual([e["id"] for e in picked], ["v9", "v10"])  # oldest-first order
        self.assertTrue(up.state.initialized)
        self.assertEqual(len(up.state.done_ids()), 8)
        # a later scan with one genuinely new video returns only that one
        up.scan_channel = lambda limit: [{"id": "v11"}] + entries
        for e in picked:
            up.state.mark_uploaded(e["id"], "", 1)
        self.assertEqual([e["id"] for e in run(up.pick_videos())], ["v11"])

    def test_first_run_all(self):
        up = self.make(INITIAL_BACKFILL="all")
        up.scan_channel = lambda limit: [{"id": "b"}, {"id": "a"}]
        self.assertEqual([e["id"] for e in run(up.pick_videos())], ["a", "b"])

    def test_scan_failure_returns_none_and_does_not_initialize(self):
        up = self.make()
        up.scan_channel = mock.Mock(side_effect=bot.TransientFailure("network"))
        self.assertIsNone(run(up.pick_videos()))
        self.assertFalse(up.state.initialized)


def ready(up):
    """An installation that already completed its first full scan."""
    up.state.set_initialized()
    up.state.set_meta("catalogue", f"{up.cfg.content}|{up.cfg.youtube_url.strip()}")


class CatalogueCoverage(unittest.TestCase):
    """The bot must never silently leave part of the channel behind."""

    make = Pipeline.make

    def channel(self, n):  # newest first, like a YouTube channel page
        return [{"id": f"v{i}", "title": f"Video {i}"} for i in range(n, 0, -1)]

    def test_default_is_the_whole_channel(self):
        self.assertIsNone(bot.Config.from_env().initial_backfill)
        self.assertTrue(bot.Config.from_env().oldest_first)

    def test_first_run_uploads_everything_oldest_first(self):
        up = self.make()
        up.scan_channel = lambda limit: self.channel(100)
        ids = [e["id"] for e in run(up.pick_videos())]
        self.assertEqual(len(ids), 100)
        self.assertEqual((ids[0], ids[-1]), ("v1", "v100"))

    def test_newest_first_option(self):
        up = self.make(UPLOAD_ORDER="newest")
        up.scan_channel = lambda limit: self.channel(5)
        self.assertEqual([e["id"] for e in run(up.pick_videos())], ["v5", "v4", "v3", "v2", "v1"])

    def test_scan_widens_when_more_than_window_is_new(self):
        up = self.make(SCAN_LIMIT="3")
        ready(up)
        for v in ("v1", "v2"):
            up.state.mark_uploaded(v, "", 1)
        calls = []

        def scan(limit):
            calls.append(limit)
            return self.channel(10)[:limit] if limit else self.channel(10)

        up.scan_channel = scan
        ids = [e["id"] for e in run(up.pick_videos())]
        self.assertEqual(ids, [f"v{i}" for i in range(3, 11)])  # nothing left behind
        self.assertEqual(calls, [3, 6, 12])

    def test_scan_does_not_widen_when_window_overlaps_known(self):
        up = self.make(SCAN_LIMIT="3")
        ready(up)
        up.state.mark_uploaded("v8", "", 1)
        calls = []
        up.scan_channel = lambda limit: calls.append(limit) or self.channel(10)[:limit]
        self.assertEqual([e["id"] for e in run(up.pick_videos())], ["v9", "v10"])
        self.assertEqual(calls, [3])

    def test_failed_video_outside_window_is_still_retried(self):
        up = self.make(SCAN_LIMIT="3")
        ready(up)
        up.state.record_failure("old1", "Old one", "boom", max_attempts=5)
        up.state.mark_uploaded("v9", "", 1)
        up.scan_channel = lambda limit: self.channel(10)[:3]  # v10 v9 v8
        ids = [e["id"] for e in run(up.pick_videos())]
        self.assertEqual(ids, ["old1", "v8", "v10"])

    def test_requeue_skipped_recovers_a_limited_first_run(self):
        up = self.make(INITIAL_BACKFILL="2")
        up.scan_channel = lambda limit: self.channel(10)
        first = run(up.pick_videos())
        self.assertEqual([e["id"] for e in first], ["v9", "v10"])
        for e in first:
            up.state.mark_uploaded(e["id"], "", 1)
        self.assertEqual(run(up.pick_videos()), [])  # the bug the user hit: "no new videos"
        self.assertEqual(up.state.requeue_skipped(), 8)
        self.assertEqual([e["id"] for e in run(up.pick_videos())], [f"v{i}" for i in range(1, 9)])

    def test_status_and_requeue_cli(self):
        import io
        from contextlib import redirect_stdout

        up = self.make(INITIAL_BACKFILL="1")
        up.scan_channel = lambda limit: self.channel(4)
        run(up.pick_videos())
        up.state.close()
        with mock.patch.dict(os.environ, {"DATA_DIR": str(up.cfg.data_dir)}):
            cfg = bot.Config.from_env()
            buf = io.StringIO()
            with redirect_stdout(buf):
                bot.run_maintenance(cfg, bot.parse_args(["--requeue-skipped"]))
        self.assertIn("3 skipped video(s) will be uploaded", buf.getvalue())


class UploadsPlaylist(unittest.TestCase):
    make = Pipeline.make
    CID = "UCX6OQ3DkcsbYNE6H8uQQuVA"

    def test_handle_url_resolves_to_uploads_playlist_once(self):
        up = self.make()
        up._lookup_channel_id = mock.Mock(return_value=self.CID)
        self.assertTrue(up.scan_source_url().endswith("list=UUX6OQ3DkcsbYNE6H8uQQuVA"))
        up.scan_source_url("shorts")
        up._lookup_channel_id.assert_called_once()  # cached

    def test_content_setting(self):
        up = self.make(CONTENT="videos")
        up._channel_id = self.CID
        self.assertIn("list=UULF", up.scan_source_url())
        with mock.patch.dict(os.environ, {"CONTENT": "everything"}):
            with self.assertRaises(bot.ConfigError):
                bot.Config.from_env()

    def test_explicit_playlist_url_is_untouched(self):
        up = self.make(YOUTUBE_CHANNEL_URL="https://www.youtube.com/@x/shorts")
        self.assertEqual(up.scan_source_url(), "https://www.youtube.com/@x/shorts")

    def test_lookup_reads_channel_id_from_ytdlp(self):
        up = self.make()
        fake = mock.MagicMock()
        fake.__enter__.return_value.extract_info.return_value = {"channel_id": self.CID}
        with mock.patch.object(bot.yt_dlp, "YoutubeDL", return_value=fake):
            self.assertEqual(up._lookup_channel_id("https://www.youtube.com/@x"), self.CID)
        fake.__enter__.return_value.extract_info.return_value = {"entries": [{"id": "a", "channel_id": self.CID}]}
        with mock.patch.object(bot.yt_dlp, "YoutubeDL", return_value=fake):
            self.assertEqual(up._lookup_channel_id("https://www.youtube.com/@x"), self.CID)
        fake.__enter__.return_value.extract_info.return_value = {"title": "x"}
        with mock.patch.object(bot.yt_dlp, "YoutubeDL", return_value=fake):
            with self.assertRaises(bot.TransientFailure):
                up._lookup_channel_id("https://www.youtube.com/@x")

    def test_existing_database_gets_one_full_rescan_for_missing_shorts(self):
        """The reported bug: 62 on the channel, 59 known (Shorts/live were never listed)."""
        up = self.make(SCAN_LIMIT="10")
        everything = [{"id": f"v{i}", "title": f"Video {i}"} for i in range(62, 0, -1)]
        up.state.set_initialized()
        for e in everything:
            if e["id"] not in ("v3", "v20", "v45"):  # the 3 that were missed, old ones too
                up.state.mark_uploaded(e["id"], e["title"], 1)
        calls = []
        up.scan_channel = lambda limit: calls.append(limit) or (everything[:limit] if limit else everything)
        queue = [e["id"] for e in run(up.pick_videos())]
        self.assertEqual(queue, ["v3", "v20", "v45"])  # found even though they are far outside the window
        self.assertEqual(calls, [None])
        for v in queue:
            up.state.mark_uploaded(v, "", 2)
        calls.clear()
        self.assertEqual(run(up.pick_videos()), [])
        self.assertEqual(calls, [10])  # later cycles are cheap again

    def test_changing_content_triggers_rescan(self):
        up = self.make(CONTENT="videos")
        up.state.set_initialized()
        up.state.set_meta("catalogue", "all|" + up.cfg.youtube_url)
        calls = []
        up.scan_channel = lambda limit: calls.append(limit) or []
        run(up.pick_videos())
        self.assertEqual(calls, [None])

    def test_scan_report_cli(self):
        import io
        from contextlib import redirect_stdout

        d = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"DATA_DIR": str(d)}):
            cfg = bot.Config.from_env()
        lists = {
            "all": [{"id": "c", "title": "Short one"}, {"id": "b", "title": "Live one"}, {"id": "a", "title": "Normal"}],
            "videos": [{"id": "a"}], "shorts": [{"id": "c"}], "streams": [{"id": "b"}],
        }
        with mock.patch.object(bot.Uploader, "scan_channel", lambda self, limit, content=None: lists[content or "all"]), \
             mock.patch.object(bot.Uploader, "scan_source_url", lambda self, content=None: "SRC"):
            st = bot.State(d / "state.db")
            st.mark_uploaded("a", "Normal", 1)
            st.close()
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(bot.run_scan_report(cfg), 0)
        out = buf.getvalue()
        self.assertIn("Total  : 3", out)
        self.assertIn("shorts  : 1", out)
        self.assertIn("Waiting: 2", out)
        self.assertIn("[short]", out)
        self.assertIn("[live ]", out)


class FakeTelegram:
    """Stands in for the Telethon client: records upload parts, simulates latency."""

    def __init__(self, latency=0.0, fail_once=(), always_fail=None):
        self.latency, self.fail_once, self.always_fail = latency, set(fail_once), always_fail
        self.parts, self.kinds, self.failed = {}, set(), set()
        self.in_flight = self.max_in_flight = 0
        self.send_file = mock.AsyncMock(return_value=SimpleNamespace(id=7))

    async def __call__(self, request):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.latency)
            if self.always_fail:
                raise self.always_fail
            if request.file_part in self.fail_once and request.file_part not in self.failed:
                self.failed.add(request.file_part)
                raise ConnectionError("simulated network blip")
            self.parts[request.file_part] = bytes(request.bytes)
            self.kinds.add(type(request).__name__)
            self.last = request
            return True
        finally:
            self.in_flight -= 1


def _tmp_file(size):
    p = Path(tempfile.mkdtemp()) / "video.mp4"
    p.write_bytes(os.urandom(size))
    return p


class FastUpload(unittest.TestCase):
    MB = 1024 * 1024

    def assert_reassembles(self, fake, path):
        data = b"".join(fake.parts[i] for i in sorted(fake.parts))
        self.assertEqual(data, path.read_bytes())
        self.assertEqual(sorted(fake.parts), list(range(len(fake.parts))))  # no gaps, no extras

    def test_big_file_all_parts_arrive_intact_with_8_in_flight(self):
        path, fake = _tmp_file(11 * self.MB + 123), FakeTelegram(latency=0.01)
        handle = run(bot.fast_upload(fake, path, parallelism=8))
        self.assert_reassembles(fake, path)
        self.assertEqual(fake.kinds, {"SaveBigFilePartRequest"})
        self.assertEqual(fake.last.file_total_parts, 23)
        self.assertEqual((type(handle).__name__, handle.parts, handle.name), ("InputFileBig", 23, "video.mp4"))
        self.assertEqual(fake.max_in_flight, 8)

    def test_small_file_uses_md5_handle(self):
        import hashlib

        path, fake = _tmp_file(3 * self.MB), FakeTelegram()
        handle = run(bot.fast_upload(fake, path, parallelism=4))
        self.assert_reassembles(fake, path)
        self.assertEqual(fake.kinds, {"SaveFilePartRequest"})
        self.assertEqual(handle.md5_checksum, hashlib.md5(path.read_bytes()).hexdigest())
        self.assertEqual(handle.size, path.stat().st_size)

    def test_transient_errors_are_retried_per_part(self):
        path, fake = _tmp_file(6 * self.MB), FakeTelegram(fail_once={0, 3, 7})
        with mock.patch.object(bot.asyncio, "sleep", mock.AsyncMock()):  # don't wait out the back-off
            run(bot.fast_upload(fake, path))
        self.assert_reassembles(fake, path)
        self.assertEqual(fake.failed, {0, 3, 7})

    def test_hard_failure_cancels_everything(self):
        path, fake = _tmp_file(6 * self.MB), FakeTelegram(always_fail=RuntimeError("rejected"))
        with self.assertRaises(RuntimeError):
            run(bot.fast_upload(fake, path))
        self.assertEqual(fake.in_flight, 0)  # no worker left running

    def test_progress_reaches_100_percent(self):
        path, seen = _tmp_file(5 * self.MB), []
        run(bot.fast_upload(FakeTelegram(), path, progress=lambda sent, total: seen.append((sent, total))))
        self.assertEqual(seen[-1], (path.stat().st_size, path.stat().st_size))
        self.assertEqual([s for s, _ in seen], sorted(s for s, _ in seen))

    def test_empty_file_is_rejected(self):
        with self.assertRaises(ValueError):
            run(bot.fast_upload(FakeTelegram(), _tmp_file(0)))

    def test_parallelism_beats_one_part_at_a_time_when_latency_dominates(self):
        """The mechanism behind the speed-up: with a 50 ms round trip, one part at a time
        is limited to ~part_size/50ms regardless of bandwidth."""
        path = _tmp_file(11 * self.MB)

        def timed(n):
            t0 = time.perf_counter()
            run(bot.fast_upload(FakeTelegram(latency=0.05), path, parallelism=n))
            return time.perf_counter() - t0

        sequential, parallel = timed(1), timed(8)
        self.assertLess(parallel, sequential / 3)

    def test_telethon_send_file_accepts_our_handle(self):
        """send_file(handle, ...) must build a normal streamable video document from it."""
        from telethon import TelegramClient
        from telethon.tl import types as tl

        async def go():
            client = TelegramClient(str(Path(tempfile.mkdtemp()) / "s"), 1, "x")
            handle = tl.InputFileBig(123, 5, "v1.mp4")
            attrs = [bot.DocumentAttributeVideo(duration=3, w=720, h=1280, supports_streaming=True)]
            return await client._file_to_media(handle, attributes=attrs, supports_streaming=True)

        _, media, _ = run(go())
        self.assertIsInstance(media, tl.InputMediaUploadedDocument)
        self.assertEqual(media.mime_type, "video/mp4")
        video = [a for a in media.attributes if isinstance(a, tl.DocumentAttributeVideo)][0]
        self.assertTrue(video.supports_streaming)
        self.assertEqual((video.w, video.h), (720, 1280))


class SendVideoPaths(unittest.TestCase):
    make = Pipeline.make

    def test_parallel_path_hands_a_handle_to_send_file(self):
        up = self.make(UPLOAD_PARALLELISM="8")
        up.client = FakeTelegram()
        path = _tmp_file(11 * 1024 * 1024)
        run(up._send_video(path, "cap", {}, (10, 1280, 720), None))
        handle = up.client.send_file.call_args.args[1]
        self.assertEqual(type(handle).__name__, "InputFileBig")
        self.assertIsNone(up.client.send_file.call_args.kwargs["progress_callback"])

    def test_falls_back_to_standard_uploader_if_parallel_one_breaks(self):
        up = self.make(UPLOAD_PARALLELISM="8")
        up.client = FakeTelegram(always_fail=RuntimeError("weird telegram answer"))
        path = _tmp_file(11 * 1024 * 1024)
        run(up._send_video(path, "cap", {}, (10, 1280, 720), None))
        self.assertEqual(up.client.send_file.call_args.args[1], str(path))  # plain path -> stock uploader

    def test_parallelism_1_uses_stock_uploader(self):
        up = self.make(UPLOAD_PARALLELISM="1")
        up.client = FakeTelegram()
        path = _tmp_file(11 * 1024 * 1024)
        run(up._send_video(path, "cap", {}, (10, 1280, 720), None))
        self.assertEqual(up.client.send_file.call_args.args[1], str(path))
        self.assertEqual(up.client.parts, {})


class PipelineOrdering(unittest.TestCase):
    make = Pipeline.make

    def setup_cycle(self, up, n, download=0.05, upload=0.15, auth_on=None):
        events, peak = [], {"files": 0}

        def acquire(vid):
            events.append(("download_start", vid))
            if vid == auth_on:
                raise bot.AuthRequired("not a bot")
            time.sleep(download)
            p = up.downloads / f"{vid}.mp4"
            p.write_bytes(b"x" * 100)
            events.append(("download_end", vid))
            return dict(id=vid, title=vid), p

        async def send(path, caption, info, meta, thumb):
            peak["files"] = max(peak["files"], len(list(up.downloads.glob("*.mp4"))))
            events.append(("upload_start", path.stem))
            await asyncio.sleep(upload)
            events.append(("upload_end", path.stem))
            return 1

        up.acquire, up._send_video = acquire, send
        up._prepare_media = lambda v, p: ((1, 1, 1), None)
        up.scan_channel = lambda limit: [{"id": f"v{i}"} for i in range(n, 0, -1)]
        return events, peak

    def test_next_video_downloads_while_current_one_uploads(self):
        up = self.make(PREFETCH="1", DELAY_BETWEEN_UPLOADS_SECONDS="0")
        events, peak = self.setup_cycle(up, 4)
        run(up.run_cycle())
        uploads = [v for kind, v in events if kind == "upload_start"]
        self.assertEqual(uploads, ["v1", "v2", "v3", "v4"])  # strictly oldest -> newest
        self.assertLess(events.index(("download_end", "v2")), events.index(("upload_end", "v1")))
        self.assertLessEqual(peak["files"], 2)  # disk use is bounded: 1 uploading + 1 prefetched
        self.assertEqual(list(up.downloads.iterdir()), [])
        self.assertEqual(len(up.state.done_ids()), 4)

    def test_prefetch_zero_is_fully_sequential(self):
        up = self.make(PREFETCH="0", DELAY_BETWEEN_UPLOADS_SECONDS="0")
        events, peak = self.setup_cycle(up, 3)
        run(up.run_cycle())
        self.assertGreater(events.index(("download_start", "v2")), events.index(("upload_end", "v1")))
        self.assertEqual(peak["files"], 1)

    def test_pipeline_is_faster_than_sequential(self):
        def timed(prefetch):
            up = self.make(PREFETCH=str(prefetch), DELAY_BETWEEN_UPLOADS_SECONDS="0")
            self.setup_cycle(up, 5, download=0.12, upload=0.12)
            t0 = time.perf_counter()
            run(up.run_cycle())
            return time.perf_counter() - t0

        self.assertLess(timed(1), timed(0) * 0.8)

    def test_stop_mid_queue_leaves_no_files_and_no_stray_state(self):
        up = self.make(PREFETCH="1", DELAY_BETWEEN_UPLOADS_SECONDS="0")
        events, _ = self.setup_cycle(up, 5, auth_on="v2")
        run(up.run_cycle())
        self.assertEqual(up.state.done_ids(), {"v1"})  # v2 hit the cookie problem; the rest wait
        self.assertEqual(list(up.downloads.iterdir()), [])
        self.assertFalse(up._stop_downloads.is_set())  # ready for the next cycle

    def test_failed_download_does_not_block_the_queue(self):
        up = self.make(PREFETCH="1", DELAY_BETWEEN_UPLOADS_SECONDS="0")
        events, _ = self.setup_cycle(up, 3)
        real = up.acquire

        def flaky(vid):
            if vid == "v2":
                raise bot.TransientFailure("503")
            return real(vid)

        up.acquire = flaky
        run(up.run_cycle())
        self.assertEqual(up.state.done_ids(), {"v1", "v3"})
        self.assertEqual(up.state.failed_entries()[0]["id"], "v2")


class Acquire(unittest.TestCase):
    """The real acquire(): one extraction, then download + merge + thumbnail."""

    make = Pipeline.make

    def test_live_stream_is_deferred_without_downloading(self):
        up = self.make()
        fake = mock.MagicMock()
        ydl = fake.__enter__.return_value
        ydl.extract_info.return_value = {"id": "v", "live_status": "is_live"}
        with mock.patch.object(bot.yt_dlp, "YoutubeDL", return_value=fake):
            with self.assertRaises(bot.Deferred):
                up.acquire("v")
        ydl.process_ie_result.assert_not_called()

    def test_falls_back_to_a_second_extraction_if_reuse_breaks(self):
        up = self.make()
        out = up.downloads / "v.mp4"
        out.write_bytes(b"x" * 10)
        fake = mock.MagicMock()
        ydl = fake.__enter__.return_value
        first = {"id": "v", "title": "T"}
        second = {"id": "v", "title": "T", "requested_downloads": [{"filepath": str(out)}]}
        ydl.extract_info.side_effect = [first, second]
        ydl.process_ie_result.side_effect = KeyError("formats")
        with mock.patch.object(bot.yt_dlp, "YoutubeDL", return_value=fake):
            info, path = up.acquire("v")
        self.assertEqual(path, out)
        self.assertEqual(ydl.extract_info.call_count, 2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not installed")
    def test_single_extraction_download_merge_and_thumbnail_end_to_end(self):
        import copy
        import functools
        import http.server
        import threading

        import yt_dlp

        srv = Path(tempfile.mkdtemp())

        def ff(*args):
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)

        ff("-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=2", "-c:v", "libx264",
           "-pix_fmt", "yuv420p", "-an", str(srv / "v.mp4"))
        ff("-f", "lavfi", "-i", "sine=duration=2", "-c:a", "aac", "-vn", str(srv / "a.m4a"))
        ff("-f", "lavfi", "-i", "testsrc=size=1280x720:rate=1:duration=1", "-frames:v", "1", str(srv / "t.jpg"))

        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(srv))
        handler.log_message = lambda *a, **k: None
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        info = {
            "id": "vid1", "title": "Local test", "extractor": "generic", "extractor_key": "Generic",
            "webpage_url": base + "/page", "duration": 2, "upload_date": "20260101",
            "thumbnails": [{"url": base + "/t.jpg", "id": "0", "preference": 1}],
            "formats": [
                {"format_id": "v", "url": base + "/v.mp4", "ext": "mp4", "vcodec": "avc1.64001e",
                 "acodec": "none", "height": 180, "width": 320, "protocol": "http"},
                {"format_id": "a", "url": base + "/a.m4a", "ext": "m4a", "vcodec": "none",
                 "acodec": "mp4a.40.2", "protocol": "http"},
            ],
        }
        calls = []

        def fake_extract(self, url, download=True, **kw):
            # exactly what the real extract_info does after the site extractor has run
            calls.append(download)
            return self.process_ie_result(copy.deepcopy(info), download=download)

        up = self.make()
        with mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}), \
             mock.patch.object(yt_dlp.YoutubeDL, "extract_info", fake_extract):
            got_info, path = up.acquire("vid1")

        self.assertEqual(calls, [False])  # metadata was extracted exactly ONCE
        self.assertEqual(path.name, "vid1.mp4")
        streams = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(sorted(streams), ["audio", "video"])  # video + audio merged into one mp4
        self.assertIsNotNone(up._find_thumbnail_source("vid1"))  # YouTube thumbnail was fetched
        self.assertEqual(got_info["title"], "Local test")
        meta, thumb = up._prepare_media("vid1", path)
        self.assertEqual(meta[1:], (320, 180))
        self.assertTrue(thumb and thumb.exists())


class SpeedConfig(unittest.TestCase):
    def test_fast_defaults(self):
        cfg = bot.Config.from_env()
        self.assertEqual((cfg.upload_parallelism, cfg.prefetch, cfg.download_threads), (8, 1, 8))
        self.assertEqual(cfg.delay_between_uploads, 2)

    def test_values_are_clamped(self):
        with mock.patch.dict(os.environ, {"UPLOAD_PARALLELISM": "0", "PREFETCH": "-3", "DOWNLOAD_THREADS": "0"}):
            cfg = bot.Config.from_env()
        self.assertEqual((cfg.upload_parallelism, cfg.prefetch, cfg.download_threads), (1, 0, 1))


class RealFFmpeg(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not installed")
    def test_probe_and_thumbnail(self):
        d = Path(tempfile.mkdtemp())
        video = d / "t.mp4"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10:duration=2",
             "-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(video)],
            check=True,
        )
        duration, w, h = bot.probe_video(video)
        self.assertEqual((w, h), (640, 360))
        self.assertIn(duration, (2, 3))
        thumb = bot.make_thumbnail(video, d / "t.jpg")
        self.assertIsNotNone(thumb)
        self.assertLess(thumb.stat().st_size, 200 * 1024)

    def test_probe_failure_returns_zeros(self):
        self.assertEqual(bot.probe_video(Path("/nonexistent.mp4")), (0, 0, 0))


class ConfigTests(unittest.TestCase):
    def test_missing_required(self):
        with mock.patch.dict(os.environ, {"API_ID": ""}):
            with self.assertRaises(bot.ConfigError):
                bot.Config.from_env()

    def test_channel_username_and_id(self):
        self.assertEqual(bot._int_or_username("-1001"), -1001)
        self.assertEqual(bot._int_or_username("@chan"), "@chan")

    def test_bad_backfill(self):
        with mock.patch.dict(os.environ, {"INITIAL_BACKFILL": "lots"}):
            with self.assertRaises(bot.ConfigError):
                bot.Config.from_env()

    def test_ytdlp_options_are_valid(self):
        """yt-dlp must accept the exact option set we use for downloads."""
        import yt_dlp

        up = Pipeline().make()
        opts = up._ydl_opts(
            format=up._format_selector(), outtmpl="x.%(ext)s", merge_output_format="mp4",
            writethumbnail=True, postprocessors=[{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
        )
        with yt_dlp.YoutubeDL(opts):
            pass


if __name__ == "__main__":
    unittest.main()
