"""Headless smoke tests: the real MainWindow / SettingsDialog under Qt's offscreen platform."""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as app  # noqa: E402
from browser_bridge import EXTENSION_ID, BridgeServer  # noqa: E402
from PyQt6.QtCore import QObject, Qt, pyqtSignal  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def window(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(app.MdmLocator, "detect", classmethod(lambda cls, configured="auto": None))
    config = app.ConfigManager()
    config.data["output_dir"] = str(tmp_path / "out")
    win = app.MainWindow(config)
    started: list = []
    monkeypatch.setattr(win.manager, "start", lambda jobs, settings: started.append((jobs, settings)))
    win._started = started
    yield win
    win._download_active = False  # otherwise closeEvent opens a modal "stop downloads?" box
    win.close()


def _load(win, ids=("a1", "b2")):
    items = [
        app.VideoItem(key=f"{vid}#{i}", video_id=vid, title=f"Title {vid}",
                      duration=60, url=f"https://youtu.be/{vid}")
        for i, vid in enumerate(ids)
    ]
    win._on_playlist_loaded(items, "My Playlist")
    return [item.key for item in items]


def test_window_builds_without_detecting_mdm_twice(window):
    assert window.mdm_tool is None
    assert window.engine_label.text() == "yt-dlp fallback"


def test_footer_controls_fit_at_minimum_window_size(window):
    _load(window)
    window.resize(window.minimumSize())
    window.show()
    QApplication.processEvents()

    assert window.footer_card.height() >= window.footer_card.minimumHeight()
    assert window.stop_btn.height() >= 20
    assert window.footer_card.geometry().bottom() <= window.downloads_page.height()


def test_playlist_load_marks_songs_already_in_the_folder(window, tmp_path):
    folder = tmp_path / "out" / "My Playlist"
    folder.mkdir(parents=True)
    existing = folder / "Title a1 [a1].mp4"
    existing.write_bytes(b"data")

    keys = _load(window)

    assert window._status[keys[0]] == "Complete"          # detected on load
    assert window._paths[keys[0]] == str(existing)
    assert window._checked[keys[0]] is False              # not selected again
    assert window._status[keys[1]] == "Pending"
    assert window._checked[keys[1]] is True


def test_playlist_load_keeps_rows_pending_when_skip_is_off(window, tmp_path):
    window.config.data["skip_downloaded"] = False
    folder = tmp_path / "out" / "My Playlist"
    folder.mkdir(parents=True)
    (folder / "Title a1 [a1].mp4").write_bytes(b"data")

    keys = _load(window)

    assert window._status[keys[0]] == "Pending"
    assert window._checked[keys[0]] is True


def test_file_without_archive_is_skipped_on_download(window, tmp_path):
    keys = _load(window)
    folder = tmp_path / "out" / "My Playlist"
    folder.mkdir(parents=True)
    existing = folder / "Title a1 [a1].mp4"
    existing.write_bytes(b"data")

    assert window._start_downloads(keys) is True

    (jobs, _), = window._started
    assert [key for key, _ in jobs] == [keys[1]]
    assert window._status[keys[0]] == "Complete"
    assert window._paths[keys[0]] == str(existing)


def test_song_in_another_playlist_folder_is_detected_on_load(window, tmp_path):
    other = tmp_path / "out" / "Other Playlist"
    other.mkdir(parents=True)
    existing = other / "Title a1 [a1].mp4"
    existing.write_bytes(b"data")

    keys = _load(window)

    assert window._status[keys[0]] == "Complete"
    assert window._paths[keys[0]] == str(existing)
    assert window._checked[keys[0]] is False
    assert window._status[keys[1]] == "Pending"


def test_song_in_another_playlist_folder_is_skipped_on_download(window, tmp_path):
    keys = _load(window)
    other = tmp_path / "out" / "Other Playlist"
    other.mkdir(parents=True)
    existing = other / "Title a1 [a1].mp4"
    existing.write_bytes(b"data")

    assert window._start_downloads(keys) is True

    (jobs, _), = window._started
    assert [key for key, _ in jobs] == [keys[1]]
    assert window._status[keys[0]] == "Complete"
    assert window._paths[keys[0]] == str(existing)


def test_already_downloaded_videos_are_skipped(window, tmp_path):
    keys = _load(window)
    folder = tmp_path / "out" / "My Playlist"
    folder.mkdir(parents=True)
    existing = folder / "Title a1 [a1].mp4"
    existing.write_bytes(b"data")
    app.DownloadArchive(folder).add("a1", str(existing))

    assert window._start_downloads(keys) is True

    (jobs, settings), = window._started
    assert [key for key, _ in jobs] == [keys[1]]          # only b2 is downloaded
    assert window._status[keys[0]] == "Complete"          # a1 shown as done
    assert window._paths[keys[0]] == str(existing)
    assert settings.engine == "native"                    # no MDM -> fallback engine


def test_nothing_to_download_when_everything_is_archived(window, tmp_path):
    keys = _load(window, ids=("a1",))
    folder = tmp_path / "out" / "My Playlist"
    folder.mkdir(parents=True)
    existing = folder / "a.mp4"
    existing.write_bytes(b"x")
    app.DownloadArchive(folder).add("a1", str(existing))
    assert window._start_downloads(keys) is False
    assert window._started == []
    assert window._status[keys[0]] == "Complete"
    assert window._download_active is False


def test_skip_can_be_switched_off(window, tmp_path):
    keys = _load(window, ids=("a1",))
    window.config.data["skip_downloaded"] = False
    folder = tmp_path / "out" / "My Playlist"
    folder.mkdir(parents=True)
    existing = folder / "a.mp4"
    existing.write_bytes(b"x")
    app.DownloadArchive(folder).add("a1", str(existing))
    assert window._start_downloads(keys) is True
    (jobs, _), = window._started
    assert [key for key, _ in jobs] == keys


def test_finished_download_is_recorded_in_the_archive(window, tmp_path):
    keys = _load(window)
    window._start_downloads([keys[1]])
    out = tmp_path / "out" / "My Playlist" / "Title b2 [b2].mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"data")
    window._on_done(keys[1], str(out))
    assert app.DownloadArchive(out.parent).lookup("b2") == str(out)


def test_summary_reports_hidden_checked_tracks(window):
    keys = _load(window)
    window._filter_text = "title b2"
    window._refresh_summary()

    assert window.summary_badge.text() == "2 selected · 1 hidden"
    assert window.filter_count.text() == "Showing 1 of 2"


def test_batch_summary_covers_only_started_tracks(window):
    keys = _load(window)
    assert window._start_downloads([keys[0]]) is True

    assert tuple(window.session.batch.jobs) == (keys[0],)
    window._refresh_footer()
    assert window.batch_label.text() == "0 of 1 downloads complete"


def test_failed_fetch_keeps_previous_list(window, monkeypatch):
    keys = _load(window)
    monkeypatch.setattr(app.QMessageBox, "exec", lambda _box: 0)

    window._on_playlist_failed("network exploded")

    assert window._order == keys
    assert set(window._items) == set(keys)
    assert window._status[keys[0]] == "Pending"


def test_cancelled_fetch_does_not_show_error_box(window, monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(app.QMessageBox, "exec", lambda _box: calls.append(True))

    window._on_playlist_failed("cancelled by user")

    assert calls == []


class _FakeFetcher(QObject):
    loaded = pyqtSignal(list, str)
    failed = pyqtSignal(str)
    warning = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, url, cookies, parent=None):
        super().__init__(parent)
        self.url = url
        self.cookies = cookies
        self.cancelled = False

    def isRunning(self):  # noqa: N802 - Qt naming
        return True

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def test_fetch_button_offers_and_performs_cancellation(window, monkeypatch):
    monkeypatch.setattr(app, "PlaylistFetcher", _FakeFetcher)
    window.url_edit.setText("https://youtu.be/abc")

    window._fetch_playlist()

    assert window.fetch_btn.text() == "Cancel loading"
    fetcher = window._fetcher
    assert fetcher is not None
    window._fetch_playlist()
    assert fetcher.cancelled is True
    assert window.statusBar().currentMessage() == "Cancelling fetch…"
    window._fetcher = None
    window._fetching = False


def test_download_title_uses_bold_font_role(window):
    _load(window)
    index = window.table.model().index(0, 1)
    font = index.data(Qt.ItemDataRole.FontRole)
    assert font is not None
    assert font.bold() is True


def test_build_settings_survives_junk_config(window):
    window.config.data["connections"] = "abc"
    window.config.data["concurrency"] = None
    settings = window._build_settings()
    assert settings.connections == 8 and settings.concurrency == 2


def test_settings_dialog_roundtrip(window):
    dialog = app.SettingsDialog(dict(window.config.data), window)
    assert dialog.skip_check.isChecked() is True
    assert dialog.ytdlp_status.text().startswith("yt-dlp ")
    dialog.skip_check.setChecked(False)
    values = dialog.values()
    assert values["skip_downloaded"] is False
    assert {"connections", "concurrency", "engine", "format"} <= set(values)


def test_settings_dialog_tolerates_junk_numbers(window):
    data = dict(window.config.data)
    data["connections"] = "abc"
    dialog = app.SettingsDialog(data, window)  # used to raise ValueError
    assert dialog.connections_spin.value() == 8


def test_settings_dialog_cannot_close_while_updating(window):
    dialog = app.SettingsDialog(dict(window.config.data), window)
    closed: list[int] = []
    dialog.finished.connect(closed.append)

    class Running:
        def isRunning(self):
            return True

    dialog._updater = Running()
    dialog.reject()
    assert closed == []                                   # blocked while pip is running
    assert "wait" in dialog.ytdlp_status.text().lower()

    dialog._updater = None
    dialog.reject()
    assert closed == [int(app.QDialog.DialogCode.Rejected)]  # closes normally afterwards


# --------------------------------------------------------------------------- #
# Browser bridge / extension entry points
# --------------------------------------------------------------------------- #
class _FakeBridgeWindow:
    def __init__(self):
        self.calls = []

    def open_playlist(self, url, action="download", format_key=None):
        self.calls.append((url, action, format_key))
        return "started"

    def bridge_snapshot(self):
        return {"app": "YTPlaylistMDM", "version": app.APP_VERSION, "state": "idle"}

    def bridge_mode(self):
        return "auto"


def _http(qapp, request):
    result = {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def worker():
        try:
            with opener.open(request, timeout=3) as response:
                result["status"] = response.status
                result["body"] = response.read()
        except urllib.error.HTTPError as exc:
            result["status"] = exc.code
            result["body"] = exc.read()
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.monotonic() + 10
    while thread.is_alive() and time.monotonic() < deadline:
        qapp.processEvents()
        thread.join(0.01)
    qapp.processEvents()
    assert not thread.is_alive(), "HTTP request did not finish"
    if "error" in result:
        raise result["error"]
    return result


def test_bridge_ping_open_and_pinned_origin(qapp):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    fake = _FakeBridgeWindow()
    server = BridgeServer(
        fake,
        {f"chrome-extension://{EXTENSION_ID}"},
        start_port=port,
        port_count=1,
    )
    assert server.start() == port
    try:
        result = _http(qapp, f"http://127.0.0.1:{port}/ping")
        assert result["status"] == 200
        payload = json.loads(result["body"])
        assert payload["app"] == "YTPlaylistMDM"
        assert payload["version"] == app.APP_VERSION

        body = json.dumps({
            "url": "https://www.youtube.com/playlist?list=PL1234567890",
            "action": "download",
        }).encode("utf-8")
        foreign = urllib.request.Request(
            f"http://127.0.0.1:{port}/open",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
            method="POST",
        )
        result = _http(qapp, foreign)
        assert result["status"] == 403
        assert fake.calls == []

        allowed = urllib.request.Request(
            f"http://127.0.0.1:{port}/open",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Origin": f"chrome-extension://{EXTENSION_ID}",
            },
            method="POST",
        )
        result = _http(qapp, allowed)
        assert result["status"] == 200
        assert json.loads(result["body"])["ok"] is True
        assert fake.calls == [(
            "https://www.youtube.com/playlist?list=PL1234567890",
            "download",
            None,
        )]

        preflight = urllib.request.Request(
            f"http://127.0.0.1:{port}/open",
            method="OPTIONS",
            headers={
                "Origin": f"chrome-extension://{EXTENSION_ID}",
                "Access-Control-Request-Method": "POST",
            },
        )
        result = _http(qapp, preflight)
        assert result["status"] == 204
    finally:
        server.stop()


def test_open_playlist_fetches_then_starts_download(window):
    fetched = []
    window._fetch_playlist = lambda: fetched.append(True)
    result = window.open_playlist(
        "https://www.youtube.com/playlist?list=PL1234567890",
        "download",
        "720",
    )
    assert result == "started"
    assert fetched == [True]
    assert window._pending_browser["action"] == "download"
    assert window.config.get("format") == "720"

    started = []
    window._start_downloads = lambda keys: started.append(list(keys)) or True
    window._on_playlist_loaded(
        [app.VideoItem(key="a#0", video_id="a", title="A", duration=60,
                       url="https://youtu.be/a")],
        "From browser",
    )
    assert started == [window._order]
    assert window._pending_browser is None


def test_open_playlist_fetch_action_does_not_start_download(window):
    window._fetch_playlist = lambda: None
    assert window.open_playlist("https://youtu.be/abc", "fetch") == "started"
    started = []
    window._start_downloads = lambda keys: started.append(list(keys)) or True
    window._on_playlist_loaded(
        [app.VideoItem(key="a#0", video_id="a", title="A", duration=60,
                       url="https://youtu.be/a")],
        "Single",
    )
    assert started == []


def test_open_playlist_rejects_invalid_and_reports_busy(window):
    assert window.open_playlist("https://example.com/x") == "invalid"
    window._download_active = True
    assert window.open_playlist("https://youtu.be/abc") == "busy"


def test_settings_dialog_has_browser_options(window):
    dialog = app.SettingsDialog(dict(window.config.data), window)
    values = dialog.values()
    assert values["browser_ask_before_download"] is False
    assert values["close_to_tray"] is True
    assert "start_with_windows" in values


def test_music_tab_and_player_are_integrated(window):
    assert window.music is not None
    assert window.tabs.count() == 2
    assert window.tabs.tabText(0) == "Downloads"
    assert window.tabs.tabText(1) == "Music"
    assert window.tabs.widget(1) is window.music.tab
    assert window._player_layout.indexOf(window.music.player) >= 0
    assert window.music.player.parent() is not None


def test_settings_dialog_has_music_options(window):
    dialog = app.SettingsDialog(dict(window.config.data), window)
    values = dialog.values()
    assert values["music_crossfade"] == 0.0
    assert values["music_gapless"] is True
    assert values["music_replaygain"] is True
    assert values["music_fetch_artwork"] is True
    assert values["music_include_videos"] is False
    dialog.crossfade_spin.setValue(3.5)
    dialog.gapless_check.setChecked(False)
    dialog.music_videos_check.setChecked(True)
    changed = dialog.values()
    assert changed["music_crossfade"] == 3.5
    assert changed["music_gapless"] is False
    assert changed["music_include_videos"] is True
