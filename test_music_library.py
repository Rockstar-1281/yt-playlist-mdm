"""Tests for the headless music library."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

import music_library as ml
from music_library import MusicLibrary, Track, norm_path, parse_track_name


def make_media(folder: Path, name: str, data: bytes = b"not-really-audio") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def make_library(tmp_path: Path) -> MusicLibrary:
    return MusicLibrary(tmp_path / "library.json", tmp_path / "covers")


@pytest.mark.parametrize("name, title, video_id", [
    ("My Song [abc123].mp3", "My Song", "abc123"),
    ("Artist - Track [dQw4w9WgXcQ].webm", "Artist - Track", "dQw4w9WgXcQ"),
    ("No id here.flac", "No id here", ""),
    ("  Padded  [x_y-z].m4a", "Padded", "x_y-z"),
])
def test_parse_track_name(name, title, video_id):
    assert parse_track_name(name) == (title, video_id)


def test_scan_audio_only_and_with_videos(tmp_path):
    root = tmp_path / "Downloads"
    folder = root / "My Playlist"
    make_media(folder, "First Song [vid1].mp3")
    make_media(folder, "Second Song [vid2].flac")
    make_media(folder, "A Clip [vid3].mp4")
    (folder / "notes.txt").write_text("ignore me", encoding="utf-8")
    (folder / ".hidden.mp3").write_bytes(b"x")

    library = make_library(tmp_path)
    tracks = library.scan([root], include_videos=False)
    assert len(tracks) == 2
    assert {track.title for track in tracks} == {"First Song", "Second Song"}
    assert all(track.folder == "My Playlist" for track in tracks)
    assert all(track.video_id for track in tracks)

    tracks = library.scan([root], include_videos=True)
    assert len(tracks) == 3
    clip = next(track for track in tracks if track.video_id == "vid3")
    assert clip.title == "A Clip"


def test_scan_dedupes_overlapping_sources(tmp_path):
    root = tmp_path / "Downloads"
    make_media(root / "P", "One [a].mp3")
    library = make_library(tmp_path)
    tracks = library.scan([root, root / "P"])
    assert len(tracks) == 1


def test_scan_reuses_cache_until_file_changes(tmp_path, monkeypatch):
    root = tmp_path / "Downloads"
    path = make_media(root, "Song [id].mp3")
    calls = []
    original = ml.read_metadata

    def counting(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(ml, "read_metadata", counting)
    library = make_library(tmp_path)
    library.scan([root])
    library.scan([root])
    assert len(calls) == 1

    time.sleep(0.01)
    path.write_bytes(b"changed and longer payload")
    library.scan([root])
    assert len(calls) == 2
    library.save()

    persisted = json.loads((tmp_path / "library.json").read_text(encoding="utf-8"))
    assert persisted["cache"]


def test_scan_progress_and_cancel(tmp_path):
    root = tmp_path / "Downloads"
    for index in range(3):
        make_media(root, f"Song {index} [id{index}].mp3")
    library = make_library(tmp_path)
    seen = []
    library.scan([root], progress=lambda done, total, path: seen.append((done, total)))
    assert seen == [(1, 3), (2, 3), (3, 3)]

    before = [track.path for track in library.all_tracks()]
    cancelled = threading.Event()
    cancelled.set()
    assert [track.path for track in library.scan([root], cancelled=cancelled)] == before
    assert library.count() == 3


def test_favorites_toggle_and_order(tmp_path):
    root = tmp_path / "Downloads"
    a = make_media(root, "A [a].mp3")
    b = make_media(root, "B [b].mp3")
    library = make_library(tmp_path)
    library.scan([root])
    assert library.toggle_favorite(a) is True
    assert library.toggle_favorite(b) is True
    assert library.is_favorite(a)
    assert [track.path for track in library.favorite_tracks()] == [str(b), str(a)]
    assert library.toggle_favorite(a) is False
    assert not library.is_favorite(a)


def test_playlists_crud_and_move(tmp_path):
    root = tmp_path / "Downloads"
    a = make_media(root, "A [a].mp3")
    b = make_media(root, "B [b].mp3")
    c = make_media(root, "C [c].mp3")
    library = make_library(tmp_path)
    library.scan([root])

    name = library.create_playlist("Road trip")
    assert name == "Road trip"
    assert library.create_playlist("Road trip") == "Road trip (2)"
    assert library.add_to_playlist(name, [a, b, c, a]) == 3
    assert library.add_to_playlist("missing", [a]) == 0
    assert [track.path for track in library.playlist_tracks(name)] == [
        str(a), str(b), str(c)]
    assert library.move_in_playlist(name, 0, 2)
    assert library.playlist_paths(name) == [str(b), str(c), str(a)]
    assert library.remove_from_playlist(name, b)
    assert library.playlist_paths(name) == [str(c), str(a)]
    assert library.rename_playlist(name, "Trip")
    assert library.playlist_names() == ["Road trip (2)", "Trip"]
    assert library.rename_playlist("Trip", "Road trip (2)") is False
    assert library.delete_playlist("Trip")
    assert library.delete_playlist("Trip") is False


def test_m3u_export_import_roundtrip(tmp_path):
    root = tmp_path / "Downloads"
    a = make_media(root, "A [a].mp3")
    b = make_media(root, "B [b].mp3")
    library = make_library(tmp_path)
    library.scan([root])
    name = library.create_playlist("Mix")
    library.add_to_playlist(name, [a, b])

    target = root / "mix.m3u"
    assert library.export_m3u(name, target) == 2
    text = target.read_text(encoding="utf-8")
    assert text.startswith("#EXTM3U")
    assert "A [a].mp3" in text

    imported, count = library.import_m3u(target, "Imported")
    assert count == 2
    assert imported == "Imported"
    assert library.playlist_paths("Imported") == [str(a), str(b)]


def test_mark_played_updates_recent_and_counts(tmp_path):
    root = tmp_path / "Downloads"
    a = make_media(root, "A [a].mp3")
    b = make_media(root, "B [b].mp3")
    library = make_library(tmp_path)
    library.scan([root])
    library.mark_played(a)
    library.mark_played(b)
    library.mark_played(a)
    assert [track.path for track in library.recent_tracks()] == [str(a), str(b)]
    assert library.play_count(a) == 2
    assert library.track(a).play_count == 2
    assert library.last_played(a) > 0


def test_state_roundtrip_and_cache_restore(tmp_path):
    root = tmp_path / "Downloads"
    a = make_media(root, "A [a].mp3")
    library = make_library(tmp_path)
    library.scan([root])
    library.mark_played(a)
    library.toggle_favorite(a)
    name = library.create_playlist("Fav")
    library.add_to_playlist(name, [a])
    library.save()

    reloaded = make_library(tmp_path)
    assert reloaded.is_favorite(a)
    assert reloaded.play_count(a) == 1
    assert reloaded.playlist_paths("Fav") == [str(a)]
    assert reloaded.count() == 0

    tracks = reloaded.scan([root])
    assert len(tracks) == 1
    assert tracks[0].play_count == 1

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "library.json").write_text("{not json", encoding="utf-8")
    assert make_library(broken).count() == 0


def test_cover_save_and_replaygain_parsing(tmp_path):
    class Image:
        data = b"\xff\xd8\xff\xe0fake-jpeg"
        mime_type = "image/jpeg"

    name = ml._save_cover(Image(), "key", 123.0, tmp_path / "covers")
    assert name.endswith(".jpg")
    assert (tmp_path / "covers" / name).read_bytes() == Image.data
    assert ml._save_cover(Image(), "key", 123.0, tmp_path / "covers") == name

    class Tag:
        other = {"replaygain_track_gain": "-7.50 dB"}

    assert ml.replaygain_from_tag(Tag()) == -7.5
    assert ml.replaygain_from_tag(object()) == 0.0


def test_track_display_helpers():
    track = Track(path="C:/x/a.mp3", title="Song", artist="", folder="Folder")
    assert track.display_artist == "Unknown artist"
    assert track.display_album == "Folder"
    assert "song" in track.search_blob()
    assert norm_path("C:/X/A.MP3") == norm_path("c:/x/a.mp3")
