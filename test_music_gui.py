"""Headless tests for the music interface (offscreen Qt)."""
from __future__ import annotations

import os
import struct
import sys
import wave
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PyQt6.QtGui import QPixmap  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import music_ui  # noqa: E402
from main import theme_tokens  # noqa: E402
from music_library import MusicLibrary, Track, norm_path  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def tokens():
    return theme_tokens("dark")


class FakeConfig:
    def __init__(self, output_dir: Path):
        self.data = {
            "output_dir": str(output_dir),
            "music_extra_folders": [],
            "music_include_videos": False,
            "music_fetch_artwork": False,
            "music_gapless": True,
            "music_replaygain": True,
            "music_crossfade": 0.0,
        }
        self.saves = 0

    def get(self, key, default=None):
        return self.data.get(key, default)

    def save(self):
        self.saves += 1


def write_wav(path: Path, seconds: float = 0.2, rate: int = 8000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(struct.pack("<h", 0) * frames * 2)
    return path


def make_library(tmp_path: Path, count: int = 2) -> tuple[MusicLibrary, list[Path]]:
    folder = tmp_path / "media"
    files = [
        write_wav(folder / f"Song {index} [id{index:05d}].wav")
        for index in range(count)
    ]
    library = MusicLibrary(tmp_path / "library.json", tmp_path / "covers")
    library.scan([str(folder)], include_videos=False)
    return library, files


def test_music_tab_lists_searches_and_emits_actions(qapp, tmp_path, tokens):
    library, files = make_library(tmp_path)
    tab = music_ui.MusicTab(library, tokens)

    assert tab.table.rowCount() == 2
    assert tab.library.count() == 2
    assert tab.play_all_btn.text() == "Play all"

    play_calls: list[tuple[list, int]] = []
    shuffle_calls: list[list] = []
    favorite_calls: list[str] = []
    queue_calls: list[tuple[list, bool]] = []
    tab.play_requested.connect(lambda paths, index: play_calls.append((paths, index)))
    tab.shuffle_requested.connect(lambda paths: shuffle_calls.append(paths))
    tab.favorite_toggled.connect(lambda path: favorite_calls.append(path))
    tab.queue_requested.connect(lambda paths, play_next: queue_calls.append((paths, play_next)))

    tab._play_all()
    tab._shuffle_all()
    assert len(play_calls[0][0]) == 2 and play_calls[0][1] == 0
    assert len(shuffle_calls[0]) == 2

    tab._on_cell_clicked(0, 0)
    assert favorite_calls == [tab._tracks[0].path]

    tab._on_cell_double_clicked(1, 1)
    assert play_calls[-1] == ([track.path for track in tab._tracks], 1)

    tab._on_dropped([str(files[0]), str(tmp_path)])
    assert len(queue_calls) == 0

    tab.search_edit.setText("Song 1")
    assert tab.table.rowCount() == 1
    assert "Song 1" in tab._tracks[0].title
    tab.search_edit.setText("")
    assert tab.table.rowCount() == 2

    tab.set_scanning(True)
    assert tab.cancel_scan_btn.isHidden() is False
    tab.set_scan_progress(1, 2, str(files[0]))
    assert "Scanning" in tab.status_label.text()
    tab.set_scanning(False)
    assert "library" in tab.status_label.text()

    tab.close()


def test_player_bar_reflects_state(qapp, tokens):
    bar = music_ui.PlayerBar(tokens)
    track = Track(
        path="C:/music/example.mp3",
        title="Example Song",
        artist="Artist",
        album="Album",
        duration=125.0,
    )
    bar.set_now_playing(track, QPixmap(8, 8))
    assert bar.title_label.text() == "Example Song"
    assert "Artist" in bar.artist_label.text()

    bar.set_state("playing")
    assert bar.play_btn.text() == ""
    assert bar.play_btn.icon().isNull() is False
    assert bar.play_btn.accessibleName() == "Pause"
    bar.set_position(30.0, 125.0)
    assert bar.elapsed_label.text() == "0:30"
    assert bar.duration_label.text() == "2:05"

    seeks: list[float] = []
    bar.seek_requested.connect(seeks.append)
    bar._seek_pressed()
    bar.seek.setValue(61000)
    assert seeks == []
    bar._seek_released()
    assert seeks == [61.0]

    seeks.clear()
    bar.seek.setValue(30000)
    assert seeks == [30.0]

    assert bar.seek.accessibleName() == "Playback position"
    assert bar.volume.accessibleName() == "Volume"
    bar.set_volume(42)
    assert bar.volume.value() == 42
    bar.set_shuffle(True)
    assert bar.shuffle is True
    assert bar.shuffle_btn.property("iconName") == "shuffle"
    assert bar.shuffle_btn.accessibleDescription() == "On"
    bar.set_repeat("one")
    assert bar.repeat == "one"
    assert bar.repeat_btn.property("iconName") == "repeat-one"
    assert bar.repeat_btn.accessibleDescription() == "one"
    bar.set_speed(1.5)
    assert bar.speed == 1.5
    assert "1.5" in bar.speed_btn.accessibleName()
    bar.set_sleep("15 min")
    assert "15" in bar.sleep_btn.text()
    assert bar.sleep_btn.property("iconName") == "moon"
    assert bar.eq_btn.property("iconName") == "equalizer"
    bar.set_sleep("")

    bar.clear_now_playing()
    assert bar.title_label.text() == "Nothing playing"
    bar.close()


def test_equalizer_dialog_roundtrip(qapp, tokens):
    dialog = music_ui.EqualizerDialog(tokens)
    changed: list[dict] = []
    dialog.changed.connect(changed.append)

    gains = [1, 2, 3, 4, 5, 0, -1, -2, -3, -4]
    assert dialog.preset_combo.accessibleName() == "Equalizer preset"
    assert dialog.preamp.accessibleName() == "Preamp gain"
    assert dialog.crossfade_spin.accessibleName() == "Crossfade duration"
    assert dialog.output_combo.accessibleName() == "Output device"
    assert dialog._band_sliders[0].accessibleName() == f"Equalizer band {music_ui.EQ_FREQS[0]} Hz"

    dialog.set_values(gains, 3.0, 3.5, False, False, False, "")
    values = dialog.values()
    assert values["gains"] == gains
    assert values["preamp"] == 3.0
    assert values["crossfade"] == 3.5
    assert values["gapless"] is False
    assert values["replaygain"] is False
    assert values["fetch_artwork"] is False
    assert values["output_device"] == ""

    dialog.set_devices(["Speakers", "Headphones"], "Headphones")
    assert dialog.output_combo.count() == 3
    assert dialog.output_combo.currentData() == "Headphones"

    before = len(changed)
    dialog.preset_combo.setCurrentIndex(
        dialog.preset_combo.findData("Rock"))
    assert len(changed) > before
    assert dialog.values()["gains"] == music_ui.EQ_PRESETS["Rock"]

    dialog._reset()
    assert dialog.values()["gains"] == [0] * 10
    dialog.close()


def test_queue_dialog_emits_actions(qapp, tokens):
    dialog = music_ui.QueueDialog(tokens)
    played: list[int] = []
    removed: list[int] = []
    moved: list[tuple[int, int]] = []
    cleared: list[bool] = []
    dialog.play_requested.connect(played.append)
    dialog.remove_requested.connect(removed.append)
    dialog.move_requested.connect(lambda a, b: moved.append((a, b)))
    dialog.clear_requested.connect(lambda: cleared.append(True))

    paths = ["C:/a.mp3", "C:/b.mp3", "C:/c.mp3"]
    dialog.set_items(paths, ["A", "B", "C"], current_path=paths[1])
    assert dialog.list.count() == 3
    assert dialog.list.currentRow() == 1
    assert "3 tracks" in dialog.info.text()

    dialog._play()
    assert played == [1]
    dialog._remove()
    assert removed == [1]

    dialog.list.setCurrentRow(0)
    dialog._move(1)
    assert moved == [(0, 1)]
    assert dialog.list.currentRow() == 1

    dialog.clear_requested.emit()
    assert cleared
    dialog.close()


def test_controller_restores_state_and_queue(qapp, tmp_path, tokens):
    out = tmp_path / "downloads"
    out.mkdir()
    files = [
        write_wav(out / f"Track {index} [v{index:06d}].wav", 0.3)
        for index in range(3)
    ]
    config = FakeConfig(out)
    config_dir = tmp_path / "cfg"
    controller = music_ui.MusicController(
        config, config_dir, tokens, audio_enabled=False)

    controller.library.scan([str(out)], include_videos=False)
    controller.tab.refresh()
    assert controller.tab.table.rowCount() == 3

    controller.play_paths([str(path) for path in files], 1)
    assert norm_path(controller.queue.current_path or "") == norm_path(str(files[1]))
    assert norm_path(controller._current_path) == norm_path(str(files[1]))
    assert controller.player.title_label.text() != "Nothing playing"

    controller.set_volume(33)
    controller.set_speed(1.25)
    controller.set_shuffle(True)
    controller.cycle_repeat()
    assert controller.queue.repeat == "all"
    controller.set_sleep("end")
    assert controller.player.sleep_btn.text()

    state = controller._state_payload()
    assert state["volume"] == 33
    assert state["speed"] == 1.25
    assert state["shuffle"] is True
    assert state["repeat"] == "all"
    assert state["queue"]["items"]

    controller.shutdown()
    assert (config_dir / "music_player.json").is_file()

    restored = music_ui.MusicController(
        config, config_dir, tokens, audio_enabled=False)
    assert restored.queue.count == 3
    assert restored.queue.repeat == "all"
    assert restored.player.volume.value() == 33
    assert restored.player.speed == 1.25
    assert norm_path(restored._resume_path) == norm_path(str(files[1]))
    assert restored.player.title_label.text() != "Nothing playing"
    restored.shutdown()


def test_controller_settings_and_folders(qapp, tmp_path, tokens):
    out = tmp_path / "downloads"
    out.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    config = FakeConfig(out)
    controller = music_ui.MusicController(
        config, tmp_path / "cfg", tokens, audio_enabled=False)

    refreshes: list[bool] = []
    controller.refresh_library = lambda manual=False: refreshes.append(manual)

    config.data["music_crossfade"] = 4.0
    config.data["music_gapless"] = False
    config.data["music_replaygain"] = False
    controller.apply_settings()
    assert controller.engine.crossfade == 4.0
    assert controller.engine.gapless is False

    controller.add_folders([str(extra), str(out)])
    assert config.data["music_extra_folders"] == [str(extra)]
    assert refreshes == [True]

    controller.remove_folder(str(extra))
    assert config.data["music_extra_folders"] == []
    assert refreshes == [True, True]

    controller.shutdown()
