"""Unit tests for the non-GUI parts of main.py.

Run from the project root:
    pip install pytest
    python -m pytest tests -q
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as app  # noqa: E402
import browser_bridge  # noqa: E402


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw, expected", [
    ('a<b>c:d"e/f\\g|h?i*j', "a_b_c_d_e_f_g_h_i_j"),
    ("  spaced   out  ", "spaced out"),
    ("trailing dots...", "trailing dots"),
    ("", "video"),
    (None, "video"),
    ("CON", "_CON"),
    ("lpt1", "_lpt1"),
])
def test_sanitize_name(raw, expected):
    assert app.sanitize_name(raw) == expected


def test_sanitize_name_truncates():
    assert len(app.sanitize_name("x" * 500, max_len=50)) == 50


def test_find_ffmpeg_exe_resolves_directory(tmp_path, monkeypatch):
    executable = tmp_path / ("ffmpeg.exe" if app.IS_WIN else "ffmpeg")
    executable.write_bytes(b"")
    monkeypatch.setattr(app, "find_ffmpeg", lambda: str(tmp_path))
    assert app.find_ffmpeg_exe() == str(executable)

    monkeypatch.setattr(app, "find_ffmpeg", lambda: None)
    assert app.find_ffmpeg_exe() is None


@pytest.mark.parametrize("seconds, expected", [
    (59, "0:59"), (61, "1:01"), (3600, "1:00:00"), (3725, "1:02:05"),
    (0, "—"), (-5, "—"), (None, "—"), ("abc", "—"), ("90.7", "1:30"),
])
def test_format_duration(seconds, expected):
    assert app.format_duration(seconds) == expected


@pytest.mark.parametrize("value, expected", [
    (0, ""), (None, ""), ("x", ""), (500, "500 B/s"),
    (2048, "2.0 KB/s"), (5 * 1024 * 1024, "5.0 MB/s"),
])
def test_format_speed(value, expected):
    assert app.format_speed(value) == expected


@pytest.mark.parametrize("value, expected", [
    (0, ""), (None, ""), (75, "1:15"), (3700, "1:01:40"),
])
def test_format_eta(value, expected):
    assert app.format_eta(value) == expected


# --------------------------------------------------------------------------- #
# safe_int / config
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value, expected", [
    ("12", 12), (12.9, 12), ("abc", 8), (None, 8), ("inf", 8),
    ("nan", 8), (0, 1), (999, 128), (-4, 1), (True, 1),
])
def test_safe_int(value, expected):
    assert app.safe_int(value, 8, 1, 128) == expected


def test_config_survives_junk_values(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "config_dir", lambda: tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({
        "connections": "abc", "concurrency": 99, "theme": "neon",
        "engine": "bogus", "format": "nope", "skip_downloaded": 0,
    }), encoding="utf-8")
    cfg = app.ConfigManager()  # used to raise ValueError
    assert cfg.get("connections") == 8
    assert cfg.get("concurrency") == 4
    assert cfg.get("theme") == "dark"
    assert cfg.get("engine") == "video-get"
    assert cfg.get("format") == "best"
    assert cfg.get("skip_downloaded") is False


def test_config_corrupt_file_keeps_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "config_dir", lambda: tmp_path)
    (tmp_path / "config.json").write_text("{not json", encoding="utf-8")
    cfg = app.ConfigManager()
    assert cfg.get("connections") == 8
    assert cfg.get("skip_downloaded") is True


def test_config_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "config_dir", lambda: tmp_path)
    cfg = app.ConfigManager()
    cfg.data["connections"] = 16
    cfg.save()
    assert app.ConfigManager().get("connections") == 16


def test_config_clamps_music_values(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "config_dir", lambda: tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({
        "music_crossfade": 99,
        "music_gapless": 0,
        "music_replaygain": 0,
        "music_include_videos": 1,
        "music_fetch_artwork": 0,
        "music_extra_folders": "not a list",
    }), encoding="utf-8")
    cfg = app.ConfigManager()
    assert cfg.get("music_crossfade") == app.MAX_CROSSFADE
    assert cfg.get("music_gapless") is False
    assert cfg.get("music_replaygain") is False
    assert cfg.get("music_include_videos") is True
    assert cfg.get("music_fetch_artwork") is False
    assert cfg.get("music_extra_folders") == []


# --------------------------------------------------------------------------- #
# Cookie spec parsing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("spec, expected", [
    ("", None),
    ("   ", None),
    ("chrome", ("chrome", None, None, None)),
    ("  Edge ", ("edge", None, None, None)),
    ("firefox:default", ("firefox", "default", None, None)),
    ("chrome+gnomekeyring", ("chrome", None, "gnomekeyring", None)),
    ("chrome+gnomekeyring:Profile 1", ("chrome", "Profile 1", "gnomekeyring", None)),
    ("firefox:default::Work", ("firefox", "default", None, "Work")),
    # regression: a "+" inside the profile used to be taken as a keyring
    ("chrome:Profile+1", ("chrome", "Profile+1", None, None)),
    ("chrome:C:\\Users\\me\\Profile", ("chrome", "C:\\Users\\me\\Profile", None, None)),
    (":profile", None),
])
def test_parse_cookies_from_browser(spec, expected):
    assert app.parse_cookies_from_browser(spec) == expected


def test_cookie_read_failed():
    assert app.cookie_read_failed("ERROR: Could not copy Chrome cookie database. See ...")
    assert not app.cookie_read_failed("HTTP Error 403")
    assert not app.cookie_read_failed("")


# --------------------------------------------------------------------------- #
# File-name reservation
# --------------------------------------------------------------------------- #
def test_reserve_unique_path_avoids_existing_and_reserved(tmp_path):
    target = tmp_path / "video [abc].mp4"
    target.write_bytes(b"x")
    first = app.reserve_unique_path(target)
    second = app.reserve_unique_path(target)
    assert first.name == "video [abc] (2).mp4"
    assert second.name == "video [abc] (3).mp4"


def test_reserve_unique_path_is_thread_safe(tmp_path):
    target = tmp_path / "same name.mp4"
    results: list[Path] = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(app.reserve_unique_path(target))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 8
    assert len({str(p).lower() for p in results}) == 8


# --------------------------------------------------------------------------- #
# DownloadArchive
# --------------------------------------------------------------------------- #
def test_archive_add_lookup_and_persistence(tmp_path):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    archive = app.DownloadArchive(tmp_path)
    assert archive.lookup("abc") is None
    archive.add("abc", str(video))
    assert archive.lookup("abc") == str(video)
    assert app.DownloadArchive(tmp_path).lookup("abc") == str(video)  # reloaded from disk


def test_archive_ignores_deleted_files(tmp_path):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    archive = app.DownloadArchive(tmp_path)
    archive.add("abc", str(video))
    video.unlink()
    assert archive.lookup("abc") is None  # eligible again


def test_archive_last_entry_wins_and_tolerates_junk(tmp_path):
    old = tmp_path / "old.mp4"
    new = tmp_path / "new.mp4"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    (tmp_path / app.DownloadArchive.FILENAME).write_text(
        f"abc\t{old}\nthis line has no tab\n\t\nabc\t{new}\n", encoding="utf-8"
    )
    assert app.DownloadArchive(tmp_path).lookup("abc") == str(new)


def test_archive_rejects_unsafe_values(tmp_path):
    archive = app.DownloadArchive(tmp_path)
    archive.add("a\tb", "x.mp4")
    archive.add("abc", "bad\nname.mp4")
    assert not (tmp_path / app.DownloadArchive.FILENAME).exists()


# --------------------------------------------------------------------------- #
# Folder scanning (files downloaded before the archive existed)
# --------------------------------------------------------------------------- #
def test_scan_finds_bracketed_ids_and_ignores_junk(tmp_path):
    (tmp_path / "Song [abc123].mp4").write_bytes(b"x")
    (tmp_path / "Song [abc123].mp4.part").write_bytes(b"x")
    (tmp_path / "Song [abc123].mp4.ytdl").write_bytes(b"x")
    (tmp_path / "Other [def456].mp3").write_bytes(b"x")
    (tmp_path / "notes [abc123].txt").write_bytes(b"x")
    (tmp_path / "no id.mkv").write_bytes(b"x")
    found = app.scan_downloaded_files(tmp_path)
    assert set(found) == {"abc123", "def456"}
    assert found["abc123"].name == "Song [abc123].mp4"


def test_scan_missing_folder_is_empty(tmp_path):
    assert app.scan_downloaded_files(tmp_path / "nope") == {}


def test_downloaded_index_finds_files_missing_from_the_archive(tmp_path):
    video = tmp_path / "Song [abc].webm"
    video.write_bytes(b"x")
    index = app.DownloadedIndex(tmp_path)
    assert index.find("abc") == str(video)
    assert index.find("missing") is None


def test_downloaded_index_prefers_the_archive(tmp_path):
    archived = tmp_path / "old [abc].mp4"
    archived.write_bytes(b"x")
    app.DownloadArchive(tmp_path).add("abc", str(archived))
    index = app.DownloadedIndex(tmp_path)
    assert index.find("abc") == str(archived)


def test_downloaded_index_ignores_scan_hits_that_were_deleted(tmp_path):
    index = app.DownloadedIndex(tmp_path)
    ghost = tmp_path / "gone [abc].mp4"
    index.files["abc"] = ghost
    assert index.find("abc") is None


# --------------------------------------------------------------------------- #
# Several playlist folders
# --------------------------------------------------------------------------- #
def test_playlist_folder_candidates_includes_current_and_subfolders(tmp_path):
    other = tmp_path / "Other Playlist"
    other.mkdir()
    (tmp_path / "loose.txt").write_text("x", encoding="utf-8")
    current = tmp_path / "My Playlist"
    folders = app.playlist_folder_candidates(tmp_path, current)
    assert folders[0] == current
    assert other in folders
    assert tmp_path not in folders


def test_playlist_folder_candidates_tolerates_missing_root(tmp_path):
    current = tmp_path / "My Playlist"
    assert app.playlist_folder_candidates(tmp_path / "nope", current) == [current]


def test_downloaded_index_finds_files_in_other_playlist_folders(tmp_path):
    other = tmp_path / "Other Playlist"
    other.mkdir()
    video = other / "Song [abc].mp4"
    video.write_bytes(b"x")
    index = app.DownloadedIndex(
        app.playlist_folder_candidates(tmp_path, tmp_path / "My Playlist")
    )
    assert index.find("abc") == str(video)


def test_downloaded_index_reads_archives_in_other_playlist_folders(tmp_path):
    other = tmp_path / "Other Playlist"
    other.mkdir()
    video = other / "no id in the name.mp4"
    video.write_bytes(b"x")
    app.DownloadArchive(other).add("abc", str(video))
    index = app.DownloadedIndex(
        app.playlist_folder_candidates(tmp_path, tmp_path / "My Playlist")
    )
    assert index.find("abc") == str(video)


def test_downloaded_index_prefers_the_current_playlist_copy(tmp_path):
    current = tmp_path / "My Playlist"
    other = tmp_path / "Other Playlist"
    current.mkdir()
    other.mkdir()
    mine = current / "Song [abc].mp4"
    mine.write_bytes(b"x")
    (other / "Song [abc].mp4").write_bytes(b"x")
    index = app.DownloadedIndex([current, other])
    assert index.find("abc") == str(mine)


# --------------------------------------------------------------------------- #
# MDM tool resolution
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("filename", [
    "misterdownloadmanager-cli.exe", "mdm-video-engine", "MDM_CLI.exe",
])
def test_resolve_tool_cli_names_are_used_directly(tmp_path, filename):
    exe = tmp_path / filename
    exe.write_bytes(b"")
    tool = app.MdmLocator.resolve_tool(exe)
    assert tool is not None and tool.prefix == []


def test_resolve_tool_does_not_mistake_client_for_cli(tmp_path):
    exe = tmp_path / "client.exe"  # contains "cli" but is not the CLI
    exe.write_bytes(b"")
    tool = app.MdmLocator.resolve_tool(exe)
    assert tool is not None and tool.prefix == ["--cli"]


def test_resolve_tool_missing_file(tmp_path):
    assert app.MdmLocator.resolve_tool(tmp_path / "nope.exe") is None


def test_locator_windows_branch_never_searches_cwd(tmp_path, monkeypatch):
    """Planting an exe in the working directory must not get it executed."""
    planted_dir = tmp_path / "cwd" / "Mister Download Manager"
    planted_dir.mkdir(parents=True)
    planted = planted_dir / "misterdownloadmanager-cli.exe"
    planted.write_bytes(b"")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setattr(app, "IS_WIN", True)  # exercise the Windows branch on any OS
    for var in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        monkeypatch.setenv(var, str(elsewhere))
    found = {str(c) for c in app.MdmLocator.candidates()}
    assert str(planted) not in found


def test_locator_posix_branch_ignores_downloads_but_finds_applications(tmp_path, monkeypatch):
    for folder in ("Downloads", "Applications"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "MisterDownloadManager.AppImage").write_bytes(b"")
    monkeypatch.setattr(app, "IS_WIN", False)
    monkeypatch.setattr(app, "IS_MAC", False)
    monkeypatch.setattr(app.Path, "home", classmethod(lambda cls: tmp_path))
    found = {str(c) for c in app.MdmLocator.candidates()}
    assert str(tmp_path / "Applications" / "MisterDownloadManager.AppImage") in found
    assert str(tmp_path / "Downloads" / "MisterDownloadManager.AppImage") not in found


# --------------------------------------------------------------------------- #
# Playlist parsing helpers
# --------------------------------------------------------------------------- #
def test_entry_url_prefers_full_urls():
    f = app.PlaylistFetcher._entry_url
    assert f({"webpage_url": "https://x/y", "url": "https://z"}, "") == "https://x/y"
    assert f({"url": "https://z"}, "") == "https://z"
    assert f({"id": "abc", "ie_key": "Youtube"}, "") == "https://www.youtube.com/watch?v=abc"
    assert f({"id": "abc"}, "YoutubeTab") == "https://www.youtube.com/watch?v=abc"
    assert f({"id": "abc", "url": "abc"}, "Vimeo") == "abc"


def test_entry_thumbnail():
    f = app.PlaylistFetcher._entry_thumbnail
    assert f({"thumbnails": [{"url": "a"}, {"url": "b"}]}, "id", "") == "b"
    assert f({"thumbnail": "t"}, "id", "") == "t"
    assert f({}, "abc", "Youtube") == "https://i.ytimg.com/vi/abc/mqdefault.jpg"
    assert f({}, "abc", "Vimeo") == ""


# --------------------------------------------------------------------------- #
# PlaylistFetcher (yt-dlp API replaced by a stub)
# --------------------------------------------------------------------------- #
class _FakeYDL:
    """Stand-in for yt_dlp.YoutubeDL that records its options."""

    last_opts: dict = {}
    result: object = None
    raises: Exception | None = None

    def __init__(self, opts):
        type(self).last_opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        if type(self).raises:
            raise type(self).raises
        return type(self).result

    @staticmethod
    def sanitize_info(info):
        return info


class _FakeYtDlpModule:
    YoutubeDL = _FakeYDL


def _run_fetcher(monkeypatch, url="https://example.com/playlist", cookies=""):
    monkeypatch.setattr(app, "yt_dlp", _FakeYtDlpModule)
    events = {"loaded": [], "failed": [], "warning": []}
    fetcher = app.PlaylistFetcher(url, cookies)
    fetcher.loaded.connect(lambda items, title: events["loaded"].append((items, title)))
    fetcher.failed.connect(lambda msg: events["failed"].append(msg))
    fetcher.warning.connect(lambda msg: events["warning"].append(msg))
    fetcher.run()  # synchronous: no thread needed to test the logic
    return fetcher, events


def test_fetcher_parses_playlist(monkeypatch):
    _FakeYDL.raises = None
    _FakeYDL.result = {
        "title": "My list",
        "entries": [
            {"id": "a1", "title": "First", "duration": 61, "url": "https://youtu.be/a1"},
            {"id": "b2", "title": "Second", "duration": None, "url": "https://youtu.be/b2"},
            None,
        ],
    }
    _, events = _run_fetcher(monkeypatch)
    assert not events["failed"]
    (items, title), = events["loaded"]
    assert title == "My list"
    assert [i.video_id for i in items] == ["a1", "b2"]
    assert items[0].duration == 61 and items[1].duration is None
    assert _FakeYDL.last_opts["extract_flat"] == "in_playlist"


def test_fetcher_single_video(monkeypatch):
    _FakeYDL.raises = None
    _FakeYDL.result = {"id": "solo", "title": "Solo", "webpage_url": "https://youtu.be/solo"}
    _, events = _run_fetcher(monkeypatch)
    (items, _), = events["loaded"]
    assert [i.video_id for i in items] == ["solo"]


def test_fetcher_reports_errors(monkeypatch):
    _FakeYDL.result = None
    _FakeYDL.raises = RuntimeError("ERROR: Private video")
    _, events = _run_fetcher(monkeypatch)
    assert not events["loaded"]
    assert "Private video" in events["failed"][0]


def test_fetcher_cancel_is_silent(monkeypatch):
    _FakeYDL.result = None
    _FakeYDL.raises = app.DownloadCancelled("cancelled")
    fetcher = app.PlaylistFetcher("https://example.com/p")
    fetcher.cancel()
    monkeypatch.setattr(app, "yt_dlp", _FakeYtDlpModule)
    got = []
    fetcher.loaded.connect(lambda *a: got.append("loaded"))
    fetcher.failed.connect(lambda *a: got.append("failed"))
    fetcher.run()
    assert got == []


def test_fetcher_cookie_failure_retries_without_cookies(monkeypatch):
    calls = []

    class Flaky(_FakeYDL):
        def __init__(self, opts):
            calls.append("cookiesfrombrowser" in opts)
            super().__init__(opts)

        def extract_info(self, url, download=False):
            if "cookiesfrombrowser" in type(self).last_opts:
                raise RuntimeError("ERROR: Could not copy Chrome cookie database. See ...")
            return {"title": "ok", "entries": [{"id": "x", "title": "X", "url": "https://u/x"}]}

    class Mod:
        YoutubeDL = Flaky

    monkeypatch.setattr(app, "yt_dlp", Mod)
    events = {"loaded": [], "warning": [], "failed": []}
    fetcher = app.PlaylistFetcher("https://example.com/p", "chrome")
    fetcher.loaded.connect(lambda items, title: events["loaded"].append(title))
    fetcher.warning.connect(lambda m: events["warning"].append(m))
    fetcher.failed.connect(lambda m: events["failed"].append(m))
    fetcher.run()
    assert calls == [True, False]
    assert events["warning"] and events["loaded"] == ["ok"] and not events["failed"]


def test_fetcher_logger_raises_download_cancelled_after_cancel():
    """The logger hook is how a running yt-dlp extraction gets interrupted."""
    import yt_dlp

    fetcher = app.PlaylistFetcher("https://www.youtube.com/playlist?list=x")
    fetcher.cancel()
    rc, stdout, stderr = fetcher._attempt(False)  # real yt-dlp; stops at its first log line
    assert rc == 1 and stderr == "cancelled"
    assert yt_dlp is not None


# --------------------------------------------------------------------------- #
# Download task event handling (no real processes)
# --------------------------------------------------------------------------- #
def _make_task():
    signals = app.TaskSignals()
    log: list[tuple] = []
    signals.progress.connect(lambda *a: log.append(("progress", *a)))
    signals.done.connect(lambda *a: log.append(("done", *a)))
    signals.error.connect(lambda *a: log.append(("error", *a)))
    signals.cancelled.connect(lambda *a: log.append(("cancelled", *a)))
    item = app.VideoItem(key="k", video_id="vid", title="T", duration=1, url="https://u")
    settings = app.DownloadSettings(
        engine="video-get", format_key="best", connections=4, concurrency=1,
        subs="", embed_subs=False, playlist_dir=Path("."), tool=None,
    )
    task = app.MdmVideoGetTask("k", item, settings, signals)
    return task, signals, log


def test_progress_event_computes_percent_and_eta():
    task, _, log = _make_task()
    task._handle_event({"event": "progress", "downloaded": 50, "size": 200, "speed": 10})
    kind, key, percent, speed, eta = log[0]
    assert kind == "progress" and key == "k"
    assert percent == pytest.approx(25.0) and speed == "10 B/s" and eta == "0:15"


def test_progress_event_unknown_size():
    task, _, log = _make_task()
    task._handle_event({"event": "progress", "downloaded": 50, "size": None, "speed": 0})
    assert log[0][2] == -1.0


def test_terminal_events_fire_once():
    task, _, log = _make_task()
    task._handle_event({"event": "done", "path": "/x.mp4"})
    task._handle_event({"event": "done", "path": "/y.mp4"})
    task._handle_event({"error": "late failure"})
    assert [e[0] for e in log] == ["done"] and log[0][2] == "/x.mp4"


def test_error_event_then_done_is_ignored():
    task, _, log = _make_task()
    task._handle_event({"error": "boom"})
    task._handle_event({"event": "done", "path": "/x.mp4"})
    assert [e[0] for e in log] == ["error"]


def test_cancel_without_process_does_not_block_or_raise():
    task, _, _ = _make_task()
    task.cancel()  # must return immediately even though no process exists
    assert task._cancelled.is_set()


def test_stop_process_async_returns_immediately_and_stops_child():
    import subprocess
    import time

    proc = app.popen_process([sys.executable, "-c", "import time; time.sleep(60)"])
    started = time.monotonic()
    app.stop_process_async(proc)
    assert time.monotonic() - started < 1.0  # the GUI thread is never held up
    deadline = time.monotonic() + 15
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert proc.poll() is not None
    if proc.stdout:
        proc.stdout.close()
    assert isinstance(proc, subprocess.Popen)


def test_cancel_race_is_closed(monkeypatch):
    """cancel() before the process is registered must still stop the process."""
    task, _, log = _make_task()
    stopped = []
    monkeypatch.setattr(app, "stop_process_async", lambda p: stopped.append(p))
    monkeypatch.setattr(
        app, "popen_process",
        lambda cmd, **kw: _FakeProc(),
    )
    task._cancelled.set()  # cancel() landed before _set_proc()
    ok = task._run_json_process(["whatever"])
    assert ok is False
    assert len(stopped) == 1
    assert [e[0] for e in log] == ["cancelled"]


class _FakeProc:
    def __init__(self):
        self.stdout = iter([])
        self.pid = 0

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0


# --------------------------------------------------------------------------- #
# Browser bridge helpers
# --------------------------------------------------------------------------- #
def test_extension_id_matches_the_pinned_manifest_key():
    import browser_bridge

    manifest = json.loads(
        (Path(__file__).resolve().parent / "extension" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert browser_bridge.extension_id_from_key(manifest["key"]) == browser_bridge.EXTENSION_ID


@pytest.mark.parametrize("url, expected", [
    ("https://www.youtube.com/playlist?list=PL123", True),
    ("https://youtube.com/watch?v=abc", True),
    ("https://youtu.be/abc", True),
    ("https://music.youtube.com/playlist?list=OLAK5uy_abc", True),
    ("http://m.youtube.com/playlist?list=PL123", True),
    ("https://example.com/?next=youtube.com", False),
    ("https://youtube.com.evil.example/watch?v=abc", False),
    ("javascript:alert(1)", False),
    ("", False),
    (None, False),
])
def test_is_youtube_url(url, expected):
    assert app.is_youtube_url(url) is expected


@pytest.mark.parametrize("payload, ok", [
    ({"url": "https://www.youtube.com/playlist?list=PL123", "action": "download"}, True),
    ({"url": "https://youtu.be/abc", "action": "fetch", "format": "720"}, True),
    ({"url": "https://www.youtube.com/playlist?list=PL123", "format": "audio"}, True),
    ({"url": "https://example.com/playlist?list=PL123"}, False),
    ({"url": "https://www.youtube.com/playlist?list=PL123", "action": "delete"}, False),
    ({"url": "https://www.youtube.com/playlist?list=PL123", "format": "4k"}, False),
    ("not a dict", False),
])
def test_parse_open_payload(payload, ok):
    request, error = browser_bridge.parse_open_payload(payload)
    assert (request is not None) is ok
    assert (error is None) is ok


def test_parse_protocol_url():
    request = app.parse_protocol_url(
        "ytplmdm://open?url=https%3A%2F%2Fwww.youtube.com%2Fplaylist%3Flist%3DPL123"
        "&action=fetch&format=1080"
    )
    assert request == {
        "url": "https://www.youtube.com/playlist?list=PL123",
        "action": "fetch",
        "format": "1080",
    }
    assert app.parse_protocol_url("https://example.com") is None
    assert app.parse_protocol_url("ytplmdm://open?url=https%3A%2F%2Fexample.com") is None


def test_new_browser_defaults_are_clamped(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "config_dir", lambda: tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({
        "browser_ask_before_download": "yes",
        "close_to_tray": 0,
    }), encoding="utf-8")
    cfg = app.ConfigManager()
    assert cfg.get("browser_ask_before_download") is True
    assert cfg.get("close_to_tray") is False


# --------------------------------------------------------------------------- #
# Theme contrast / table styling
# --------------------------------------------------------------------------- #
def _relative_luminance(color: str) -> float:
    raw = color.lstrip("#")
    channels = [int(raw[index:index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [
        channel / 12.92
        if channel <= 0.03928
        else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(foreground: str, background: str) -> float:
    lighter, darker = sorted(
        (_relative_luminance(foreground), _relative_luminance(background)),
        reverse=True,
    )
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.parametrize("theme_name", ["dark", "light"])
@pytest.mark.parametrize("foreground, background", [
    ("on_blue", "blue"),
    ("on_blue", "blue_hover"),
    ("on_emerald", "emerald"),
    ("on_emerald", "emerald_hover"),
    ("success_text", "emerald_soft"),
    ("success_text", "surface"),
    ("info_text", "blue_soft"),
    ("info_text", "surface"),
    ("danger_text", "red_soft"),
    ("warning_text", "amber_soft"),
    ("text", "selection"),
])
def test_theme_text_contrast(theme_name, foreground, background):
    tokens = app.theme_tokens(theme_name)
    assert _contrast(tokens[foreground], tokens[background]) >= 4.5


@pytest.mark.parametrize("theme_name", ["dark", "light"])
def test_theme_focus_contrast(theme_name):
    tokens = app.theme_tokens(theme_name)
    assert _contrast(tokens["focus"], tokens["surface"]) >= 3.0


@pytest.mark.parametrize("theme_name", ["dark", "light"])
def test_stylesheet_targets_table_view(theme_name):
    css = app.build_stylesheet(app.theme_tokens(theme_name))
    assert "QTableView {" in css
    assert "QTableView:focus" in css
    assert "QTableWidget {" not in css
