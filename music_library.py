"""Local music library: scanning, tags, cover art and persistent state.

The library is intentionally Qt-free so it can be tested headlessly. It scans
the download folder (and any extra folders), reads tags with tinytag, falls
back to ``Title [video-id].ext`` file names, and caches results by path, mtime
and size so later scans are cheap.

Persisted in ``library.json`` next to the app config:
  cache      metadata per file (survives temporary unavailability)
  favorites  ordered list of paths
  playlists  name -> ordered list of paths
  recent     most recently played paths with timestamps
  plays      path -> {plays, last}
  version    schema version
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

try:
    from tinytag import TinyTag
except ImportError:  # pragma: no cover - reported as missing metadata
    TinyTag = None

LIBRARY_VERSION = 1

AUDIO_EXTENSIONS = frozenset({
    "aac", "aif", "aiff", "alac", "flac", "m4a", "mka", "mp3", "oga", "ogg",
    "opus", "wav", "wma",
})
VIDEO_EXTENSIONS = frozenset({
    "3gp", "avi", "m4v", "mkv", "mov", "mp4", "mpeg", "mpg", "webm", "wmv",
})
MEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS

_VIDEO_ID_RE = re.compile(r"\s*\[([^\[\]]+)\]\s*$")
_GAIN_RE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*dB", re.IGNORECASE)
_COVER_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


def norm_path(path) -> str:
    """Case-insensitive absolute key used for every path lookup."""
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return str(path).lower()


def parse_track_name(filename: str) -> tuple[str, str]:
    """Split ``Title [video-id].ext`` into title and video id."""
    stem = Path(str(filename)).stem.strip()
    match = _VIDEO_ID_RE.search(stem)
    if match:
        title = stem[: match.start()].strip()
        return (title or match.group(1)), match.group(1)
    return (stem or "Untitled"), ""


def is_audio(path) -> bool:
    return Path(str(path)).suffix.lower().lstrip(".") in AUDIO_EXTENSIONS


def is_media(path, include_videos: bool = True) -> bool:
    suffix = Path(str(path)).suffix.lower().lstrip(".")
    if suffix in AUDIO_EXTENSIONS:
        return True
    return include_videos and suffix in VIDEO_EXTENSIONS


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _parse_gain_db(value) -> float:
    match = _GAIN_RE.search(str(value or ""))
    if not match:
        return 0.0
    try:
        return max(-24.0, min(24.0, float(match.group(1))))
    except ValueError:
        return 0.0


def replaygain_from_tag(tag) -> float:
    """Read a ReplayGain track gain when the format exposes it."""
    for source in (getattr(tag, "other", None), getattr(tag, "__dict__", None)):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            lowered = str(key).lower()
            if "replaygain_track_gain" in lowered or "replay_gain_track_gain" in lowered:
                if isinstance(value, (list, tuple)):
                    value = value[0] if value else ""
                return _parse_gain_db(value)
    return 0.0


@dataclass
class Track:
    path: str
    title: str
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    genre: str = ""
    duration: float = 0.0
    track_no: int = 0
    year: int = 0
    folder: str = ""
    folder_path: str = ""
    video_id: str = ""
    cover: str = ""
    added_at: float = 0.0
    replaygain: float = 0.0
    mtime: float = 0.0
    size: int = 0
    play_count: int = 0
    last_played: float = 0.0
    missing: bool = False

    @property
    def display_artist(self) -> str:
        return self.artist or self.album_artist or "Unknown artist"

    @property
    def display_album(self) -> str:
        return self.album or self.folder or "Unknown album"

    def search_blob(self) -> str:
        return " ".join((
            self.title, self.artist, self.album, self.folder,
            Path(self.path).name,
        )).lower()


def _cover_extension(mime: str) -> str:
    cleaned = (mime or "").split(";")[0].strip().lower()
    return _COVER_EXTENSIONS.get(cleaned, ".img")


def _save_cover(image, key: str, mtime: float, cover_dir: Path) -> str:
    data = getattr(image, "data", None)
    if not data:
        return ""
    digest = hashlib.sha1(f"{key}|{mtime}".encode("utf-8", "replace")).hexdigest()[:24]
    name = digest + _cover_extension(getattr(image, "mime_type", "") or "")
    target = cover_dir / name
    try:
        if not target.is_file():
            cover_dir.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        return name
    except OSError:
        return ""


def read_metadata(path, cover_dir: Path, stat=None) -> dict:
    """Read tags for one file, with a filename fallback for untagged media."""
    path = Path(path)
    try:
        stat = stat or path.stat()
    except OSError:
        stat = None
    title, video_id = parse_track_name(path.name)
    entry = {
        "path": str(path),
        "title": title,
        "artist": "",
        "album": "",
        "album_artist": "",
        "genre": "",
        "duration": 0.0,
        "track_no": 0,
        "year": 0,
        "folder": path.parent.name or str(path.parent),
        "folder_path": str(path.parent),
        "video_id": video_id,
        "cover": "",
        "replaygain": 0.0,
        "added_at": time.time(),
        "mtime": float(getattr(stat, "st_mtime", 0.0)),
        "size": int(getattr(stat, "st_size", 0)),
    }
    if TinyTag is None:
        return entry
    try:
        tag = TinyTag.get(str(path), image=True)
    except Exception:  # noqa: BLE001 - malformed tags must not break a scan
        tag = None
    if tag is None:
        return entry
    entry["title"] = str(getattr(tag, "title", "") or title).strip() or title
    entry["artist"] = str(getattr(tag, "artist", "") or "").strip()
    entry["album"] = str(getattr(tag, "album", "") or "").strip()
    entry["album_artist"] = str(getattr(tag, "albumartist", "") or "").strip()
    entry["genre"] = str(getattr(tag, "genre", "") or "").strip()
    try:
        entry["duration"] = max(0.0, float(getattr(tag, "duration", 0) or 0))
    except (TypeError, ValueError):
        entry["duration"] = 0.0
    entry["track_no"] = _safe_int(getattr(tag, "track", 0))
    entry["year"] = _safe_int(getattr(tag, "year", 0))
    entry["replaygain"] = replaygain_from_tag(tag)
    images = getattr(tag, "images", None)
    try:
        image = getattr(images, "any", None) if images is not None else None
    except Exception:  # noqa: BLE001 - broken embedded art must not break scans
        image = None
    if image is not None:
        entry["cover"] = _save_cover(
            image, norm_path(path), entry["mtime"], cover_dir
        )
    return entry


def _walk_media(folder: Path, include_videos: bool, cancelled=None) -> list[Path]:
    found: list[Path] = []
    folder = Path(folder)
    try:
        if not folder.is_dir():
            return found
    except OSError:
        return found
    for root, dirs, files in os.walk(folder, onerror=lambda _e: None):
        if cancelled is not None and cancelled.is_set():
            break
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            if not is_media(name, include_videos=include_videos):
                continue
            found.append(Path(root) / name)
    return found


class MusicLibrary:
    def __init__(self, state_path: Path, cover_dir: Path) -> None:
        self.state_path = Path(state_path)
        self.cover_dir = Path(cover_dir)
        self._cache: dict[str, dict] = {}
        self._favorites: list[str] = []
        self._playlists: dict[str, list[str]] = {}
        self._recent: list[dict] = []
        self._plays: dict[str, dict] = {}
        self._tracks: dict[str, Track] = {}
        self.dirty = False
        self.load()

    # -- persistence -------------------------------------------------------
    def load(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        cache = raw.get("cache")
        if isinstance(cache, dict):
            self._cache = {
                norm_path(key): value for key, value in cache.items()
                if isinstance(value, dict) and value.get("path")
            }
        favorites = raw.get("favorites")
        if isinstance(favorites, list):
            self._favorites = self._dedupe_paths(favorites)
        playlists = raw.get("playlists")
        if isinstance(playlists, dict):
            self._playlists = {
                str(name): self._dedupe_paths(paths)
                for name, paths in playlists.items() if isinstance(paths, list)
            }
        recent = raw.get("recent")
        if isinstance(recent, list):
            self._recent = [
                item for item in recent
                if isinstance(item, dict) and item.get("path")
            ][:200]
        plays = raw.get("plays")
        if isinstance(plays, dict):
            self._plays = {
                norm_path(key): value for key, value in plays.items()
                if isinstance(value, dict)
            }

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": LIBRARY_VERSION,
            "cache": self._cache,
            "favorites": self._favorites,
            "playlists": self._playlists,
            "recent": self._recent,
            "plays": self._plays,
        }
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)
        self.dirty = False

    @staticmethod
    def _dedupe_paths(paths: Iterable) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for path in paths:
            text = str(path)
            key = norm_path(text)
            if text and key not in seen:
                seen.add(key)
                result.append(text)
        return result

    # -- scanning ----------------------------------------------------------
    def scan(
        self,
        folders: Iterable,
        include_videos: bool = False,
        progress: Optional[Callable[[int, int, str], None]] = None,
        cancelled=None,
    ) -> list[Track]:
        """Rebuild the available track list from ``folders``.

        Metadata already cached for an unchanged file is reused. Files that
        disappeared are removed from the active list but kept in the cache.
        """
        seen_roots: set[str] = set()
        files: list[Path] = []
        for raw in folders:
            folder = Path(raw)
            key = norm_path(folder)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            files.extend(_walk_media(folder, include_videos, cancelled))
        # The same file can be reachable through nested source folders.
        unique: list[Path] = []
        seen_files: set[str] = set()
        for path in files:
            key = norm_path(path)
            if key not in seen_files:
                seen_files.add(key)
                unique.append(path)
        total = len(unique)
        found: dict[str, Track] = {}
        for index, path in enumerate(unique, start=1):
            if cancelled is not None and cancelled.is_set():
                break
            key = norm_path(path)
            try:
                stat = path.stat()
            except OSError:
                continue
            cached = self._cache.get(key)
            cover_ok = True
            if cached and cached.get("cover"):
                cover_ok = (self.cover_dir / str(cached["cover"])).is_file()
            if (
                not cached
                or float(cached.get("mtime", 0)) != float(stat.st_mtime)
                or int(cached.get("size", -1)) != int(stat.st_size)
                or not cover_ok
            ):
                entry = read_metadata(path, self.cover_dir, stat)
                previous = self._cache.get(key) or {}
                entry["added_at"] = float(previous.get("added_at") or entry["added_at"])
                self._cache[key] = entry
            else:
                entry = cached
                entry["folder"] = path.parent.name or str(path.parent)
                entry["folder_path"] = str(path.parent)
            found[key] = self._entry_to_track(entry)
            if progress is not None:
                progress(index, total, str(path))
        self.dirty = True
        if cancelled is not None and cancelled.is_set():
            # A cancelled scan keeps the previous list; freshly read metadata
            # stays cached for the next attempt.
            return self.all_tracks()
        self._tracks = found
        return self.all_tracks()

    def _entry_to_track(self, entry: dict) -> Track:
        key = norm_path(entry.get("path", ""))
        plays = self._plays.get(key, {})
        return Track(
            path=str(entry.get("path", "")),
            title=str(entry.get("title") or "Untitled"),
            artist=str(entry.get("artist") or ""),
            album=str(entry.get("album") or ""),
            album_artist=str(entry.get("album_artist") or ""),
            genre=str(entry.get("genre") or ""),
            duration=float(entry.get("duration") or 0.0),
            track_no=int(entry.get("track_no") or 0),
            year=int(entry.get("year") or 0),
            folder=str(entry.get("folder") or ""),
            folder_path=str(entry.get("folder_path") or ""),
            video_id=str(entry.get("video_id") or ""),
            cover=str(entry.get("cover") or ""),
            added_at=float(entry.get("added_at") or 0.0),
            replaygain=float(entry.get("replaygain") or 0.0),
            mtime=float(entry.get("mtime") or 0.0),
            size=int(entry.get("size") or 0),
            play_count=int(plays.get("plays") or 0),
            last_played=float(plays.get("last") or 0.0),
        )

    # -- queries -----------------------------------------------------------
    def all_tracks(self) -> list[Track]:
        return sorted(self._tracks.values(), key=lambda track: (
            track.artist.lower(), track.album.lower(), track.track_no,
            track.title.lower(), track.path.lower(),
        ))

    def track(self, path) -> Optional[Track]:
        return self._tracks.get(norm_path(path))

    def count(self) -> int:
        return len(self._tracks)

    def total_duration(self) -> float:
        return sum(track.duration for track in self._tracks.values())

    def folders(self) -> dict[str, list[Track]]:
        groups: dict[str, list[Track]] = {}
        for track in self._tracks.values():
            groups.setdefault(track.folder_path, []).append(track)
        for tracks in groups.values():
            tracks.sort(key=lambda track: (
                track.track_no, track.title.lower(), track.path.lower()))
        return dict(sorted(groups.items(), key=lambda item: item[0].lower()))

    def cover_file(self, track: Track) -> Optional[Path]:
        if not track.cover:
            return None
        path = self.cover_dir / track.cover
        try:
            return path if path.is_file() else None
        except OSError:
            return None

    def set_cover(self, path, name: str) -> bool:
        """Attach a downloaded cover file name to a cached track."""
        key = norm_path(path)
        entry = self._cache.get(key)
        if entry is None:
            return False
        entry["cover"] = str(name or "")
        track = self._tracks.get(key)
        if track is not None:
            track.cover = str(name or "")
        self.dirty = True
        return True

    # -- favorites ---------------------------------------------------------
    def is_favorite(self, path) -> bool:
        key = norm_path(path)
        return any(norm_path(item) == key for item in self._favorites)

    def set_favorite(self, path, value: bool) -> None:
        text = str(path)
        key = norm_path(text)
        present = any(norm_path(item) == key for item in self._favorites)
        if value and not present:
            self._favorites.insert(0, text)
            self.dirty = True
        elif not value and present:
            self._favorites = [
                item for item in self._favorites if norm_path(item) != key
            ]
            self.dirty = True

    def toggle_favorite(self, path) -> bool:
        value = not self.is_favorite(path)
        self.set_favorite(path, value)
        return value

    def favorite_tracks(self) -> list[Track]:
        return [
            track for track in (self.track(path) for path in self._favorites)
            if track is not None
        ]

    # -- recent / plays ----------------------------------------------------
    def mark_played(self, path) -> None:
        text = str(path)
        key = norm_path(text)
        now = time.time()
        self._recent = [
            item for item in self._recent if norm_path(item.get("path", "")) != key
        ]
        self._recent.insert(0, {"path": text, "at": now})
        self._recent = self._recent[:200]
        entry = self._plays.setdefault(key, {"plays": 0, "last": 0.0})
        entry["plays"] = int(entry.get("plays") or 0) + 1
        entry["last"] = now
        track = self._tracks.get(key)
        if track is not None:
            track.play_count = int(entry["plays"])
            track.last_played = now
        self.dirty = True

    def recent_tracks(self, limit: int = 100) -> list[Track]:
        tracks: list[Track] = []
        for item in self._recent[:max(0, limit)]:
            track = self.track(item.get("path", ""))
            if track is not None:
                tracks.append(track)
        return tracks

    def play_count(self, path) -> int:
        return int((self._plays.get(norm_path(path)) or {}).get("plays") or 0)

    def last_played(self, path) -> float:
        return float((self._plays.get(norm_path(path)) or {}).get("last") or 0)

    # -- playlists ---------------------------------------------------------
    def playlist_names(self) -> list[str]:
        return sorted(self._playlists)

    def playlist_paths(self, name: str) -> list[str]:
        return list(self._playlists.get(name, []))

    def playlist_tracks(self, name: str) -> list[Track]:
        tracks: list[Track] = []
        for path in self._playlists.get(name, []):
            track = self.track(path)
            if track is not None:
                tracks.append(track)
        return tracks

    def create_playlist(self, name: str) -> str:
        base = (name or "").strip() or "New playlist"
        candidate = base
        index = 2
        while candidate in self._playlists:
            candidate = f"{base} ({index})"
            index += 1
        self._playlists[candidate] = []
        self.dirty = True
        return candidate

    def rename_playlist(self, old: str, new: str) -> bool:
        old = str(old)
        new = (new or "").strip()
        if old not in self._playlists or not new or new == old:
            return False
        if new in self._playlists:
            return False
        self._playlists = {
            (new if name == old else name): paths
            for name, paths in self._playlists.items()
        }
        self.dirty = True
        return True

    def delete_playlist(self, name: str) -> bool:
        if name not in self._playlists:
            return False
        del self._playlists[name]
        self.dirty = True
        return True

    def add_to_playlist(self, name: str, paths: Iterable) -> int:
        if name not in self._playlists:
            return 0
        existing = {norm_path(path) for path in self._playlists[name]}
        added = 0
        for path in paths:
            text = str(path)
            key = norm_path(text)
            if key and key not in existing:
                self._playlists[name].append(text)
                existing.add(key)
                added += 1
        if added:
            self.dirty = True
        return added

    def remove_from_playlist(self, name: str, path) -> bool:
        if name not in self._playlists:
            return False
        key = norm_path(path)
        before = len(self._playlists[name])
        self._playlists[name] = [
            item for item in self._playlists[name] if norm_path(item) != key
        ]
        changed = len(self._playlists[name]) != before
        self.dirty = self.dirty or changed
        return changed

    def move_in_playlist(self, name: str, from_index: int, to_index: int) -> bool:
        paths = self._playlists.get(name)
        if paths is None:
            return False
        if not (0 <= from_index < len(paths) and 0 <= to_index < len(paths)):
            return False
        if from_index == to_index:
            return False
        item = paths.pop(from_index)
        paths.insert(to_index, item)
        self.dirty = True
        return True

    def export_m3u(self, name: str, target) -> int:
        tracks = self.playlist_tracks(name)
        target = Path(target)
        lines = ["#EXTM3U"]
        for track in tracks:
            artist = track.artist or track.album_artist or "Unknown artist"
            lines.append(
                f"#EXTINF:{int(round(track.duration))},{artist} - {track.title}"
            )
            try:
                relative = os.path.relpath(track.path, target.parent)
                if relative.startswith(".."):
                    lines.append(track.path)
                else:
                    lines.append(relative.replace("\\", "/"))
            except ValueError:
                lines.append(track.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return len(tracks)

    def import_m3u(self, source, name: Optional[str] = None) -> tuple[str, int]:
        source = Path(source)
        raw = source.read_text(encoding="utf-8-sig", errors="replace")
        paths: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            candidate = Path(line)
            if not candidate.is_absolute():
                candidate = (source.parent / candidate).resolve()
            if candidate.is_file():
                paths.append(str(candidate))
        target_name = self.create_playlist(name or source.stem or "Imported playlist")
        count = self.add_to_playlist(target_name, paths)
        return target_name, count
