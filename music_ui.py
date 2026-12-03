"""Music player interface: library tab, player bar, dialogs and controller.

The heavy lifting lives in ``music_library`` (metadata), ``music_queue``
(ordering) and ``audio_engine`` (decoding/mixing). This module only wires them
to widgets and persists playback state.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, QPoint, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QFont,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSlider,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from audio_engine import AudioEngine, EQ_FREQS, MAX_CROSSFADE, default_ffmpeg_path
from music_library import MusicLibrary, Track, is_media, norm_path, parse_track_name
from music_queue import PlaybackQueue
from ui_icons import set_button_icon

NAV_ROLE = int(Qt.ItemDataRole.UserRole)
NAV_VALUE_ROLE = NAV_ROLE + 1
PATH_ROLE = int(Qt.ItemDataRole.UserRole)

EQ_PRESETS = {
    "Flat": [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    "Rock": [4, 3, 2, 0, -1, -1, 0, 2, 3, 4],
    "Pop": [2, 1, 0, 1, 2, 2, 1, 0, 1, 2],
    "Jazz": [3, 2, 1, 2, -1, -1, 0, 1, 2, 3],
    "Classical": [2, 1, 0, 0, 0, 0, -1, -1, -2, -3],
    "Bass boost": [6, 5, 4, 2, 0, 0, 0, 0, 0, 0],
    "Vocal": [-2, -1, 0, 1, 3, 4, 3, 1, 0, -1],
    "Electronic": [5, 4, 1, 0, -2, 2, 1, 0, 3, 4],
    "Late night": [2, 1, 0, 0, -1, -2, -2, -1, 0, 1],
}


def format_time(value) -> str:
    try:
        total = int(round(float(value or 0)))
    except (TypeError, ValueError):
        total = 0
    total = max(0, total)
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def elide(text: str, limit: int) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def placeholder_cover(size: int, tokens: dict) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(QColor(tokens.get("surface_raised", "#242424")))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(0, 0, size, size, 9, 9)
    painter.setPen(QColor(tokens.get("muted", "#9CA3AF")))
    font = QFont()
    font.setBold(True)
    font.setPointSize(max(9, size // 3))
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "♪")
    painter.end()
    return pixmap


def scaled_cover(pixmap: QPixmap, size: int) -> QPixmap:
    return pixmap.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )


class _DropTable(QTableWidget):
    dropped = pyqtSignal(list)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt naming
        paths = [
            url.toLocalFile() for url in event.mimeData().urls()
            if url.isLocalFile() and url.toLocalFile()
        ]
        if not paths:
            super().dropEvent(event)
            return
        self.dropped.emit(paths)
        event.acceptProposedAction()


class MusicTab(QWidget):
    play_requested = pyqtSignal(list, int)
    shuffle_requested = pyqtSignal(list)
    queue_requested = pyqtSignal(list, bool)
    favorite_toggled = pyqtSignal(str)
    add_folder_requested = pyqtSignal()
    remove_folder_requested = pyqtSignal(str)
    import_m3u_requested = pyqtSignal()
    new_playlist_requested = pyqtSignal()
    rename_playlist_requested = pyqtSignal(str)
    delete_playlist_requested = pyqtSignal(str)
    export_playlist_requested = pyqtSignal(str)
    add_to_playlist_requested = pyqtSignal(str, list)
    remove_from_playlist_requested = pyqtSignal(str, str)
    rescan_requested = pyqtSignal()
    cancel_scan_requested = pyqtSignal()
    show_in_folder_requested = pyqtSignal(str)
    files_dropped = pyqtSignal(list)
    folders_dropped = pyqtSignal(list)

    def __init__(self, library: MusicLibrary, tokens: dict, parent=None) -> None:
        super().__init__(parent)
        self.library = library
        self._tokens = dict(tokens)
        self._view_kind = "view"
        self._view_value = "library"
        self._tracks: list[Track] = []
        self._scanning = False
        self._build_ui()
        self.apply_theme(tokens)
        self.refresh()

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        sidebar = QFrame()
        sidebar.setObjectName("musicSidebar")
        sidebar.setFixedWidth(212)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(8, 10, 8, 8)
        side.setSpacing(6)
        title = QLabel("Music")
        title.setObjectName("musicSideTitle")
        side.addWidget(title)

        self.nav = QListWidget()
        self.nav.setObjectName("musicNav")
        self.nav.setFrameShape(QFrame.Shape.NoFrame)
        self.nav.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.nav.customContextMenuRequested.connect(self._show_nav_menu)
        self.nav.currentItemChanged.connect(self._on_nav_changed)
        side.addWidget(self.nav, 1)

        side_buttons = QHBoxLayout()
        side_buttons.setSpacing(4)
        add_folder = QPushButton("+ Folder")
        add_folder.setObjectName("ghost")
        add_folder.setToolTip("Add a folder that contains music")
        add_folder.clicked.connect(self.add_folder_requested)
        import_btn = QPushButton("M3U")
        import_btn.setObjectName("ghost")
        import_btn.setToolTip("Import an M3U playlist")
        import_btn.clicked.connect(self.import_m3u_requested)
        new_list = QPushButton("+ List")
        new_list.setObjectName("ghost")
        new_list.setToolTip("Create a playlist")
        new_list.clicked.connect(self.new_playlist_requested)
        side_buttons.addWidget(add_folder)
        side_buttons.addWidget(import_btn)
        side_buttons.addWidget(new_list)
        side.addLayout(side_buttons)
        layout.addWidget(sidebar)

        content = QVBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.title_label = QLabel("Library")
        self.title_label.setObjectName("musicTitle")
        self.count_label = QLabel("")
        self.count_label.setObjectName("musicCount")
        top.addWidget(self.title_label)
        top.addWidget(self.count_label)
        top.addStretch(1)
        self.play_all_btn = QPushButton("Play all")
        self.play_all_btn.setObjectName("ghost")
        self.play_all_btn.clicked.connect(self._play_all)
        self.shuffle_btn = QPushButton("Shuffle")
        self.shuffle_btn.setObjectName("ghost")
        self.shuffle_btn.clicked.connect(self._shuffle_all)
        self.scan_btn = QPushButton("Scan")
        self.scan_btn.setObjectName("ghost")
        self.scan_btn.setToolTip("Rescan the download folder and extra music folders")
        self.scan_btn.clicked.connect(self.rescan_requested)
        self.cancel_scan_btn = QPushButton("Cancel")
        self.cancel_scan_btn.setObjectName("danger")
        self.cancel_scan_btn.clicked.connect(self.cancel_scan_requested)
        self.cancel_scan_btn.hide()
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("search")
        self.search_edit.setPlaceholderText("Search music…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(190)
        self.search_edit.setMaximumWidth(290)
        self.search_edit.textChanged.connect(self._rebuild_table)
        top.addWidget(self.play_all_btn)
        top.addWidget(self.shuffle_btn)
        top.addWidget(self.scan_btn)
        top.addWidget(self.cancel_scan_btn)
        top.addWidget(self.search_edit)
        content.addLayout(top)

        self.scan_bar = QProgressBar()
        self.scan_bar.setTextVisible(False)
        self.scan_bar.setFixedHeight(4)
        self.scan_bar.hide()
        content.addWidget(self.scan_bar)

        self.table = _DropTable(0, 5)
        self.table.setHorizontalHeaderLabels(["", "Title", "Artist", "Album", "Time"])
        self.table.setAccessibleName("Music library")
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.verticalHeader().setMinimumSectionSize(32)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setCornerButtonEnabled(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setWordWrap(False)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_menu)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.dropped.connect(self._on_dropped)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionsClickable(False)
        header.setMinimumHeight(36)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 36)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 180)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 160)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 64)
        content.addWidget(self.table, 1)

        self.status_label = QLabel("")
        self.status_label.setObjectName("musicCount")
        content.addWidget(self.status_label)
        layout.addLayout(content, 1)

    # -- navigation --------------------------------------------------------
    def _add_nav_item(
        self,
        label: str,
        kind: str = "",
        value: str = "",
        count: Optional[int] = None,
        header: bool = False,
    ) -> None:
        text = label if count is None else f"{label}   {count}"
        item = QListWidgetItem(text)
        if header:
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            item.setForeground(QColor(self._tokens.get("faint", "#6B7280")))
            font = item.font()
            font.setPointSize(max(7, font.pointSize() - 2))
            font.setBold(True)
            item.setFont(font)
            item.setData(NAV_ROLE, "")
        else:
            item.setData(NAV_ROLE, kind)
            item.setData(NAV_VALUE_ROLE, value)
            item.setToolTip(value)
        self.nav.addItem(item)

    def refresh_nav(self) -> None:
        kind, value = self._view_kind, self._view_value
        self.nav.blockSignals(True)
        try:
            self.nav.clear()
            self._add_nav_item("Library", "view", "library", self.library.count())
            self._add_nav_item(
                "Favorites", "view", "favorites", len(self.library.favorite_tracks()))
            self._add_nav_item(
                "Recently played", "view", "recent", len(self.library.recent_tracks(200)))
            self._add_nav_item("PLAYLISTS", header=True)
            names = self.library.playlist_names()
            for name in names:
                self._add_nav_item(
                    elide(name, 22), "playlist", name, len(self.library.playlist_paths(name)))
            self._add_nav_item("FOLDERS", header=True)
            for folder_path, tracks in self.library.folders().items():
                label = Path(folder_path).name or folder_path
                self._add_nav_item(
                    elide(label, 22), "folder", folder_path, len(tracks))
            selected = None
            for row in range(self.nav.count()):
                item = self.nav.item(row)
                if item.data(NAV_ROLE) == kind and item.data(NAV_VALUE_ROLE) == value:
                    selected = item
                    break
            if selected is None:
                for row in range(self.nav.count()):
                    item = self.nav.item(row)
                    if item.data(NAV_ROLE):
                        selected = item
                        break
            if selected is not None:
                self.nav.setCurrentItem(selected)
                kind = selected.data(NAV_ROLE) or "view"
                value = selected.data(NAV_VALUE_ROLE) or "library"
        finally:
            self.nav.blockSignals(False)
        self._view_kind, self._view_value = kind, value

    def _on_nav_changed(self, current, _previous=None) -> None:
        if current is None:
            return
        kind = current.data(NAV_ROLE)
        if not kind:
            return
        self._view_kind = str(kind)
        self._view_value = str(current.data(NAV_VALUE_ROLE) or "")
        self._rebuild_table()

    # -- data --------------------------------------------------------------
    def refresh(self) -> None:
        self.refresh_nav()
        self._rebuild_table()

    def _source_tracks(self) -> list[Track]:
        kind = self._view_kind
        if kind == "playlist":
            return self.library.playlist_tracks(self._view_value)
        if kind == "folder":
            key = norm_path(self._view_value)
            return [
                track for track in self.library.all_tracks()
                if norm_path(track.folder_path) == key
            ]
        if kind == "view" and self._view_value == "favorites":
            return self.library.favorite_tracks()
        if kind == "view" and self._view_value == "recent":
            return self.library.recent_tracks(200)
        return self.library.all_tracks()

    def _view_title(self) -> str:
        kind = self._view_kind
        if kind == "playlist":
            return self._view_value or "Playlist"
        if kind == "folder":
            return Path(self._view_value).name or "Folder"
        return {
            "favorites": "Favorites",
            "recent": "Recently played",
        }.get(self._view_value, "Library")

    def _rebuild_table(self, *_args) -> None:
        tracks = self._source_tracks()
        query = self.search_edit.text().strip().lower()
        if query:
            tracks = [track for track in tracks if query in track.search_blob()]
        self._tracks = tracks
        self.title_label.setText(self._view_title())
        total = sum(track.duration for track in tracks)
        self.count_label.setText(
            f"{len(tracks)} track{'s' if len(tracks) != 1 else ''} · {format_time(total)}"
        )
        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        try:
            self.table.clearContents()
            self.table.setRowCount(len(tracks))
            for row, track in enumerate(tracks):
                favorite = self.library.is_favorite(track.path)
                heart = QTableWidgetItem("♥" if favorite else "♡")
                heart.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                heart.setForeground(QColor(
                    self._tokens.get("red" if favorite else "faint", "#6B7280")))
                heart.setData(PATH_ROLE, track.path)
                heart.setToolTip(
                    "Remove from favorites" if favorite else "Add to favorites")
                title = QTableWidgetItem(track.title or Path(track.path).name)
                title.setData(PATH_ROLE, track.path)
                title.setToolTip(track.path)
                artist = QTableWidgetItem(track.display_artist)
                artist.setToolTip(track.display_artist)
                album = QTableWidgetItem(track.display_album)
                album.setToolTip(track.display_album)
                duration = QTableWidgetItem(format_time(track.duration))
                duration.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                for column, item in enumerate(
                    (heart, title, artist, album, duration)
                ):
                    self.table.setItem(row, column, item)
        finally:
            self.table.blockSignals(False)
            self.table.setUpdatesEnabled(True)
        if not tracks:
            if query:
                message = "No tracks match your search."
            elif self.library.count() == 0:
                message = "No music yet. Scan your download folder or add a folder."
            else:
                message = "Nothing here yet."
        else:
            message = f"{self.library.count()} tracks in your library"
        self.status_label.setText(message)

    def _track_at(self, row: int) -> Optional[Track]:
        if 0 <= row < len(self._tracks):
            return self._tracks[row]
        return None

    def _selected_tracks(self) -> list[Track]:
        rows = sorted(
            {index.row() for index in self.table.selectionModel().selectedRows()})
        if not rows:
            row = self.table.currentRow()
            if row >= 0:
                rows = [row]
        return [track for track in (self._track_at(row) for row in rows) if track]

    # -- actions -----------------------------------------------------------
    def _play_all(self) -> None:
        paths = [track.path for track in self._tracks]
        if paths:
            self.play_requested.emit(paths, 0)

    def _shuffle_all(self) -> None:
        paths = [track.path for track in self._tracks]
        if paths:
            self.shuffle_requested.emit(paths)

    def _on_cell_clicked(self, row: int, column: int) -> None:
        if column != 0:
            return
        track = self._track_at(row)
        if track is not None:
            self.favorite_toggled.emit(track.path)

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        if column == 0:
            return
        paths = [track.path for track in self._tracks]
        if 0 <= row < len(self._tracks) and paths:
            self.play_requested.emit(paths, row)

    def _on_dropped(self, paths: list) -> None:
        folders = [path for path in paths if Path(path).is_dir()]
        files = [path for path in paths if Path(path).is_file() and is_media(path)]
        if folders:
            self.folders_dropped.emit(folders)
        if files:
            self.files_dropped.emit(files)

    def _show_table_menu(self, pos: QPoint) -> None:
        row = self.table.rowAt(pos.y())
        if row >= 0 and row not in {
            index.row() for index in self.table.selectionModel().selectedRows()
        }:
            self.table.clearSelection()
            self.table.selectRow(row)
        tracks = self._selected_tracks()
        if not tracks:
            return
        paths = [track.path for track in tracks]
        menu = QMenu(self)

        play = menu.addAction("Play")
        play.triggered.connect(
            lambda: self.play_requested.emit(
                [track.path for track in self._tracks],
                self.table.currentRow() if self.table.currentRow() >= 0 else 0,
            )
        )
        play_next = menu.addAction("Play next")
        play_next.triggered.connect(lambda: self.queue_requested.emit(paths, True))
        queue = menu.addAction("Add to queue")
        queue.triggered.connect(lambda: self.queue_requested.emit(paths, False))
        menu.addSeparator()

        add_menu = menu.addMenu("Add to playlist")
        names = self.library.playlist_names()
        if names:
            for name in names:
                action = add_menu.addAction(name)
                action.triggered.connect(
                    lambda _checked=False, target=name: self.add_to_playlist_requested.emit(
                        target, paths)
                )
        else:
            add_menu.addAction("No playlists yet").setEnabled(False)
        add_menu.addSeparator()
        add_menu.addAction("New playlist…").triggered.connect(
            self.new_playlist_requested)

        if self._view_kind == "playlist" and self._view_value:
            remove = menu.addAction("Remove from this playlist")
            remove.triggered.connect(
                lambda: [
                    self.remove_from_playlist_requested.emit(
                        self._view_value, track.path)
                    for track in tracks
                ]
            )
        menu.addSeparator()
        first = tracks[0]
        favorite = menu.addAction(
            "Remove from favorites"
            if self.library.is_favorite(first.path)
            else "Add to favorites"
        )
        favorite.triggered.connect(lambda: self.favorite_toggled.emit(first.path))
        show = menu.addAction("Show in Explorer")
        show.triggered.connect(
            lambda: self.show_in_folder_requested.emit(first.path))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _show_nav_menu(self, pos: QPoint) -> None:
        item = self.nav.itemAt(pos)
        menu = QMenu(self)
        if item is not None and item.data(NAV_ROLE) == "playlist":
            name = str(item.data(NAV_VALUE_ROLE))
            play = menu.addAction("Play playlist")
            play.triggered.connect(
                lambda: self.play_requested.emit(
                    self.library.playlist_paths(name), 0))
            shuffle = menu.addAction("Shuffle playlist")
            shuffle.triggered.connect(
                lambda: self.shuffle_requested.emit(
                    self.library.playlist_paths(name)))
            menu.addSeparator()
            rename = menu.addAction("Rename…")
            rename.triggered.connect(
                lambda: self.rename_playlist_requested.emit(name))
            export = menu.addAction("Export M3U…")
            export.triggered.connect(
                lambda: self.export_playlist_requested.emit(name))
            delete = menu.addAction("Delete")
            delete.triggered.connect(
                lambda: self.delete_playlist_requested.emit(name))
        elif item is not None and item.data(NAV_ROLE) == "folder":
            folder = str(item.data(NAV_VALUE_ROLE))
            play = menu.addAction("Play folder")
            play.triggered.connect(
                lambda: self.play_requested.emit(
                    [track.path for track in self.library.all_tracks()
                     if norm_path(track.folder_path) == norm_path(folder)], 0))
            menu.addSeparator()
            open_folder = menu.addAction("Open folder")
            open_folder.triggered.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
            remove = menu.addAction("Remove folder from library")
            remove.triggered.connect(
                lambda: self.remove_folder_requested.emit(folder))
        else:
            menu.addAction("Rescan library").triggered.connect(self.rescan_requested)
        menu.exec(self.nav.viewport().mapToGlobal(pos))

    # -- scan feedback -----------------------------------------------------
    def set_scanning(self, active: bool) -> None:
        self._scanning = bool(active)
        self.scan_btn.setVisible(not self._scanning)
        self.cancel_scan_btn.setVisible(self._scanning)
        self.scan_bar.setVisible(self._scanning)
        if self._scanning:
            self.scan_bar.setRange(0, 0)
        else:
            self.scan_bar.setRange(0, 100)
            self.scan_bar.setValue(0)
            self.status_label.setText(f"{self.library.count()} tracks in your library")

    def set_scan_progress(self, done: int, total: int, current: str) -> None:
        if not self._scanning:
            return
        if total > 0:
            self.scan_bar.setRange(0, total)
            self.scan_bar.setValue(min(done, total))
        name = Path(current).name if current else ""
        self.status_label.setText(
            f"Scanning {done}/{total}…  {elide(name, 48)}"
            if total else "Scanning your music folders…"
        )

    # -- theme -------------------------------------------------------------
    def apply_theme(self, tokens: dict) -> None:
        self._tokens = dict(tokens)
        self.setStyleSheet(f"""
QFrame#musicSidebar {{
    background-color: {tokens['surface']};
    border: 1px solid {tokens['border']};
    border-radius: 10px;
}}
QLabel#musicSideTitle {{
    font-size: 16px; font-weight: 700; color: {tokens['text']};
    padding: 2px 4px;
}}
QListWidget#musicNav {{
    background: transparent; border: none; outline: none;
}}
QListWidget#musicNav::item {{
    padding: 6px 8px; border-radius: 6px; color: {tokens['muted']};
}}
QListWidget#musicNav::item:selected {{
    background-color: {tokens['selection']}; color: {tokens['text']};
}}
QListWidget#musicNav::item:hover {{ background-color: {tokens['hover']}; }}
QLabel#musicTitle {{ font-size: 18px; font-weight: 700; }}
QLabel#musicCount {{ color: {tokens['muted']}; font-size: 12px; }}
""")
        if self._tracks:
            self._rebuild_table()
def player_stylesheet(tokens: dict) -> str:
    return f"""
QFrame#playerBar, QFrame#miniPlayer {{
    background-color: {tokens['surface']};
    border: 1px solid {tokens['border']};
    border-radius: 10px;
}}
QLabel#playerTitle {{ font-weight: 700; font-size: 13px; }}
QLabel#playerArtist {{ color: {tokens['muted']}; font-size: 11px; }}
QLabel#playerTime {{ color: {tokens['muted']}; font-size: 10px; }}
QPushButton#playerButton {{
    background: transparent; border: none; color: {tokens['muted']};
    border-radius: 7px; padding: 2px; font-size: 15px;
}}
QPushButton#playerButton:hover {{ background-color: {tokens['hover']}; color: {tokens['text']}; }}
QPushButton#playerButton:focus {{ border: 1px solid {tokens['focus']}; }}
QPushButton#playerButton[active="true"] {{ color: {tokens['success_text']}; }}
QPushButton#playerPlay {{
    background-color: {tokens['emerald']}; color: {tokens['on_emerald']};
    border: none; border-radius: 19px; font-size: 15px; font-weight: 700;
}}
QPushButton#playerPlay:hover {{ background-color: {tokens['emerald_hover']}; }}
QPushButton#playerPlay:focus {{ border: 2px solid {tokens['focus']}; }}
QSlider#playerSlider::groove:horizontal, QSlider#volumeSlider::groove:horizontal {{
    background: {tokens['border_strong']}; height: 4px; border-radius: 2px;
}}
QSlider#playerSlider:focus, QSlider#volumeSlider:focus {{
    border: 1px solid {tokens['focus']}; border-radius: 6px;
}}
QSlider#playerSlider::sub-page:horizontal, QSlider#volumeSlider::sub-page:horizontal {{
    background: {tokens['success_text']}; border-radius: 2px;
}}
QSlider#playerSlider::handle:horizontal, QSlider#volumeSlider::handle:horizontal {{
    background: {tokens['text']}; width: 10px; height: 10px;
    margin: -4px 0; border-radius: 5px;
}}
QSlider#playerSlider::handle:horizontal:hover, QSlider#volumeSlider::handle:horizontal:hover {{
    background: {tokens['emerald_hover']};
}}
"""


class _ClickSlider(QSlider):
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.maximum() > self.minimum()
        ):
            ratio = event.position().x() / max(1, self.width())
            self.blockSignals(True)
            self.setValue(
                self.minimum()
                + int(ratio * (self.maximum() - self.minimum()))
            )
            self.blockSignals(False)
        super().mousePressEvent(event)


class PlayerBar(QFrame):
    play_pause = pyqtSignal()
    next_requested = pyqtSignal()
    previous_requested = pyqtSignal()
    seek_requested = pyqtSignal(float)
    volume_changed = pyqtSignal(int)
    shuffle_toggled = pyqtSignal(bool)
    repeat_requested = pyqtSignal()
    speed_requested = pyqtSignal(float)
    sleep_requested = pyqtSignal(object)
    equalizer_requested = pyqtSignal()
    queue_requested = pyqtSignal()
    mini_requested = pyqtSignal()

    def __init__(self, tokens: dict, parent=None) -> None:
        super().__init__(parent)
        self._tokens = dict(tokens)
        self._duration = 0.0
        self._seeking = False
        self._state = "stopped"
        self._sleep_label = ""
        self._shuffle = False
        self._repeat = "off"
        self._speed = 1.0
        self._volume = 100
        self._cover_pixmap: Optional[QPixmap] = None
        self.setObjectName("playerBar")
        self.setMinimumHeight(82)
        self._build_ui()
        self.apply_theme(tokens)

    def _build_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(12)

        left = QWidget()
        left.setMinimumWidth(190)
        left.setMaximumWidth(300)
        left_layout = QHBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(9)
        self.cover = QLabel()
        self.cover.setFixedSize(52, 52)
        self.cover.setScaledContents(True)
        self.cover.setPixmap(placeholder_cover(52, self._tokens))
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title_label = QLabel("Nothing playing")
        self.title_label.setObjectName("playerTitle")
        self.artist_label = QLabel("Choose a track from the Music tab")
        self.artist_label.setObjectName("playerArtist")
        text.addWidget(self.title_label)
        text.addWidget(self.artist_label)
        left_layout.addWidget(self.cover)
        left_layout.addLayout(text, 1)
        layout.addWidget(left)

        center = QVBoxLayout()
        center.setSpacing(2)
        controls = QHBoxLayout()
        controls.setSpacing(4)
        controls.addStretch(1)
        self.shuffle_btn = self._icon_button("shuffle", "Shuffle", 30)
        self.shuffle_btn.clicked.connect(
            lambda: self.shuffle_toggled.emit(not self._shuffle))
        self.prev_btn = self._icon_button("previous", "Previous", 32)
        self.prev_btn.clicked.connect(self.previous_requested)
        self.play_btn = self._icon_button(
            "play", "Play", 38, "playerPlay", self._tokens["on_emerald"], 22)
        self.play_btn.clicked.connect(self.play_pause)
        self.next_btn = self._icon_button("next", "Next", 32)
        self.next_btn.clicked.connect(self.next_requested)
        self.repeat_btn = self._icon_button("repeat", "Repeat: off", 30)
        self.repeat_btn.clicked.connect(self.repeat_requested)
        for button in (
            self.shuffle_btn, self.prev_btn, self.play_btn,
            self.next_btn, self.repeat_btn,
        ):
            controls.addWidget(button)
        controls.addStretch(1)
        center.addLayout(controls)

        seek_row = QHBoxLayout()
        seek_row.setSpacing(7)
        self.elapsed_label = QLabel("0:00")
        self.elapsed_label.setObjectName("playerTime")
        self.elapsed_label.setFixedWidth(40)
        self.elapsed_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.seek = _ClickSlider(Qt.Orientation.Horizontal)
        self.seek.setObjectName("playerSlider")
        self.seek.setAccessibleName("Playback position")
        self.seek.setRange(0, 0)
        self.seek.sliderPressed.connect(self._seek_pressed)
        self.seek.sliderReleased.connect(self._seek_released)
        self.seek.valueChanged.connect(self._seek_value)
        self.duration_label = QLabel("0:00")
        self.duration_label.setObjectName("playerTime")
        self.duration_label.setFixedWidth(40)
        seek_row.addWidget(self.elapsed_label)
        seek_row.addWidget(self.seek, 1)
        seek_row.addWidget(self.duration_label)
        center.addLayout(seek_row)
        layout.addLayout(center, 1)

        right = QHBoxLayout()
        right.setSpacing(3)
        self.speed_btn = self._button("1×", "Playback speed", 46)
        self.speed_btn.clicked.connect(self._show_speed_menu)
        self.sleep_btn = self._icon_button("moon", "Sleep timer", 34)
        self.sleep_btn.clicked.connect(self._show_sleep_menu)
        self.eq_btn = self._icon_button("equalizer", "Equalizer", 34)
        self.eq_btn.clicked.connect(self.equalizer_requested)
        self.queue_btn = self._icon_button("queue", "Play queue", 32)
        self.queue_btn.clicked.connect(self.queue_requested)
        self.mini_btn = self._icon_button("mini", "Mini player", 32)
        self.mini_btn.clicked.connect(self.mini_requested)
        self.volume_label = QLabel("Vol")
        self.volume_label.setObjectName("playerTime")
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setObjectName("volumeSlider")
        self.volume.setAccessibleName("Volume")
        self.volume.setRange(0, 100)
        self.volume.setValue(100)
        self.volume.setFixedWidth(84)
        self.volume.valueChanged.connect(self.volume_changed)
        for widget in (
            self.speed_btn, self.sleep_btn, self.eq_btn, self.queue_btn,
            self.mini_btn, self.volume_label, self.volume,
        ):
            right.addWidget(widget)
        layout.addLayout(right)

    @staticmethod
    def _button(text: str, tip: str, size: int, name: str = "playerButton"):
        button = QPushButton(text)
        button.setObjectName(name)
        button.setToolTip(tip)
        button.setAccessibleName(tip)
        button.setFixedSize(size, size)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    def _icon_button(
        self,
        name: str,
        label: str,
        size: int,
        object_name: str = "playerButton",
        color: Optional[str] = None,
        icon_size: Optional[int] = None,
    ) -> QPushButton:
        button = self._button("", label, size, object_name)
        set_button_icon(
            button,
            name,
            label,
            color or self._tokens["muted"],
            icon_size or max(12, int(size * 0.55)),
        )
        return button

    def _seek_pressed(self) -> None:
        self._seeking = True

    def _seek_released(self) -> None:
        self._seeking = False
        self.seek_requested.emit(self.seek.value() / 1000.0)

    def _seek_value(self, value: int) -> None:
        self.elapsed_label.setText(format_time(value / 1000.0))
        if not self._seeking:
            self.seek_requested.emit(value / 1000.0)

    def _show_speed_menu(self) -> None:
        menu = QMenu(self)
        for value in (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0):
            action = menu.addAction(f"{value:g}×")
            action.setCheckable(True)
            action.setChecked(abs(value - self._speed) < 0.01)
            action.triggered.connect(
                lambda _checked=False, speed=value: self.speed_requested.emit(speed))
        menu.exec(self.speed_btn.mapToGlobal(QPoint(0, self.speed_btn.height())))

    def _show_sleep_menu(self) -> None:
        menu = QMenu(self)
        for label, value in (
            ("Off", 0),
            ("15 minutes", 15),
            ("30 minutes", 30),
            ("45 minutes", 45),
            ("60 minutes", 60),
            ("90 minutes", 90),
            ("End of track", "end"),
        ):
            action = menu.addAction(label)
            action.triggered.connect(
                lambda _checked=False, chosen=value: self.sleep_requested.emit(chosen))
        menu.exec(self.sleep_btn.mapToGlobal(QPoint(0, self.sleep_btn.height())))

    # -- state -------------------------------------------------------------
    def set_now_playing(self, track: Track, pixmap: Optional[QPixmap] = None) -> None:
        self.title_label.setText(elide(track.title or "Unknown title", 54))
        subtitle = track.display_artist
        if track.album:
            subtitle += f" · {track.album}"
        self.artist_label.setText(elide(subtitle, 64))
        tip = f"{track.title}\n{track.display_artist}"
        if track.path:
            tip += f"\n{track.path}"
        self.title_label.setToolTip(tip)
        self.artist_label.setToolTip(tip)
        self._cover_pixmap = pixmap if pixmap is not None and not pixmap.isNull() else None
        self.cover.setPixmap(
            scaled_cover(self._cover_pixmap, 52)
            if self._cover_pixmap is not None
            else placeholder_cover(52, self._tokens)
        )

    def set_cover(self, pixmap: Optional[QPixmap]) -> None:
        self._cover_pixmap = pixmap if pixmap is not None and not pixmap.isNull() else None
        self.cover.setPixmap(
            scaled_cover(self._cover_pixmap, 52)
            if self._cover_pixmap is not None
            else placeholder_cover(52, self._tokens)
        )

    def clear_now_playing(self) -> None:
        self.title_label.setText("Nothing playing")
        self.artist_label.setText("Choose a track from the Music tab")
        self.title_label.setToolTip("")
        self.artist_label.setToolTip("")
        self._cover_pixmap = None
        self.cover.setPixmap(placeholder_cover(52, self._tokens))
        self.set_position(0.0, 0.0)
        self.set_state("stopped")

    def set_state(self, state: str) -> None:
        self._state = state
        self._apply_icons()

    def set_position(self, position: float, duration: float) -> None:
        duration = max(0.0, float(duration or 0.0))
        if abs(duration - self._duration) > 0.3 or duration <= 0:
            self._duration = duration
            self.seek.setRange(0, int(duration * 1000))
            self.duration_label.setText(format_time(duration))
        if not self._seeking:
            self.seek.blockSignals(True)
            self.seek.setValue(int(max(0.0, float(position or 0.0)) * 1000))
            self.seek.blockSignals(False)
            self.elapsed_label.setText(format_time(position))

    def set_volume(self, value: int) -> None:
        self._volume = max(0, min(100, int(value)))
        self.volume.blockSignals(True)
        self.volume.setValue(self._volume)
        self.volume.blockSignals(False)

    def set_shuffle(self, enabled: bool) -> None:
        self._shuffle = bool(enabled)
        self._apply_icons()

    def set_repeat(self, mode: str) -> None:
        self._repeat = mode
        self._apply_icons()

    def set_speed(self, speed: float) -> None:
        self._speed = float(speed)
        self.speed_btn.setText(f"{self._speed:g}×")
        self.speed_btn.setToolTip(f"Playback speed: {self._speed:g}×")
        self.speed_btn.setAccessibleName(f"Playback speed: {self._speed:g}×")

    def set_sleep(self, text: str) -> None:
        self._sleep_label = str(text or "")
        self._apply_icons()
        if self._sleep_label:
            self.sleep_btn.setText(self._sleep_label)
            self.sleep_btn.setFixedWidth(max(34, len(self._sleep_label) * 7 + 26))
        else:
            self.sleep_btn.setFixedWidth(34)

    def _apply_icons(self) -> None:
        t = self._tokens
        playing = self._state == "playing"
        repeat_label = (
            "Repeat: one" if self._repeat == "one"
            else "Repeat: all" if self._repeat == "all"
            else "Repeat: off"
        )
        set_button_icon(self.shuffle_btn, "shuffle", "Shuffle",
                        t["success_text"] if self._shuffle else t["muted"], 18)
        set_button_icon(self.prev_btn, "previous", "Previous", t["muted"], 18)
        set_button_icon(self.play_btn, "pause" if playing else "play",
                        "Pause" if playing else "Play", t["on_emerald"], 22)
        set_button_icon(self.next_btn, "next", "Next", t["muted"], 18)
        set_button_icon(self.repeat_btn, "repeat-one" if self._repeat == "one" else "repeat",
                        repeat_label, t["success_text"] if self._repeat != "off" else t["muted"], 18)
        sleep_label = f"Sleep timer: {self._sleep_label}" if self._sleep_label else "Sleep timer"
        set_button_icon(self.sleep_btn, "moon", sleep_label,
                        t["success_text"] if self._sleep_label else t["muted"], 18)
        set_button_icon(self.eq_btn, "equalizer", "Equalizer", t["muted"], 18)
        set_button_icon(self.queue_btn, "queue", "Play queue", t["muted"], 18)
        set_button_icon(self.mini_btn, "mini", "Mini player", t["muted"], 18)
        if self._sleep_label:
            self.sleep_btn.setText(self._sleep_label)
        self.shuffle_btn.setAccessibleDescription("On" if self._shuffle else "Off")
        self.repeat_btn.setAccessibleDescription(self._repeat)
        self._set_active(self.shuffle_btn, self._shuffle)
        self._set_active(self.repeat_btn, self._repeat != "off")
        self._set_active(self.sleep_btn, bool(self._sleep_label))

    @property
    def shuffle(self) -> bool:
        return self._shuffle

    @property
    def repeat(self) -> str:
        return self._repeat

    @property
    def speed(self) -> float:
        return self._speed

    def _set_active(self, button: QPushButton, active: bool) -> None:
        button.setProperty("active", "true" if active else "false")
        button.style().unpolish(button)
        button.style().polish(button)
        button.update()

    def apply_theme(self, tokens: dict) -> None:
        self._tokens = dict(tokens)
        self.setStyleSheet(player_stylesheet(tokens))
        if self._cover_pixmap is None:
            self.cover.setPixmap(placeholder_cover(52, tokens))
        self._apply_icons()


class MiniPlayer(QFrame):
    play_pause = pyqtSignal()
    next_requested = pyqtSignal()
    previous_requested = pyqtSignal()
    restore_requested = pyqtSignal()
    close_requested = pyqtSignal()

    def __init__(self, tokens: dict) -> None:
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self._tokens = dict(tokens)
        self._cover_pixmap: Optional[QPixmap] = None
        self._drag_offset: Optional[QPoint] = None
        self._state = "stopped"
        self.setObjectName("miniPlayer")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(376, 76)
        self._build_ui()
        self.apply_theme(tokens)

    def _build_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 8, 8)
        layout.setSpacing(8)
        self.cover = QLabel()
        self.cover.setFixedSize(52, 52)
        self.cover.setScaledContents(True)
        self.cover.setPixmap(placeholder_cover(52, self._tokens))
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title_label = QLabel("Nothing playing")
        self.title_label.setObjectName("playerTitle")
        self.artist_label = QLabel("")
        self.artist_label.setObjectName("playerArtist")
        text.addWidget(self.title_label)
        text.addWidget(self.artist_label)
        layout.addWidget(self.cover)
        layout.addLayout(text, 1)
        self.prev_btn = PlayerBar._button("", "Previous", 26)
        self.prev_btn.clicked.connect(self.previous_requested)
        self.play_btn = PlayerBar._button("", "Play", 32, "playerPlay")
        self.play_btn.clicked.connect(self.play_pause)
        self.next_btn = PlayerBar._button("", "Next", 26)
        self.next_btn.clicked.connect(self.next_requested)
        self.restore_btn = PlayerBar._button("", "Back to the player", 26)
        self.restore_btn.clicked.connect(self.restore_requested)
        self.close_btn = PlayerBar._button("", "Close mini player", 24)
        self.close_btn.clicked.connect(self.close_requested)
        for button in (
            self.prev_btn, self.play_btn, self.next_btn,
            self.restore_btn, self.close_btn,
        ):
            layout.addWidget(button)

    def set_info(self, track: Track, pixmap: Optional[QPixmap] = None) -> None:
        self.title_label.setText(elide(track.title or "Unknown title", 34))
        self.artist_label.setText(elide(track.display_artist, 38))
        self._cover_pixmap = pixmap if pixmap is not None and not pixmap.isNull() else None
        self.cover.setPixmap(
            scaled_cover(self._cover_pixmap, 52)
            if self._cover_pixmap is not None
            else placeholder_cover(52, self._tokens)
        )

    def set_state(self, state: str) -> None:
        self._state = state
        self._apply_icons()

    def _apply_icons(self) -> None:
        t = self._tokens
        playing = self._state == "playing"
        set_button_icon(self.prev_btn, "previous", "Previous", t["muted"], 14)
        set_button_icon(self.play_btn, "pause" if playing else "play",
                        "Pause" if playing else "Play", t["on_emerald"], 18)
        set_button_icon(self.next_btn, "next", "Next", t["muted"], 14)
        set_button_icon(self.restore_btn, "restore", "Back to the player", t["muted"], 14)
        set_button_icon(self.close_btn, "close", "Close mini player", t["muted"], 13)

    def apply_theme(self, tokens: dict) -> None:
        self._tokens = dict(tokens)
        self.setStyleSheet(player_stylesheet(tokens))
        if self._cover_pixmap is None:
            self.cover.setPixmap(placeholder_cover(52, tokens))
        self._apply_icons()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if (
            self._drag_offset is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._drag_offset = None
        super().mouseReleaseEvent(event)

def slider_stylesheet(tokens: dict) -> str:
    return f"""
QSlider::groove:horizontal {{
    background: {tokens['border_strong']}; height: 4px; border-radius: 2px;
}}
QSlider::sub-page:horizontal {{
    background: {tokens['success_text']}; border-radius: 2px;
}}
QSlider:focus {{ border: 1px solid {tokens['focus']}; border-radius: 4px; }}
QSlider::handle:horizontal {{
    background: {tokens['text']}; width: 10px; height: 10px;
    margin: -4px 0; border-radius: 5px;
}}
QSlider::handle:horizontal:hover {{ background: {tokens['emerald_hover']}; }}
QSlider::groove:vertical {{
    background: {tokens['border_strong']}; width: 4px; border-radius: 2px;
}}
QSlider::sub-page:vertical {{
    background: {tokens['success_text']}; border-radius: 2px;
}}

QSlider::handle:vertical {{
    background: {tokens['text']}; width: 10px; height: 10px;
    margin: 0 -4px; border-radius: 5px;
}}
QSlider::handle:vertical:hover {{ background: {tokens['emerald_hover']}; }}
"""


class EqualizerDialog(QDialog):
    changed = pyqtSignal(dict)

    def __init__(self, tokens: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Equalizer and playback")
        self.setMinimumWidth(620)
        self._tokens = dict(tokens)
        self._applying = False
        self._band_sliders: list[QSlider] = []
        self._band_labels: list[QLabel] = []
        self._build_ui()
        self.apply_theme(tokens)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        preset_row = QHBoxLayout()
        preset_label = QLabel("Preset")
        preset_label.setObjectName("eqHeading")
        self.preset_combo = QComboBox()
        self.preset_combo.setAccessibleName("Equalizer preset")
        for name in EQ_PRESETS:
            self.preset_combo.addItem(name, name)
        self.preset_combo.addItem("Custom", "Custom")
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        reset = QPushButton("Reset")
        reset.setObjectName("ghost")
        reset.setAccessibleName("Reset equalizer")
        reset.clicked.connect(self._reset)
        preset_row.addWidget(preset_label)
        preset_row.addWidget(self.preset_combo)
        preset_row.addStretch(1)
        preset_row.addWidget(reset)
        root.addLayout(preset_row)

        bands = QHBoxLayout()
        bands.setSpacing(6)
        for index, frequency in enumerate(EQ_FREQS):
            column = QVBoxLayout()
            column.setSpacing(4)
            value = QLabel("0")
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            value.setObjectName("eqValue")
            slider = QSlider(Qt.Orientation.Vertical)
            slider.setAccessibleName(f"Equalizer band {frequency} Hz")
            slider.setRange(-12, 12)
            slider.setValue(0)
            slider.setTickPosition(QSlider.TickPosition.TicksBothSides)
            slider.setTickInterval(3)
            slider.setFixedHeight(150)
            slider.valueChanged.connect(
                lambda changed, band=index: self._on_band_changed(band, changed))
            label = QLabel(
                f"{frequency // 1000}k" if frequency >= 1000 else str(frequency))
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setObjectName("eqFrequency")
            column.addWidget(value)
            column.addWidget(slider, 1, Qt.AlignmentFlag.AlignHCenter)
            column.addWidget(label)
            self._band_sliders.append(slider)
            self._band_labels.append(value)
            bands.addLayout(column, 1)
        root.addLayout(bands)

        preamp_row = QHBoxLayout()
        preamp_label = QLabel("Preamp")
        preamp_label.setObjectName("eqHeading")
        self.preamp = QSlider(Qt.Orientation.Horizontal)
        self.preamp.setAccessibleName("Preamp gain")
        self.preamp.setRange(-12, 12)
        self.preamp.setValue(0)
        self.preamp.valueChanged.connect(self._on_preamp_changed)
        self.preamp_label = QLabel("0 dB")
        self.preamp_label.setObjectName("eqValue")
        self.preamp_label.setFixedWidth(56)
        preamp_row.addWidget(preamp_label)
        preamp_row.addWidget(self.preamp, 1)
        preamp_row.addWidget(self.preamp_label)
        root.addLayout(preamp_row)

        options = QGridLayout()
        options.setHorizontalSpacing(12)
        options.setVerticalSpacing(8)
        crossfade_label = QLabel("Crossfade")
        crossfade_label.setObjectName("eqHeading")
        self.crossfade_spin = QDoubleSpinBox()
        self.crossfade_spin.setAccessibleName("Crossfade duration")
        self.crossfade_spin.setRange(0.0, MAX_CROSSFADE)
        self.crossfade_spin.setDecimals(1)
        self.crossfade_spin.setSingleStep(0.5)
        self.crossfade_spin.setSpecialValueText("Off (gapless)")
        self.crossfade_spin.setSuffix("")
        self.crossfade_spin.setToolTip(
            "Fade the end of a track into the next one. Off = gapless playback.")
        self.crossfade_spin.valueChanged.connect(self._emit_changed)
        options.addWidget(crossfade_label, 0, 0)
        options.addWidget(self.crossfade_spin, 0, 1)

        self.gapless_check = QCheckBox("Gapless playback")
        self.gapless_check.setChecked(True)
        self.gapless_check.toggled.connect(self._emit_changed)
        self.replaygain_check = QCheckBox("Apply ReplayGain")
        self.replaygain_check.setChecked(True)
        self.replaygain_check.toggled.connect(self._emit_changed)
        self.artwork_check = QCheckBox("Fetch missing cover art online")
        self.artwork_check.setChecked(True)
        self.artwork_check.toggled.connect(self._emit_changed)
        options.addWidget(self.gapless_check, 1, 0)
        options.addWidget(self.replaygain_check, 1, 1)
        options.addWidget(self.artwork_check, 2, 0, 1, 2)

        output_label = QLabel("Output device")
        output_label.setObjectName("eqHeading")
        self.output_combo = QComboBox()
        self.output_combo.setAccessibleName("Output device")
        self.output_combo.addItem("System default", "")
        self.output_combo.currentIndexChanged.connect(self._emit_changed)
        options.addWidget(output_label, 3, 0)
        options.addWidget(self.output_combo, 3, 1)
        root.addLayout(options)

        hint = QLabel("Changes apply immediately.")
        hint.setObjectName("eqHint")
        root.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _format_gain(self, value: int) -> str:
        return f"{value:+d}" if value else "0"

    def _on_band_changed(self, index: int, value: int) -> None:
        if index < len(self._band_labels):
            self._band_labels[index].setText(self._format_gain(value))
        if self._applying:
            return
        custom = self.preset_combo.findData("Custom")
        if custom >= 0 and self.preset_combo.currentIndex() != custom:
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(custom)
            self.preset_combo.blockSignals(False)
        self._emit_changed()

    def _on_preamp_changed(self, value: int) -> None:
        self.preamp_label.setText(f"{self._format_gain(value)} dB")
        if not self._applying:
            self._emit_changed()

    def _on_preset_changed(self, _index: int) -> None:
        name = self.preset_combo.currentData()
        if self._applying or not name or name == "Custom":
            return
        gains = EQ_PRESETS.get(name)
        if not gains:
            return
        self._applying = True
        try:
            for slider, gain in zip(self._band_sliders, gains):
                slider.setValue(int(gain))
        finally:
            self._applying = False
        for slider, label in zip(self._band_sliders, self._band_labels):
            label.setText(self._format_gain(slider.value()))
        self._emit_changed()

    def _reset(self) -> None:
        self._applying = True
        try:
            for slider in self._band_sliders:
                slider.setValue(0)
            self.preamp.setValue(0)
            self.preset_combo.setCurrentIndex(
                max(0, self.preset_combo.findData("Flat")))
        finally:
            self._applying = False
        for label in self._band_labels:
            label.setText("0")
        self.preamp_label.setText("0 dB")
        self._emit_changed()

    def _set_preset_for_gains(self) -> None:
        gains = [slider.value() for slider in self._band_sliders]
        name = "Custom"
        for candidate, values in EQ_PRESETS.items():
            if list(values) == gains:
                name = candidate
                break
        index = self.preset_combo.findData(name)
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentIndex(max(0, index))
        self.preset_combo.blockSignals(False)

    def values(self) -> dict:
        return {
            "gains": [slider.value() for slider in self._band_sliders],
            "preamp": float(self.preamp.value()),
            "crossfade": float(self.crossfade_spin.value()),
            "gapless": self.gapless_check.isChecked(),
            "replaygain": self.replaygain_check.isChecked(),
            "fetch_artwork": self.artwork_check.isChecked(),
            "output_device": str(self.output_combo.currentData() or ""),
        }

    def set_values(
        self,
        gains,
        preamp: float,
        crossfade: float,
        gapless: bool,
        replaygain: bool,
        fetch_artwork: bool,
        output_device: str = "",
    ) -> None:
        self._applying = True
        try:
            for slider, gain in zip(self._band_sliders, list(gains) + [0] * 10):
                slider.setValue(max(-12, min(12, int(round(float(gain))))))
            self.preamp.setValue(max(-12, min(12, int(round(float(preamp))))))
            self.crossfade_spin.setValue(max(0.0, float(crossfade or 0.0)))
            self.gapless_check.setChecked(bool(gapless))
            self.replaygain_check.setChecked(bool(replaygain))
            self.artwork_check.setChecked(bool(fetch_artwork))
            index = self.output_combo.findData(str(output_device or ""))
            self.output_combo.setCurrentIndex(max(0, index))
        finally:
            self._applying = False
        for slider, label in zip(self._band_sliders, self._band_labels):
            label.setText(self._format_gain(slider.value()))
        self.preamp_label.setText(f"{self._format_gain(self.preamp.value())} dB")
        self._set_preset_for_gains()

    def set_devices(self, devices, current: str = "") -> None:
        self.output_combo.blockSignals(True)
        try:
            self.output_combo.clear()
            self.output_combo.addItem("System default", "")
            seen = set()
            for name in devices:
                name = str(name)
                if name and name not in seen:
                    seen.add(name)
                    self.output_combo.addItem(name, name)
            if current and current not in seen:
                self.output_combo.addItem(current, current)
            index = self.output_combo.findData(str(current or ""))
            self.output_combo.setCurrentIndex(max(0, index))
        finally:
            self.output_combo.blockSignals(False)

    def _emit_changed(self, *_args) -> None:
        if self._applying:
            return
        self.changed.emit(self.values())

    def apply_theme(self, tokens: dict) -> None:
        self._tokens = dict(tokens)
        self.setStyleSheet(slider_stylesheet(tokens) + f"""
QLabel#eqHeading {{ color: {tokens['text']}; font-weight: 600; }}
QLabel#eqValue {{ color: {tokens['success_text']}; font-weight: 700; min-width: 28px; }}
QLabel#eqFrequency {{ color: {tokens['muted']}; font-size: 10px; }}
QLabel#eqHint {{ color: {tokens['muted']}; font-size: 11px; }}
""")


class QueueDialog(QDialog):
    play_requested = pyqtSignal(int)
    remove_requested = pyqtSignal(int)
    clear_requested = pyqtSignal()
    move_requested = pyqtSignal(int, int)

    def __init__(self, tokens: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Play queue")
        self.resize(540, 440)
        self._tokens = dict(tokens)
        self._build_ui()
        self.apply_theme(tokens)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)
        self.info = QLabel("")
        self.info.setObjectName("queueInfo")
        root.addWidget(self.info)
        self.list = QListWidget()
        self.list.setObjectName("queueList")
        self.list.itemDoubleClicked.connect(
            lambda item: self.play_requested.emit(self.list.row(item)))
        root.addWidget(self.list, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        play = QPushButton("Play")
        play.setObjectName("primary")
        play.clicked.connect(self._play)
        remove = QPushButton("Remove")
        remove.clicked.connect(self._remove)
        up = QPushButton("Up")
        up.clicked.connect(lambda: self._move(-1))
        down = QPushButton("Down")
        down.clicked.connect(lambda: self._move(1))
        clear = QPushButton("Clear")
        clear.setObjectName("danger")
        clear.clicked.connect(self.clear_requested)
        close = QPushButton("Close")
        close.setObjectName("ghost")
        close.clicked.connect(self.close)
        buttons.addWidget(play)
        buttons.addWidget(remove)
        buttons.addWidget(up)
        buttons.addWidget(down)
        buttons.addWidget(clear)
        buttons.addStretch(1)
        buttons.addWidget(close)
        root.addLayout(buttons)

    def set_items(self, paths, titles, current_path: str = "") -> None:
        paths = [str(path) for path in paths]
        titles = list(titles)
        self.list.blockSignals(True)
        try:
            self.list.clear()
            current_row = -1
            for index, path in enumerate(paths):
                title = titles[index] if index < len(titles) else Path(path).name
                item = QListWidgetItem(str(title))
                item.setData(PATH_ROLE, path)
                item.setToolTip(path)
                self.list.addItem(item)
                if path == current_path:
                    current_row = index
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
            if current_row >= 0:
                self.list.setCurrentRow(current_row)
        finally:
            self.list.blockSignals(False)
        self.info.setText(
            f"{len(paths)} track{'s' if len(paths) != 1 else ''} in the queue")

    def _play(self) -> None:
        row = self.list.currentRow()
        if row >= 0:
            self.play_requested.emit(row)

    def _remove(self) -> None:
        row = self.list.currentRow()
        if row >= 0:
            self.remove_requested.emit(row)

    def _move(self, delta: int) -> None:
        row = self.list.currentRow()
        target = row + delta
        if 0 <= row < self.list.count() and 0 <= target < self.list.count():
            self.move_requested.emit(row, target)
            self.list.setCurrentRow(target)

    def apply_theme(self, tokens: dict) -> None:
        self._tokens = dict(tokens)
        self.setStyleSheet(f"""
QListWidget#queueList {{
    background-color: {tokens['surface']};
    border: 1px solid {tokens['border']};
    border-radius: 8px; outline: none;
}}
QListWidget#queueList::item {{
    padding: 7px 9px; border-radius: 5px; color: {tokens['text']};
}}
QListWidget#queueList::item:selected {{
    background-color: {tokens['selection']};
}}
QListWidget#queueList::item:hover {{ background-color: {tokens['hover']}; }}
QLabel#queueInfo {{ color: {tokens['muted']}; font-size: 12px; }}
""")

class MusicController(QObject):
    scan_progress = pyqtSignal(int, int, str)
    scan_finished = pyqtSignal(int, bool)
    scan_failed = pyqtSignal(str)
    notify = pyqtSignal(str, str)
    now_playing_changed = pyqtSignal(str, str)
    playback_state = pyqtSignal(str)
    show_main_requested = pyqtSignal()

    def __init__(
        self,
        config,
        config_dir,
        tokens: dict,
        ffmpeg_path: Optional[str] = None,
        audio_enabled: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._config_dir = Path(config_dir)
        self._tokens = dict(tokens)
        self._config_dir.mkdir(parents=True, exist_ok=True)
        self.library = MusicLibrary(
            self._config_dir / "music_library.json",
            self._config_dir / "music_covers",
        )
        self.queue = PlaybackQueue()
        self.engine = AudioEngine(
            self,
            ffmpeg_path=ffmpeg_path or default_ffmpeg_path(),
            audio_enabled=audio_enabled,
        )
        self.engine.set_next_provider(self._next_for_engine)
        self._state_path = self._config_dir / "music_player.json"
        self._state_timer = QTimer(self)
        self._state_timer.setSingleShot(True)
        self._state_timer.setInterval(1200)
        self._state_timer.timeout.connect(self._write_state)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(1200)
        self._refresh_timer.timeout.connect(lambda: self.refresh_library(False))
        self._sleep_timer = QTimer(self)
        self._sleep_timer.setSingleShot(True)
        self._sleep_timer.timeout.connect(self._sleep_timeout)

        self._scan_thread: Optional[threading.Thread] = None
        self._scan_cancel: Optional[threading.Event] = None
        self._scanning = False
        self._manual_scan = False
        self._include_videos_applied = bool(
            self._cfg("music_include_videos", False))
        self._current_path = ""
        self._resume_path = ""
        self._resume_position = 0.0
        self._sleep_end_path = ""
        self._eq_gains = [0.0] * len(EQ_FREQS)
        self._eq_preamp = 0.0
        self._output_device = ""
        self._cover_cache: dict[str, QPixmap] = {}
        self._cover_requests: set[str] = set()
        self._shutdown_done = False

        self._net = QNetworkAccessManager(self)
        self.tab = MusicTab(self.library, tokens)
        self.player = PlayerBar(tokens)
        self.mini = MiniPlayer(tokens)
        self._eq_dialog: Optional[EqualizerDialog] = None
        self._queue_dialog: Optional[QueueDialog] = None
        self._shortcuts: list[QShortcut] = []

        self._connect_signals()
        self._apply_audio_config()
        self._load_state()
        self.tab.refresh()
        self._install_shortcuts()

    # -- helpers -----------------------------------------------------------
    def _cfg(self, key: str, default=None):
        try:
            return self.config.get(key, default)
        except AttributeError:
            return default

    def _save_config(self) -> None:
        try:
            self.config.save()
        except (OSError, AttributeError):
            pass

    def _extra_folders(self) -> list[str]:
        raw = self._cfg("music_extra_folders", [])
        if not isinstance(raw, list):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for path in raw:
            text = str(path or "").strip()
            key = norm_path(text) if text else ""
            if text and key not in seen:
                seen.add(key)
                result.append(text)
        return result

    def _output_folder(self) -> str:
        return str(self._cfg("output_dir", "") or (Path.home() / "Downloads"))

    def sources(self) -> list[str]:
        folders = [self._output_folder(), *self._extra_folders()]
        result: list[str] = []
        seen: set[str] = set()
        for folder in folders:
            key = norm_path(folder)
            if folder and key not in seen:
                seen.add(key)
                result.append(folder)
        return result

    def _include_videos(self) -> bool:
        return bool(self._cfg("music_include_videos", False))

    def _replaygain_enabled(self) -> bool:
        return bool(self._cfg("music_replaygain", True))

    def _track_info(self, path: str) -> Track:
        track = self.library.track(path)
        if track is not None:
            return track
        file = Path(path)
        title, video_id = parse_track_name(file.name)
        return Track(
            path=str(path),
            title=title,
            folder=file.parent.name,
            folder_path=str(file.parent),
            video_id=video_id,
        )

    def _connect_signals(self) -> None:
        self.tab.play_requested.connect(self.play_paths)
        self.tab.shuffle_requested.connect(self.shuffle_paths)
        self.tab.queue_requested.connect(self.queue_paths)
        self.tab.favorite_toggled.connect(self.toggle_favorite)
        self.tab.add_folder_requested.connect(self.choose_folder)
        self.tab.remove_folder_requested.connect(self.remove_folder)
        self.tab.import_m3u_requested.connect(self.import_m3u)
        self.tab.new_playlist_requested.connect(self.create_playlist)
        self.tab.rename_playlist_requested.connect(self.rename_playlist)
        self.tab.delete_playlist_requested.connect(self.delete_playlist)
        self.tab.export_playlist_requested.connect(self.export_playlist)
        self.tab.add_to_playlist_requested.connect(self.add_to_playlist)
        self.tab.remove_from_playlist_requested.connect(self.remove_from_playlist)
        self.tab.rescan_requested.connect(lambda: self.refresh_library(True))
        self.tab.cancel_scan_requested.connect(self.cancel_scan)
        self.tab.show_in_folder_requested.connect(self.show_in_folder)
        self.tab.files_dropped.connect(self.play_files)
        self.tab.folders_dropped.connect(self.add_folders)

        self.player.play_pause.connect(self.toggle_play)
        self.player.next_requested.connect(self.next_track)
        self.player.previous_requested.connect(self.previous_track)
        self.player.seek_requested.connect(self.seek)
        self.player.volume_changed.connect(self.set_volume)
        self.player.shuffle_toggled.connect(self.set_shuffle)
        self.player.repeat_requested.connect(self.cycle_repeat)
        self.player.speed_requested.connect(self.set_speed)
        self.player.sleep_requested.connect(self.set_sleep)
        self.player.equalizer_requested.connect(self.open_equalizer)
        self.player.queue_requested.connect(self.open_queue)
        self.player.mini_requested.connect(self.toggle_mini)

        self.mini.play_pause.connect(self.toggle_play)
        self.mini.next_requested.connect(self.next_track)
        self.mini.previous_requested.connect(self.previous_track)
        self.mini.restore_requested.connect(self._restore_from_mini)
        self.mini.close_requested.connect(self.mini.hide)

        self.engine.track_started.connect(self._on_track_started)
        self.engine.state_changed.connect(self._on_state_changed)
        self.engine.finished.connect(self._on_finished)
        self.engine.error.connect(self._on_engine_error)
        self.engine.position_changed.connect(self._on_position)
        self.scan_progress.connect(self._on_scan_progress)
        self.scan_finished.connect(self._on_scan_finished)
        self.scan_failed.connect(self._on_scan_failed)

    def _install_shortcuts(self) -> None:
        for sequence, callback in (
            ("Media Play", self.toggle_play),
            ("Media Next", self.next_track),
            ("Media Previous", self.previous_track),
            ("Media Stop", self.stop_playback),
        ):
            try:
                shortcut = QShortcut(QKeySequence(sequence), self.tab)
                shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
                shortcut.activated.connect(callback)
                self._shortcuts.append(shortcut)
            except Exception:  # noqa: BLE001 - backend may lack media keys
                continue

    # -- now playing -------------------------------------------------------
    def _show_now_playing(self, track: Track, request_cover: bool = True) -> None:
        pixmap = self._cover_for(track, request=request_cover)
        self.player.set_now_playing(track, pixmap)
        self.mini.set_info(track, pixmap)
        self.now_playing_changed.emit(track.title, track.display_artist)

    def _cover_for(self, track: Track, request: bool = True) -> QPixmap:
        key = norm_path(track.path)
        cached = self._cover_cache.get(key)
        if cached is not None:
            return cached
        cover = self.library.cover_file(track)
        if cover is not None:
            pixmap = QPixmap(str(cover))
            if not pixmap.isNull():
                self._cover_cache[key] = pixmap
                return pixmap
        if (
            request
            and track.video_id
            and bool(self._cfg("music_fetch_artwork", True))
        ):
            self._request_cover(track)
        return placeholder_cover(52, self._tokens)

    def _request_cover(self, track: Track) -> None:
        video_id = track.video_id
        if not video_id or video_id in self._cover_requests:
            return
        self._cover_requests.add(video_id)
        url = QUrl(f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg")
        request = QNetworkRequest(url)
        request.setHeader(
            QNetworkRequest.KnownHeaders.UserAgentHeader,
            "Mozilla/5.0 YTPlaylistMDM",
        )
        reply = self._net.get(request)
        reply.finished.connect(
            lambda r=reply, path=track.path, vid=video_id: self._on_cover_reply(
                r, path, vid)
        )

    def _on_cover_reply(self, reply: QNetworkReply, path: str, video_id: str) -> None:
        self._cover_requests.discard(video_id)
        data = b""
        if reply.error() == QNetworkReply.NetworkError.NoError:
            data = bytes(reply.readAll())
        reply.deleteLater()
        if not data:
            return
        pixmap = QPixmap()
        if not pixmap.loadFromData(data):
            return
        digest = hashlib.sha1(
            f"{norm_path(path)}|{video_id}".encode("utf-8", "replace")
        ).hexdigest()[:24]
        name = digest + ".jpg"
        try:
            self.library.cover_dir.mkdir(parents=True, exist_ok=True)
            target = self.library.cover_dir / name
            tmp = target.with_suffix(".jpg.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            self.library.set_cover(path, name)
            self.library.save()
        except OSError:
            pass
        key = norm_path(path)
        self._cover_cache[key] = pixmap
        if norm_path(self._current_path) == key:
            self.player.set_cover(pixmap)
            self.mini.set_info(self._track_info(path), pixmap)

    # -- transport ---------------------------------------------------------
    def play_paths(self, paths, start_index: int = 0) -> None:
        valid = [str(path) for path in paths if path and Path(path).is_file()]
        if not valid:
            self.notify.emit("No playable files were found.", "warning")
            return
        try:
            start = int(start_index)
        except (TypeError, ValueError):
            start = 0
        start = max(0, min(start, len(valid) - 1))
        self.queue.set_items(valid, start)
        if self.queue.shuffle != self.player.shuffle:
            self.queue.set_shuffle(self.player.shuffle)
        self._resume_path = ""
        self._resume_position = 0.0
        self._start_current(0.0)

    def shuffle_paths(self, paths) -> None:
        self.set_shuffle(True)
        self.play_paths(paths, 0)

    def play_files(self, paths) -> None:
        self.play_paths(paths, 0)

    def queue_paths(self, paths, play_next: bool = False) -> None:
        valid = [str(path) for path in paths if path and Path(path).is_file()]
        if not valid:
            self.notify.emit("No playable files were found.", "warning")
            return
        if self.queue.count == 0:
            self.play_paths(valid, 0)
            return
        added = (
            self.queue.enqueue_next(valid) if play_next
            else self.queue.enqueue(valid)
        )
        if added:
            self.notify.emit(
                f"Added {added} track{'s' if added != 1 else ''} to the queue.",
                "info",
            )
            self._refresh_queue_dialog()
            self._schedule_state_save()
        else:
            self.notify.emit("Those tracks are already in the queue.", "info")

    def _start_current(self, start: float = 0.0) -> None:
        path = self.queue.current_path
        if not path:
            self.notify.emit("Nothing is queued. Choose a track first.", "warning")
            return
        if not Path(path).is_file():
            self.notify.emit(
                f"File not found: {Path(path).name}", "warning")
            return
        track = self._track_info(path)
        self._current_path = path
        self._resume_path = ""
        self._resume_position = 0.0
        gain = track.replaygain if self._replaygain_enabled() else 0.0
        self.engine.play(path, track.duration, gain, float(start or 0.0))
        self.player.set_state(self.engine.state)
        self.mini.set_state(self.engine.state)

    def toggle_play(self) -> None:
        state = self.engine.state
        if state == "playing":
            self.engine.pause()
            return
        if state == "paused":
            self.engine.resume()
            return
        path = self.queue.current_path
        if not path:
            self.notify.emit("Choose a track from the Music tab first.", "info")
            return
        start = 0.0
        if (
            self._resume_path
            and norm_path(self._resume_path) == norm_path(path)
        ):
            start = self._resume_position
        self._start_current(start)

    def stop_playback(self) -> None:
        self.engine.stop()
        self._resume_path = self._current_path or self.queue.current_path or ""
        self._resume_position = 0.0
        track = self._track_info(self._resume_path) if self._resume_path else None
        self.player.set_state("stopped")
        self.player.set_position(0.0, track.duration if track else 0.0)
        self._schedule_state_save()

    def next_track(self, auto: bool = False) -> None:
        if not self.queue.count:
            return
        path = self.queue.next(auto=auto)
        if path is None:
            if not auto:
                self.notify.emit("End of the queue.", "info")
            self.engine.stop()
            return
        self._start_current(0.0)

    def previous_track(self) -> None:
        if self.engine.state in ("playing", "paused") and self.engine.position() > 3.0:
            self.engine.seek(0.0)
            return
        if not self.queue.count:
            return
        path = self.queue.previous()
        if path:
            self._start_current(0.0)

    def seek(self, seconds: float) -> None:
        if self.engine.state in ("playing", "paused"):
            self.engine.seek(seconds)
            return
        path = self.queue.current_path or self._resume_path
        if not path:
            return
        self._resume_path = path
        self._resume_position = max(0.0, float(seconds or 0.0))
        self.player.set_position(
            self._resume_position, self._track_info(path).duration)
        self._schedule_state_save()

    def _next_for_engine(self):
        path = self.queue.peek_next(auto=True)
        if not path:
            return None
        track = self._track_info(path)
        gain = track.replaygain if self._replaygain_enabled() else 0.0
        return (path, track.duration, gain)

    def _on_track_started(self, path: str) -> None:
        current = self.queue.current_path
        if current is None or norm_path(path) != norm_path(current):
            advanced = self.queue.next(auto=True)
            if not advanced or norm_path(advanced) != norm_path(path):
                if not self.queue.set_current(path):
                    self.queue.enqueue([path])
                    self.queue.set_current(path)
        self._current_path = str(path)
        track = self._track_info(path)
        try:
            self.library.mark_played(path)
            self.library.save()
        except OSError:
            pass
        self._show_now_playing(track)
        self.player.set_position(0.0, track.duration or self.engine.duration)
        self._resume_path = ""
        self._resume_position = 0.0
        self._schedule_state_save()
        self._refresh_queue_dialog()
        if (
            self._sleep_end_path
            and norm_path(path) != norm_path(self._sleep_end_path)
        ):
            self._sleep_end_path = ""
            self.player.set_sleep("")
            self.notify.emit(
                "Sleep timer: playback paused at the end of the track.", "info")
            QTimer.singleShot(0, self.engine.pause)

    def _on_state_changed(self, state: str) -> None:
        self.player.set_state(state)
        self.mini.set_state(state)
        self.playback_state.emit(state)
        self._schedule_state_save()

    def _on_position(self, position: float, duration: float) -> None:
        self.player.set_position(position, duration or self.engine.duration)

    def _on_finished(self) -> None:
        self.player.set_state("stopped")
        self.mini.set_state("stopped")
        self._resume_path = self._current_path or self.queue.current_path or ""
        self._resume_position = 0.0
        track = self._track_info(self._resume_path) if self._resume_path else None
        self.player.set_position(0.0, track.duration if track else 0.0)
        self._schedule_state_save()

    def _on_engine_error(self, message: str) -> None:
        self.notify.emit(message, "error")

    # -- settings / state --------------------------------------------------
    def _apply_audio_config(self) -> None:
        self.engine.set_crossfade(
            float(self._cfg("music_crossfade", 0.0) or 0.0))
        self.engine.set_gapless(bool(self._cfg("music_gapless", True)))
        self.engine.set_replaygain_enabled(
            bool(self._cfg("music_replaygain", True)))
        self._include_videos_applied = self._include_videos()

    def apply_settings(self) -> None:
        self._apply_audio_config()
        include_videos = self._include_videos()
        if include_videos != self._include_videos_applied:
            self._include_videos_applied = include_videos
            self.refresh_library(False)
        self._schedule_state_save()

    def _load_state(self) -> None:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        try:
            volume = max(0, min(100, int(raw.get("volume", 100))))
        except (TypeError, ValueError):
            volume = 100
        self.player.set_volume(volume)
        self.engine.set_volume(volume / 100.0)
        try:
            speed = float(raw.get("speed", 1.0))
        except (TypeError, ValueError):
            speed = 1.0
        self.engine.set_speed(speed)
        self.player.set_speed(self.engine.speed)
        shuffle = bool(raw.get("shuffle", False))
        repeat = str(raw.get("repeat", "off"))
        self.player.set_shuffle(shuffle)
        self.player.set_repeat(repeat)
        queue_data = raw.get("queue")
        if isinstance(queue_data, dict):
            self.queue.restore(queue_data)
        self.queue.set_shuffle(shuffle)
        self.queue.set_repeat(repeat)
        gains = raw.get("eq")
        if isinstance(gains, list):
            self._eq_gains = [
                max(-12.0, min(12.0, float(value or 0.0)))
                for value in (gains + [0.0] * len(EQ_FREQS))[: len(EQ_FREQS)]
            ]
        try:
            self._eq_preamp = max(-12.0, min(12.0, float(
                raw.get("preamp", 0.0) or 0.0)))
        except (TypeError, ValueError):
            self._eq_preamp = 0.0
        eq_enabled = bool(
            raw.get("eq_enabled")
            or any(abs(gain) > 0.01 for gain in self._eq_gains)
            or abs(self._eq_preamp) > 0.01
        )
        self.engine.set_equalizer(
            self._eq_gains, self._eq_preamp, enabled=eq_enabled)
        self._output_device = str(raw.get("output_device") or "")
        if self._output_device:
            self.engine.set_output_device(self._output_device)
        path = str(raw.get("path") or self.queue.current_path or "")
        if path and Path(path).is_file():
            self._resume_path = path
            try:
                self._resume_position = max(
                    0.0, float(raw.get("position", 0.0) or 0.0))
            except (TypeError, ValueError):
                self._resume_position = 0.0
            track = self._track_info(path)
            self._show_now_playing(track, request_cover=False)
            self.player.set_position(self._resume_position, track.duration)
        else:
            self.player.clear_now_playing()

    def _schedule_state_save(self) -> None:
        if not self._shutdown_done:
            self._state_timer.start()

    def _state_payload(self) -> dict:
        if self.engine.state in ("playing", "paused"):
            path = self._current_path or self.queue.current_path or ""
            position = self.engine.position()
        else:
            path = (
                self._resume_path
                or self._current_path
                or self.queue.current_path
                or ""
            )
            position = (
                self._resume_position
                if self._resume_path
                else self.engine.position()
            )
        return {
            "volume": int(round(self.engine.volume * 100)),
            "speed": self.engine.speed,
            "shuffle": self.queue.shuffle,
            "repeat": self.queue.repeat,
            "eq": list(self._eq_gains),
            "preamp": self._eq_preamp,
            "eq_enabled": bool(
                any(abs(gain) > 0.01 for gain in self._eq_gains)
                or abs(self._eq_preamp) > 0.01
            ),
            "output_device": self._output_device,
            "queue": self.queue.to_dict(),
            "path": path,
            "position": max(0.0, float(position or 0.0)),
        }

    def _write_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._state_payload(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    # -- volume / modes ----------------------------------------------------
    def set_volume(self, value: int) -> None:
        try:
            volume = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            return
        self.engine.set_volume(volume / 100.0)
        self.player.set_volume(volume)
        self._schedule_state_save()

    def set_shuffle(self, enabled: bool) -> None:
        self.player.set_shuffle(bool(enabled))
        self.queue.set_shuffle(bool(enabled))
        self._refresh_queue_dialog()
        self._schedule_state_save()

    def cycle_repeat(self) -> None:
        order = ("off", "all", "one")
        try:
            index = order.index(self.queue.repeat)
        except ValueError:
            index = 0
        mode = order[(index + 1) % len(order)]
        self.queue.set_repeat(mode)
        self.player.set_repeat(mode)
        self._schedule_state_save()

    def set_speed(self, value: float) -> None:
        self.engine.set_speed(float(value))
        self.player.set_speed(self.engine.speed)
        self._schedule_state_save()

    def set_sleep(self, value) -> None:
        self._sleep_timer.stop()
        self._sleep_end_path = ""
        if value in (0, "0", "", None, False):
            self.player.set_sleep("")
            return
        if value == "end":
            path = self.queue.current_path
            if not path:
                self.player.set_sleep("")
                self.notify.emit(
                    "Play a track before using the end-of-track timer.", "info")
                return
            self._sleep_end_path = path
            self.player.set_sleep("End of track")
            return
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            self.player.set_sleep("")
            return
        if minutes <= 0:
            self.player.set_sleep("")
            return
        self._sleep_timer.start(minutes * 60 * 1000)
        self.player.set_sleep(f"{minutes} min")

    def _sleep_timeout(self) -> None:
        if self.engine.state == "playing":
            self.engine.pause()
        self.player.set_sleep("")
        self.notify.emit("Sleep timer: playback paused.", "info")

    # -- dialogs -----------------------------------------------------------
    def open_equalizer(self) -> None:
        if self._eq_dialog is None:
            dialog = EqualizerDialog(self._tokens, self.tab.window())
            dialog.changed.connect(self._apply_equalizer_changed)
            self._eq_dialog = dialog
        dialog = self._eq_dialog
        try:
            devices = self.engine.output_devices()
        except Exception:  # noqa: BLE001 - audio backend may be unavailable
            devices = []
        dialog.set_devices(devices, self._output_device)
        dialog.set_values(
            self._eq_gains,
            self._eq_preamp,
            float(self._cfg("music_crossfade", 0.0) or 0.0),
            bool(self._cfg("music_gapless", True)),
            bool(self._cfg("music_replaygain", True)),
            bool(self._cfg("music_fetch_artwork", True)),
            self._output_device,
        )
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _apply_equalizer_changed(self, values: dict) -> None:
        gains = list(values.get("gains") or [])
        self._eq_gains = [
            max(-12.0, min(12.0, float(value or 0.0)))
            for value in (gains + [0.0] * len(EQ_FREQS))[: len(EQ_FREQS)]
        ]
        self._eq_preamp = max(
            -12.0, min(12.0, float(values.get("preamp", 0.0) or 0.0)))
        enabled = (
            any(abs(gain) > 0.01 for gain in self._eq_gains)
            or abs(self._eq_preamp) > 0.01
        )
        self.engine.set_equalizer(
            self._eq_gains, self._eq_preamp, enabled=enabled)
        self.config.data["music_crossfade"] = float(
            values.get("crossfade", 0.0) or 0.0)
        self.config.data["music_gapless"] = bool(
            values.get("gapless", True))
        self.config.data["music_replaygain"] = bool(
            values.get("replaygain", True))
        self.config.data["music_fetch_artwork"] = bool(
            values.get("fetch_artwork", True))
        self.engine.set_crossfade(
            float(values.get("crossfade", 0.0) or 0.0))
        self.engine.set_gapless(bool(values.get("gapless", True)))
        self.engine.set_replaygain_enabled(
            bool(values.get("replaygain", True)))
        device = str(values.get("output_device") or "")
        if norm_path(device) != norm_path(self._output_device) or (
            device != self._output_device
        ):
            self._output_device = device
            self.engine.set_output_device(device)
        self._save_config()
        self._schedule_state_save()

    def open_queue(self) -> None:
        if self._queue_dialog is None:
            dialog = QueueDialog(self._tokens, self.tab.window())
            dialog.play_requested.connect(self._queue_play)
            dialog.remove_requested.connect(self._queue_remove)
            dialog.clear_requested.connect(self._queue_clear)
            dialog.move_requested.connect(self._queue_move)
            self._queue_dialog = dialog
        self._refresh_queue_dialog()
        self._queue_dialog.show()
        self._queue_dialog.raise_()
        self._queue_dialog.activateWindow()

    def _refresh_queue_dialog(self) -> None:
        if self._queue_dialog is None:
            return
        paths = self.queue.order_paths()
        titles = []
        for path in paths:
            track = self._track_info(path)
            artist = track.artist or track.album_artist
            titles.append(
                f"{track.title} — {artist}" if artist else track.title)
        self._queue_dialog.set_items(
            paths, titles, self.queue.current_path or "")

    def _queue_play(self, index: int) -> None:
        paths = self.queue.order_paths()
        if 0 <= index < len(paths) and self.queue.set_current(paths[index]):
            self._start_current(0.0)

    def _queue_remove(self, index: int) -> None:
        paths = self.queue.order_paths()
        if not (0 <= index < len(paths)):
            return
        path = paths[index]
        was_current = (
            norm_path(path) == norm_path(self.queue.current_path or ""))
        self.queue.remove(path)
        if was_current:
            if self.queue.count:
                self._start_current(0.0)
            else:
                self.engine.stop()
                self.player.clear_now_playing()
                self._current_path = ""
                self._resume_path = ""
                self._resume_position = 0.0
        self._refresh_queue_dialog()
        self._schedule_state_save()

    def _queue_clear(self) -> None:
        self.queue.clear()
        self.engine.stop()
        self.player.clear_now_playing()
        self.mini.hide()
        self._current_path = ""
        self._resume_path = ""
        self._resume_position = 0.0
        self._refresh_queue_dialog()
        self._schedule_state_save()

    def _queue_move(self, from_index: int, to_index: int) -> None:
        if self.queue.move(from_index, to_index):
            self._refresh_queue_dialog()
            self._schedule_state_save()

    def toggle_mini(self) -> None:
        if self.mini.isVisible():
            self.mini.hide()
            return
        if self._current_path:
            self.mini.set_info(
                self._track_info(self._current_path),
                self._cover_for(self._track_info(self._current_path), request=False),
            )
            self.mini.set_state(self.engine.state)
        self.mini.show()
        self.mini.raise_()

    def _restore_from_mini(self) -> None:
        self.mini.hide()
        self.show_main_requested.emit()

    # -- library actions ---------------------------------------------------
    def refresh_library(self, manual: bool = False) -> None:
        if self._scanning:
            return
        self._scanning = True
        self._manual_scan = bool(manual)
        self._scan_cancel = threading.Event()
        self.tab.set_scanning(True)
        folders = self.sources()
        include_videos = self._include_videos()
        cancel = self._scan_cancel

        def worker() -> None:
            try:
                tracks = self.library.scan(
                    folders,
                    include_videos=include_videos,
                    progress=lambda done, total, path: self.scan_progress.emit(
                        done, total, path),
                    cancelled=cancel,
                )
                try:
                    self.library.save()
                except OSError:
                    pass
                self.scan_finished.emit(len(tracks), cancel.is_set())
            except Exception as exc:  # noqa: BLE001 - report scan failures
                self.scan_failed.emit(str(exc))

        self._scan_thread = threading.Thread(
            target=worker, name="music-scan", daemon=True)
        self._scan_thread.start()

    def cancel_scan(self) -> None:
        if self._scan_cancel is not None:
            self._scan_cancel.set()

    def _on_scan_progress(self, done: int, total: int, path: str) -> None:
        self.tab.set_scan_progress(done, total, path)

    def _on_scan_finished(self, count: int, cancelled: bool) -> None:
        self._scanning = False
        self._scan_thread = None
        self._scan_cancel = None
        self.tab.set_scanning(False)
        self.tab.refresh()
        self._refresh_queue_dialog()
        if self._manual_scan:
            if cancelled:
                self.notify.emit("Music scan cancelled.", "info")
            else:
                self.notify.emit(
                    f"Music library updated: {count} tracks.", "success")
        self._manual_scan = False

    def _on_scan_failed(self, message: str) -> None:
        self._scanning = False
        self._scan_thread = None
        self._scan_cancel = None
        self.tab.set_scanning(False)
        self.tab.refresh()
        self._manual_scan = False
        self.notify.emit(f"Music scan failed: {message}", "error")

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self.tab.window(), "Add a music folder", str(Path.home()))
        if folder:
            self.add_folders([folder])

    def add_folders(self, folders) -> None:
        extras = self._extra_folders()
        seen = {norm_path(path) for path in extras}
        output = self._output_folder()
        if norm_path(output) not in seen:
            seen.add(norm_path(output))
        added = 0
        for raw in folders:
            path = str(raw or "").strip()
            if not path or not Path(path).is_dir():
                continue
            key = norm_path(path)
            if key in seen:
                continue
            seen.add(key)
            extras.append(path)
            added += 1
        if not added:
            self.notify.emit("That folder is already in the library.", "info")
            return
        self.config.data["music_extra_folders"] = extras
        self._save_config()
        self.refresh_library(True)

    def remove_folder(self, path: str) -> None:
        key = norm_path(path)
        extras = [
            folder for folder in self._extra_folders()
            if norm_path(folder) != key
        ]
        if len(extras) == len(self._extra_folders()):
            self.notify.emit(
                "The download folder is always scanned and cannot be removed.",
                "info",
            )
            return
        self.config.data["music_extra_folders"] = extras
        self._save_config()
        self.refresh_library(True)

    def show_in_folder(self, path: str) -> None:
        folder = Path(path).parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def toggle_favorite(self, path: str) -> None:
        self.library.toggle_favorite(path)
        try:
            self.library.save()
        except OSError:
            pass
        self.tab.refresh()

    def create_playlist(self) -> None:
        name, ok = QInputDialog.getText(
            self.tab.window(), "New playlist", "Playlist name:", text="New playlist")
        if not ok:
            return
        created = self.library.create_playlist(name)
        try:
            self.library.save()
        except OSError:
            pass
        self.tab.refresh()
        self.notify.emit(f"Created playlist “{created}”.", "success")

    def rename_playlist(self, name: str) -> None:
        new_name, ok = QInputDialog.getText(
            self.tab.window(), "Rename playlist", "Playlist name:", text=name)
        if not ok:
            return
        if self.library.rename_playlist(name, new_name):
            try:
                self.library.save()
            except OSError:
                pass
            self.tab.refresh()
            self._refresh_queue_dialog()
        else:
            self.notify.emit(
                "That name is empty or already used by another playlist.",
                "warning",
            )

    def delete_playlist(self, name: str) -> None:
        answer = QMessageBox.question(
            self.tab.window(),
            "Delete playlist",
            f"Delete the playlist “{name}”?\n\nThe music files are not deleted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if self.library.delete_playlist(name):
            try:
                self.library.save()
            except OSError:
                pass
            self.tab.refresh()
            self.notify.emit(f"Deleted playlist “{name}”.", "info")

    def export_playlist(self, name: str) -> None:
        default = str(Path.home() / "Downloads" / f"{name}.m3u")
        target, _ = QFileDialog.getSaveFileName(
            self.tab.window(), "Export M3U", default, "M3U playlist (*.m3u)")
        if not target:
            return
        try:
            count = self.library.export_m3u(name, target)
        except OSError as exc:
            self.notify.emit(f"Could not export the playlist: {exc}", "error")
            return
        self.notify.emit(f"Exported {count} tracks.", "success")

    def import_m3u(self) -> None:
        source, _ = QFileDialog.getOpenFileName(
            self.tab.window(),
            "Import M3U",
            str(Path.home()),
            "M3U playlist (*.m3u *.m3u8);;All files (*)",
        )
        if not source:
            return
        try:
            name, count = self.library.import_m3u(source)
        except (OSError, ValueError) as exc:
            self.notify.emit(f"Could not import the playlist: {exc}", "error")
            return
        try:
            self.library.save()
        except OSError:
            pass
        self.tab.refresh()
        self.notify.emit(
            f"Imported “{name}” with {count} tracks.", "success")

    def add_to_playlist(self, name: str, paths) -> None:
        added = self.library.add_to_playlist(name, paths)
        if added:
            try:
                self.library.save()
            except OSError:
                pass
            self.tab.refresh()
            self.notify.emit(
                f"Added {added} track{'s' if added != 1 else ''} to “{name}”.",
                "success",
            )
        else:
            self.notify.emit("Those tracks are already in the playlist.", "info")

    def remove_from_playlist(self, name: str, path: str) -> None:
        if self.library.remove_from_playlist(name, path):
            try:
                self.library.save()
            except OSError:
                pass
            self.tab.refresh()

    # -- external hooks ----------------------------------------------------
    def on_output_dir_changed(self) -> None:
        self._schedule_refresh()

    def schedule_refresh(self, delay: int = 1500) -> None:
        self._schedule_refresh(delay)

    def _schedule_refresh(self, delay: int = 1500) -> None:
        self._refresh_timer.start(max(100, int(delay)))

    def apply_theme(self, tokens: dict) -> None:
        self._tokens = dict(tokens)
        self.tab.apply_theme(tokens)
        self.player.apply_theme(tokens)
        self.mini.apply_theme(tokens)
        if self._eq_dialog is not None:
            self._eq_dialog.apply_theme(tokens)
        if self._queue_dialog is not None:
            self._queue_dialog.apply_theme(tokens)
        if self._current_path and self.engine.state in ("playing", "paused"):
            self.player.set_now_playing(
                self._track_info(self._current_path),
                self._cover_for(self._track_info(self._current_path), request=False),
            )

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.cancel_scan()
        thread = self._scan_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._state_timer.stop()
        self._sleep_timer.stop()
        self._refresh_timer.stop()
        try:
            self._state_timer.timeout.disconnect(self._write_state)
        except (TypeError, RuntimeError):
            pass
        self._write_state()
        try:
            if self.library.dirty:
                self.library.save()
        except OSError:
            pass
        self.engine.stop()
        self.mini.hide()
        if self._eq_dialog is not None:
            self._eq_dialog.close()
        if self._queue_dialog is not None:
            self._queue_dialog.close()

