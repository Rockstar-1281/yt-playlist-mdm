#!/usr/bin/env python3
"""
YT Playlist -> Mister Download Manager
=====================================

PyQt6 desktop app that:
  1. reads a YouTube playlist (or single video) with yt-dlp metadata,
  2. shows every entry with a checkbox, title, duration and status,
  3. downloads the selected entries through Mister Download Manager's CLI
     (multi-connection, "IDM-style"), with per-row progress/speed/ETA,
  4. falls back to yt-dlp's native downloader when MDM is not available.

Why not yt-dlp's --external-downloader?
---------------------------------------
yt-dlp only accepts a fixed allow-list (aria2c, axel, curl, wget, httpie, ffmpeg)
for --external-downloader; any other executable raises
"No such external downloader" (yt_dlp/__init__.py).  MDM is therefore driven
directly through its documented CLI:

  misterdownloadmanager-cli --json video-get URL -f FMT -o DIR -c N
      -> MDM resolves the video, downloads each stream over N connections,
         merges audio/video (ffmpeg) and prints one JSON event per line:
         {"event":"progress","downloaded":..,"size":..,"speed":..}
         {"event":"done","path":"..."}
         {"error":"..."}

  misterdownloadmanager-cli --json get URL -o FILE -c N [-H "Header: value"]
      -> direct single-file segmented download (experimental "Direct" mode).

HOW TO CHANGE THE MDM EXECUTABLE PATH IF AUTO-DETECTION FAILS
-------------------------------------------------------------
  In the app:  Settings -> "Mister Download Manager CLI" -> Browse...
               pick `misterdownloadmanager-cli.exe` (or `misterdownloadmanager.exe`;
               the app then uses the sibling CLI, or the app exe with `--cli`).
               Press "Validate" to check it answers `help`.

  By hand:     edit the config file
                 Windows: %APPDATA%\\YTPlaylistMDM\\config.json
                 macOS:   ~/Library/Application Support/YTPlaylistMDM/config.json
                 Linux:   ~/.config/YTPlaylistMDM/config.json
               and set "mdm_cli" to the full executable path (or "auto").

Console-free; run with:  py main.py   (Windows)  /  python3 main.py
"""

from __future__ import annotations

import getpass
import html
import importlib.metadata
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled, DownloadError
except ImportError:  # reported with a dialog in main()
    yt_dlp = None

    class DownloadCancelled(Exception):  # type: ignore[no-redef]
        pass

    class DownloadError(Exception):  # type: ignore[no-redef]
        pass

from PyQt6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QRectF,
    QRunnable,
    QThread,
    QThreadPool,
    QTimer,
    Qt,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontDatabase,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PyQt6.QtNetwork import (
    QLocalServer,
    QLocalSocket,
    QNetworkAccessManager,
    QNetworkRequest,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QScrollArea,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleFactory,
    QStyleOptionSpinBox,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from audio_engine import MAX_CROSSFADE
from browser_bridge import EXTENSION_ID, BridgeServer, is_youtube_url, parse_protocol_url
from music_ui import MusicController
from version import APP_VERSION
from download_state import DownloadSession, job_field
from table_views import RecordTable, DownloadDelegate
from ui_icons import icon

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows
    winreg = None

# --------------------------------------------------------------------------- #
# Constants / platform helpers
# --------------------------------------------------------------------------- #

APP_NAME = "YTPlaylistMDM"
LOG = logging.getLogger(APP_NAME)
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0
CREATE_NEW_PROCESS_GROUP = 0x00000200 if IS_WIN else 0

DEFAULT_CONFIG = {
    "mdm_cli": "auto",
    "output_dir": str(Path.home() / "Downloads"),
    "theme": "dark",
    "engine": "video-get",
    "format": "best",
    "connections": 8,
    "concurrency": 2,
    "subs": "",
    "embed_subs": False,
    "cookies_from_browser": "",
    "skip_downloaded": True,
    "browser_ask_before_download": False,
    "close_to_tray": True,
    "music_crossfade": 0.0,
    "music_gapless": True,
    "music_replaygain": True,
    "music_include_videos": False,
    "music_fetch_artwork": True,
    "music_extra_folders": [],
}

# Quality presets per engine.
FORMAT_LABELS = {
    "best": "Best quality",
    "1080": "Up to 1080p",
    "720": "Up to 720p",
    "360": "Up to 360p",
    "240": "Up to 240p",
    "144": "Up to 144p",
    "audio_original": "Audio only (Original)",
    "audio": "Audio only (MP3 320)",
    "audio_opus": "Audio only (Opus)",
    "audio_flac": "Audio only (FLAC)",
}

VIDEO_FORMAT_KEYS = ("best", "1080", "720", "360", "240", "144")
AUDIO_FORMAT_KEYS = ("audio_original", "audio", "audio_opus", "audio_flac")
AUDIO_CONVERSION_KEYS = ("audio", "audio_opus", "audio_flac")

VIDEO_GET_FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]",
    "720": "bv*[height<=720]+ba/b[height<=720]",
    "360": "bv*[height<=360]+ba/b[height<=360]",
    "240": "bv*[height<=240]+ba/b[height<=240]",
    "144": "bv*[height<=144]+ba/b[height<=144]",
    "audio_original": "ba",
    "audio": "mp3:320",
    "audio_opus": "opus:",
    "audio_flac": "flac:",
}

DIRECT_FORMATS = {
    "best": "b[ext=mp4]/b",
    "1080": "b[height<=1080]",
    "720": "b[height<=720]",
    "360": "b[height<=360]",
    "240": "b[height<=240]",
    "144": "b[height<=144]",
    "audio_original": "ba",
    "audio": "ba",
    "audio_opus": "ba",
    "audio_flac": "ba",
}

NATIVE_FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]",
    "720": "bv*[height<=720]+ba/b[height<=720]",
    "360": "bv*[height<=360]+ba/b[height<=360]",
    "240": "bv*[height<=240]+ba/b[height<=240]",
    "144": "bv*[height<=144]+ba/b[height<=144]",
    "audio_original": "ba/b",
    "audio": "ba/b",
    "audio_opus": "ba/b",
    "audio_flac": "ba/b",
}

THEMES = {
    "dark": {
        "bg": "#121212",
        "surface": "#1E1E1E",
        "surface_alt": "#1A1A1A",
        "surface_raised": "#242424",
        "hover": "#2A2A2A",
        "border": "#2E2E2E",
        "border_strong": "#3A3A3A",
        "text": "#F3F4F6",
        "muted": "#9CA3AF",
        "faint": "#6B7280",
        "emerald": "#10B981",
        "emerald_hover": "#34D399",
        "emerald_soft": "#123326",
        "on_emerald": "#052E1C",
        "success_text": "#34D399",
        "blue": "#2563EB",
        "blue_hover": "#1D4ED8",
        "blue_soft": "#16283F",
        "on_blue": "#FFFFFF",
        "info_text": "#60A5FA",
        "link": "#60A5FA",
        "red": "#EF4444",
        "red_hover": "#F87171",
        "red_soft": "#33201F",
        "on_red": "#FFFFFF",
        "danger_text": "#F87171",
        "amber": "#F59E0B",
        "amber_soft": "#332B17",
        "warning_text": "#FBBF24",
        "focus": "#60A5FA",
        "muted_soft": "#242424",
        "selection": "#23324A",
        "input": "#171717",
    },
    "light": {
        "bg": "#F8FAFC",
        "surface": "#FFFFFF",
        "surface_alt": "#F8FAFC",
        "surface_raised": "#FFFFFF",
        "hover": "#F1F5F9",
        "border": "#E2E8F0",
        "border_strong": "#CBD5E1",
        "text": "#0F172A",
        "muted": "#64748B",
        "faint": "#94A3B8",
        "emerald": "#10B981",
        "emerald_hover": "#0EA371",
        "emerald_soft": "#E6F7F1",
        "on_emerald": "#052E1C",
        "success_text": "#047857",
        "blue": "#2563EB",
        "blue_hover": "#1D4ED8",
        "blue_soft": "#E8F0FE",
        "on_blue": "#FFFFFF",
        "info_text": "#2563EB",
        "link": "#2563EB",
        "red": "#EF4444",
        "red_hover": "#DC2626",
        "red_soft": "#FDECEC",
        "on_red": "#FFFFFF",
        "danger_text": "#B91C1C",
        "amber": "#D97706",
        "amber_soft": "#FEF3E2",
        "warning_text": "#B45309",
        "focus": "#2563EB",
        "muted_soft": "#EEF1F5",
        "selection": "#DBEAFE",
        "input": "#FFFFFF",
    },
}

STATUS_LABELS = {
    "Pending": "Pending",
    "Queued": "Queued",
    "Downloading": "Downloading",
    "Complete": "Completed",
    "Error": "Failed",
    "Paused": "Paused",
    "Cancelled": "Cancelled",
}


def theme_tokens(name: str) -> dict:
    return THEMES.get(name, THEMES["dark"])


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def status_palette(status: str, t: dict) -> tuple[str, str]:
    if status == "Complete":
        return t["success_text"], t["emerald_soft"]
    if status == "Downloading":
        return t["info_text"], t["blue_soft"]
    if status == "Error":
        return t["danger_text"], t["red_soft"]
    if status == "Paused":
        return t["warning_text"], t["amber_soft"]
    if status == "Queued":
        return t["info_text"], t["blue_soft"]
    return t["muted"], t["muted_soft"]


def build_stylesheet(t: dict) -> str:
    return f"""
QWidget {{ color: {t['text']}; font-size: 13px; }}
QMainWindow, QDialog {{ background-color: {t['bg']}; }}
QWidget#root {{ background-color: {t['bg']}; }}
QFrame#headerCard, QFrame#summaryCard, QFrame#footerCard {{
    background-color: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 10px;
}}
QLabel {{ background: transparent; }}
QLabel#brand {{ font-size: 19px; font-weight: 700; color: {t['text']}; }}
QLabel#brandSub {{ color: {t['muted']}; font-size: 12px; }}
QLabel#summaryTitle {{ font-size: 15px; font-weight: 700; color: {t['text']}; }}
QLabel#summaryMeta {{ color: {t['muted']}; font-size: 12px; }}
QLabel#summaryBadge {{
    background-color: {t['emerald_soft']}; color: {t['success_text']};
    border: 1px solid {t['success_text']}; border-radius: 11px;
    padding: 4px 12px; font-weight: 700; font-size: 11px;
}}
QLabel#batchLabel {{ font-weight: 700; color: {t['text']}; }}
QLabel#muted {{ color: {t['muted']}; }}
QLabel#filterCount {{ color: {t['muted']}; font-size: 11px; }}
QLabel#banner {{
    background-color: {t['amber_soft']}; color: {t['warning_text']};
    border: 1px solid {t['warning_text']}; border-radius: 8px; padding: 8px 12px;
}}
QLabel#status {{ color: {t['muted']}; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {t['input']}; border: 1px solid {t['border_strong']};
    border-radius: 7px; padding: 6px 9px;
    selection-background-color: {t['blue']}; selection-color: #FFFFFF;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {t['blue']};
}}
QLineEdit#search {{ font-size: 12px; }}
QSpinBox, QDoubleSpinBox {{ padding-right: 26px; }}
QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border; width: 20px;
    background-color: {t['surface_raised']};
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-position: top right;
    border-left: 1px solid {t['border_strong']};
    border-top-right-radius: 6px;
    margin: 1px 1px 0 0;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-position: bottom right;
    border-left: 1px solid {t['border_strong']};
    border-top: 1px solid {t['border']};
    border-bottom-right-radius: 6px;
    margin: 0 1px 1px 0;
}}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
    background-color: {t['hover']};
}}
QComboBox QAbstractItemView {{
    background-color: {t['surface']}; border: 1px solid {t['border_strong']};
    selection-background-color: {t['blue_soft']}; selection-color: {t['text']};
    outline: none;
}}
QPushButton {{
    background-color: {t['surface_raised']}; border: 1px solid {t['border_strong']};
    border-radius: 7px; padding: 6px 14px; font-weight: 600;
}}
QPushButton:hover {{ background-color: {t['hover']}; }}
QPushButton:pressed {{ background-color: {t['surface_alt']}; }}
QPushButton:focus {{ border-color: {t['focus']}; }}
QPushButton#ghost:focus {{ border: 1px solid {t['focus']}; }}
QPushButton:disabled {{
    color: {t['faint']}; border-color: {t['border']};
    background-color: {t['surface_alt']};
}}
QPushButton#primary {{
    background-color: {t['emerald']}; border-color: {t['emerald']};
    color: {t['on_emerald']};
}}
QPushButton#primary:hover {{
    background-color: {t['emerald_hover']}; border-color: {t['emerald_hover']};
}}
QPushButton#primary:disabled {{
    background-color: {t['emerald_soft']}; border-color: transparent;
    color: {t['faint']};
}}
QPushButton#accent {{
    background-color: {t['blue']}; border-color: {t['blue']}; color: {t['on_blue']};
}}
QPushButton#accent:hover {{
    background-color: {t['blue_hover']}; border-color: {t['blue_hover']};
}}
QPushButton#accent:disabled {{
    background-color: {t['blue_soft']}; border-color: transparent;
    color: {t['faint']};
}}
QPushButton#danger {{
    background-color: transparent; border-color: {t['danger_text']}; color: {t['danger_text']};
}}
QPushButton#danger:hover {{ background-color: {t['red_soft']}; }}
QPushButton#danger:disabled {{
    background-color: transparent; border-color: {t['border']};
    color: {t['faint']};
}}
QPushButton#ghost {{
    background-color: transparent; border-color: transparent; color: {t['muted']};
}}
QPushButton#ghost:hover {{
    background-color: {t['hover']}; color: {t['text']};
}}
QTableView {{
    background-color: {t['surface']}; alternate-background-color: {t['surface_alt']};
    border: 1px solid {t['border']}; border-radius: 10px;
    gridline-color: transparent; outline: none;
    selection-background-color: {t['selection']}; selection-color: {t['text']};
}}
QTableView:focus {{ border-color: {t['focus']}; }}
QTableView::item {{
    padding: 6px 8px; border-bottom: 1px solid {t['border']};
}}
QTableView::item:hover {{ background-color: {t['hover']}; }}
QTableView::item:selected {{ background-color: {t['selection']}; color: {t['text']}; }}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{
    background-color: {t['surface']}; color: {t['muted']}; border: none;
    padding: 9px 8px; border-bottom: 1px solid {t['border_strong']};
    font-size: 11px; font-weight: 700;
}}
QTableCornerButton::section {{ background: {t['surface']}; border: none; }}
QProgressBar {{
    background-color: {t['surface_alt']}; border: none; border-radius: 3px;
}}
QProgressBar::chunk {{ background-color: {t['blue']}; border-radius: 3px; }}
QCheckBox {{ spacing: 7px; }}
QTabWidget::pane {{
    border: none; background: transparent; top: -1px;
}}
QTabBar {{ background: transparent; }}
QTabBar::tab {{
    background: transparent; color: {t['muted']};
    border: 1px solid transparent; border-radius: 7px;
    padding: 7px 18px; margin-right: 4px; font-weight: 600;
}}
QTabBar::tab:hover {{ background-color: {t['hover']}; color: {t['text']}; }}
QTabBar::tab:selected {{
    background-color: {t['surface']}; color: {t['text']};
    border-color: {t['border']};
}}
QToolButton#rowMenu {{
    background: transparent; border: none; border-radius: 5px;
    color: {t['muted']}; font-size: 16px; padding: 1px 5px;
}}
QToolButton#rowMenu:hover {{ background-color: {t['hover']}; color: {t['text']}; }}
QMenu {{
    background-color: {t['surface_raised']}; border: 1px solid {t['border_strong']};
    border-radius: 8px; padding: 6px;
}}
QMenu::item {{ padding: 7px 24px 7px 12px; border-radius: 5px; }}
QMenu::item:selected {{ background-color: {t['hover']}; }}
QMenu::item:disabled {{ color: {t['faint']}; }}
QMenu::separator {{ height: 1px; background: {t['border']}; margin: 5px 8px; }}
QToolTip {{
    background-color: {t['surface_raised']}; color: {t['text']};
    border: 1px solid {t['border_strong']}; padding: 5px;
}}
QStatusBar {{ background: {t['bg']}; color: {t['muted']}; border-top: 1px solid {t['border']}; }}
QStatusBar::item {{ border: none; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{
    background: {t['border_strong']}; border-radius: 5px; min-height: 30px;
}}
QScrollBar::handle:vertical:hover {{ background: {t['faint']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{
    background: {t['border_strong']}; border-radius: 5px; min-width: 30px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
"""


def build_palette(t: dict) -> QPalette:
    palette = QPalette()
    role = QPalette.ColorRole
    palette.setColor(role.Window, QColor(t["bg"]))
    palette.setColor(role.WindowText, QColor(t["text"]))
    palette.setColor(role.Base, QColor(t["surface"]))
    palette.setColor(role.AlternateBase, QColor(t["surface_alt"]))
    palette.setColor(role.Text, QColor(t["text"]))
    palette.setColor(role.Button, QColor(t["surface_raised"]))
    palette.setColor(role.ButtonText, QColor(t["text"]))
    palette.setColor(role.BrightText, QColor(t["red"]))
    palette.setColor(role.Highlight, QColor(t["blue"]))
    palette.setColor(role.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(role.ToolTipBase, QColor(t["surface_raised"]))
    palette.setColor(role.ToolTipText, QColor(t["text"]))
    palette.setColor(role.PlaceholderText, QColor(t["muted"]))
    palette.setColor(role.Link, QColor(t["link"]))
    palette.setColor(role.Light, QColor(t["border_strong"]))
    palette.setColor(role.Midlight, QColor(t["border"]))
    palette.setColor(role.Mid, QColor(t["border_strong"]))
    palette.setColor(role.Dark, QColor(t["bg"]))
    palette.setColor(role.Shadow, QColor("#000000"))
    if hasattr(role, "Accent"):
        palette.setColor(role.Accent, QColor(t["blue"]))
    disabled = QPalette.ColorGroup.Disabled
    palette.setColor(disabled, role.WindowText, QColor(t["faint"]))
    palette.setColor(disabled, role.Text, QColor(t["faint"]))
    palette.setColor(disabled, role.ButtonText, QColor(t["faint"]))
    palette.setColor(disabled, role.Base, QColor(t["surface_alt"]))
    palette.setColor(disabled, role.Button, QColor(t["surface_alt"]))
    palette.setColor(disabled, role.Highlight, QColor(t["border_strong"]))
    palette.setColor(disabled, role.HighlightedText, QColor(t["muted"]))
    palette.setColor(disabled, role.PlaceholderText, QColor(t["faint"]))
    return palette


class ThemedStyle(QProxyStyle):
    """Fusion with hand-drawn checkbox indicators that follow the app theme."""

    def __init__(self, base: Optional[QStyle], tokens: dict):
        super().__init__(base)
        self._tokens = tokens

    def set_tokens(self, tokens: dict) -> None:
        self._tokens = tokens

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option,
        painter: QPainter,
        widget: Optional[QWidget] = None,
    ) -> None:
        if element == QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            self._draw_checkbox(option, painter)
            return
        super().drawPrimitive(element, option, painter, widget)

    def _draw_checkbox(self, option, painter: QPainter) -> None:
        t = self._tokens
        state = option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        checked = bool(state & QStyle.StateFlag.State_On)
        partial = bool(state & QStyle.StateFlag.State_NoChange)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        pressed = bool(state & QStyle.StateFlag.State_Sunken)

        side = min(option.rect.width(), option.rect.height())
        rect = QRectF(
            option.rect.x() + (option.rect.width() - side) / 2,
            option.rect.y() + (option.rect.height() - side) / 2,
            side,
            side,
        ).adjusted(1, 1, -1, -1)

        if not enabled:
            fill = t["surface_alt"]
            border = t["border"]
            mark = t["faint"]
        elif checked or partial:
            fill = t["emerald_hover"] if pressed else t["emerald"]
            border = fill
            mark = "#FFFFFF"
        else:
            fill = t["input"]
            border = t["blue"] if hovered else t["border_strong"]
            mark = t["text"]

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(border))
        pen.setWidthF(1.3)
        painter.setPen(pen)
        painter.setBrush(QBrush(QColor(fill)))
        painter.drawRoundedRect(rect, 3.5, 3.5)

        if partial:
            line_path = QPainterPath()
            line_path.moveTo(rect.left() + rect.width() * 0.27, rect.center().y())
            line_path.lineTo(rect.right() - rect.width() * 0.27, rect.center().y())
            line = QPen(QColor(mark))
            line.setWidthF(max(1.6, rect.width() * 0.12))
            line.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(line)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(line_path)
        elif checked:
            path = QPainterPath()
            path.moveTo(rect.left() + rect.width() * 0.26, rect.top() + rect.height() * 0.53)
            path.lineTo(rect.left() + rect.width() * 0.44, rect.top() + rect.height() * 0.71)
            path.lineTo(rect.left() + rect.width() * 0.75, rect.top() + rect.height() * 0.31)
            line = QPen(QColor(mark))
            line.setWidthF(max(1.7, rect.width() * 0.13))
            line.setCapStyle(Qt.PenCapStyle.RoundCap)
            line.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(line)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        painter.restore()


class ThemedSpinBox(QSpinBox):
    """QSpinBox whose up/down triangles stay visible under a styled QSS."""

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        style = self.style()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        group = (
            QPalette.ColorGroup.Normal
            if self.isEnabled()
            else QPalette.ColorGroup.Disabled
        )
        painter.setBrush(QBrush(self.palette().color(group, QPalette.ColorRole.PlaceholderText)))
        for up, sub in (
            (True, QStyle.SubControl.SC_SpinBoxUp),
            (False, QStyle.SubControl.SC_SpinBoxDown),
        ):
            rect = style.subControlRect(
                QStyle.ComplexControl.CC_SpinBox, option, sub, self
            )
            if rect.isNull():
                continue
            width = min(rect.width() * 0.5, 7.0)
            height = min(rect.height() * 0.45, 4.5)
            cx, cy = rect.center().x(), rect.center().y()
            path = QPainterPath()
            if up:
                path.moveTo(cx - width / 2, cy + height / 2)
                path.lineTo(cx + width / 2, cy + height / 2)
                path.lineTo(cx, cy - height / 2)
            else:
                path.moveTo(cx - width / 2, cy - height / 2)
                path.lineTo(cx + width / 2, cy - height / 2)
                path.lineTo(cx, cy + height / 2)
            path.closeSubpath()
            painter.drawPath(path)
        painter.end()


_FFMPEG_CACHE: tuple[float, Optional[str]] = (0.0, None)


def find_ffmpeg_cached(max_age: float = 30.0) -> Optional[str]:
    """find_ffmpeg() with a short cache; a fresh install is still noticed."""
    global _FFMPEG_CACHE
    stamp, value = _FFMPEG_CACHE
    now = time.monotonic()
    if stamp and now - stamp < max_age:
        return value
    value = find_ffmpeg()
    _FFMPEG_CACHE = (now, value)
    return value


def child_env() -> dict:
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    helper_dirs: list[str] = []
    ffmpeg_dir = find_ffmpeg_cached()
    if ffmpeg_dir:
        helper_dirs.append(ffmpeg_dir)
    helper_dirs.extend(_bundled_helper_dirs())
    for scripts in (Path(sys.executable).resolve().parent / "Scripts",
                    Path(sys.prefix) / "Scripts"):
        try:
            if scripts.is_dir():
                helper_dirs.append(str(scripts))
        except OSError:
            continue

    if helper_dirs:
        path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
        current = env.get(path_key, "")
        parts = [str(Path(p)) for p in current.split(os.pathsep) if p]
        seen = {p.lower() for p in parts}
        prepend = []
        for directory in helper_dirs:
            key = directory.lower()
            if key not in seen:
                seen.add(key)
                prepend.append(directory)
        if prepend:
            env[path_key] = os.pathsep.join([*prepend, *parts])
    return env


def popen_process(cmd: list[str], **overrides):
    """Popen with UTF-8 pipes; MDM/yt-dlp output is parsed line by line."""
    kwargs = dict(
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=child_env(),
    )
    if IS_WIN:
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    kwargs.update(overrides)
    return subprocess.Popen(cmd, **kwargs)


def stop_process(proc: Optional[subprocess.Popen]) -> None:
    """Ask the child to pause (MDM handles Ctrl+C gracefully) then force it."""
    if proc is None or proc.poll() is not None:
        return
    if IS_WIN:
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            proc.wait(timeout=5)
            return
        except Exception:
            pass
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                timeout=10,
            )
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            return


def stop_process_async(proc: Optional[subprocess.Popen]) -> None:
    """stop_process() on a helper thread, so the GUI thread never waits on it.

    The thread is non-daemon on purpose: the interpreter finishes the stop
    before exiting instead of leaving an orphaned download process behind.
    """
    if proc is None or proc.poll() is not None:
        return
    threading.Thread(
        target=stop_process, args=(proc,), name="stop-process", daemon=False
    ).start()


# --------------------------------------------------------------------------- #
# Small formatting / path helpers
# --------------------------------------------------------------------------- #

def sanitize_name(name: str, max_len: int = 120) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    name = name or "video"
    if re.fullmatch(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", name, re.IGNORECASE):
        name = f"_{name}"
    return name[:max_len]


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(2, 1000):
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
    return path


_RESERVED_PATHS: set[str] = set()
_RESERVED_LOCK = threading.Lock()


def reserve_unique_path(path: Path) -> Path:
    """Like unique_path(), but safe when several workers pick names at once.

    unique_path() only looks at the disk, so two workers choosing the same name
    before either has created its file would both get it. Reserved names are
    remembered for the lifetime of the process.
    """
    with _RESERVED_LOCK:
        candidate = path
        stem, suffix = path.stem, path.suffix
        for i in range(2, 1000):
            key = str(candidate).lower()
            if not candidate.exists() and key not in _RESERVED_PATHS:
                _RESERVED_PATHS.add(key)
                return candidate
            candidate = path.with_name(f"{stem} ({i}){suffix}")
        return candidate


def safe_int(value, default: int, lo: int, hi: int) -> int:
    """int() that never raises: junk falls back to `default`, then clamps."""
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(lo, min(hi, number))


def safe_float(value, default: float, lo: float, hi: float) -> float:
    """float() that never raises: junk falls back to `default`, then clamps."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(lo, min(hi, number))


class DownloadArchive:
    """Remembers finished downloads per playlist folder (video id -> file path).

    A video only counts as downloaded while its file still exists, so deleting
    a file makes it eligible again. It is kept by the app, so it works for all
    three engines (MDM cannot use yt-dlp's --download-archive).
    """

    FILENAME = ".ytpl-downloaded.tsv"

    def __init__(self, folder: Path) -> None:
        self.path = Path(folder) / self.FILENAME
        self._entries: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        for line in text.splitlines():
            video_id, sep, file_path = line.partition("\t")
            if sep and video_id and file_path:
                self._entries[video_id] = file_path  # later lines win

    def lookup(self, video_id: str) -> Optional[str]:
        file_path = self._entries.get(video_id)
        if file_path and Path(file_path).is_file():
            return file_path
        return None

    def add(self, video_id: str, file_path: str) -> None:
        if not video_id or not file_path:
            return
        if any(ch in video_id + file_path for ch in "\t\r\n"):
            return
        if self._entries.get(video_id) == file_path:
            return
        self._entries[video_id] = file_path
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(f"{video_id}\t{file_path}\n")
        except OSError as exc:
            LOG.warning("Could not update %s: %s", self.path, exc)


MEDIA_EXTENSIONS = frozenset({
    "3gp", "aac", "avi", "flac", "m4a", "m4v", "mkv", "mov", "mp3",
    "mp4", "mpeg", "mpg", "oga", "ogg", "opus", "wav", "webm", "wmv",
})


def scan_downloaded_files(folder: Path) -> dict[str, Path]:
    """Map video ids to finished media files named like ``Title [<id>].mp4``.

    The native and direct engines put the id in brackets before the extension,
    so their files are recognised even when the archive is missing. Temporary
    files (``.part``, ``.ytdl``, ...) and non-media files are ignored.
    """
    found: dict[str, Path] = {}
    try:
        entries = list(Path(folder).iterdir())
    except OSError:
        return found
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        if entry.suffix.lower().lstrip(".") not in MEDIA_EXTENSIONS:
            continue
        match = re.search(r"\[([^\[\]]+)\]\.[^.]+$", entry.name)
        if match:
            found[match.group(1)] = entry
    return found


def playlist_folder_candidates(root: Path, current: Optional[Path] = None) -> list[Path]:
    """The current playlist folder plus the other playlist folders under root.

    The app saves each playlist in its own folder directly under the download
    folder, so one level of subfolders covers every playlist.
    """
    folders: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            folders.append(path)

    if current is not None:
        add(Path(current))
    try:
        for entry in Path(root).iterdir():
            try:
                if entry.is_dir():
                    add(entry)
            except OSError:
                continue
    except OSError:
        pass
    return folders


class DownloadedIndex:
    """Answers "was this song downloaded before?" across playlist folders.

    The app's archives are checked first (they also cover MDM video-get, whose
    files carry no id), then the files actually present in the folders, so
    downloads made outside the app are recognised too. Folders are checked in
    order, so the current playlist's own copy wins.
    """

    def __init__(self, folders) -> None:
        if isinstance(folders, (str, Path)):
            folders = [folders]
        self.folders = [Path(folder) for folder in folders]
        self.archives = [DownloadArchive(folder) for folder in self.folders]
        self.files: dict[str, Path] = {}
        for folder in self.folders:
            for video_id, path in scan_downloaded_files(folder).items():
                self.files.setdefault(video_id, path)

    def find(self, video_id: str) -> Optional[str]:
        for archive in self.archives:
            file_path = archive.lookup(video_id)
            if file_path:
                return file_path
        found = self.files.get(video_id)
        if found is not None:
            try:
                if found.is_file():
                    return str(found)
            except OSError:
                pass
        return None


def format_duration(seconds) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "—"
    if total <= 0:
        return "—"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_speed(bytes_per_sec) -> str:
    try:
        value = float(bytes_per_sec or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if value < 1024 or unit == "GB/s":
            return f"{value:.1f} {unit}" if unit != "B/s" else f"{value:.0f} {unit}"
        value /= 1024
    return ""


def format_eta(seconds) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_size(num_bytes) -> str:
    try:
        value = float(num_bytes or 0)
    except (TypeError, ValueError):
        return "0 B"
    if value <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{value:.0f} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return "0 B"


def elide_text(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def parse_cookies_from_browser(value: str):
    """Parse yt-dlp's BROWSER[+KEYRING][:PROFILE][::CONTAINER] syntax."""
    value = (value or "").strip()
    if not value:
        return None
    container = None
    if "::" in value:
        value, container = value.split("::", 1)
    profile = None
    if ":" in value:
        value, profile = value.split(":", 1)
    keyring = None
    if "+" in value:  # only the browser part can carry a keyring
        value, keyring = value.split("+", 1)
    browser = value.strip().lower()
    if not browser:
        return None
    return (browser, profile or None, keyring or None, container or None)


def _app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        # PyInstaller 6 puts bundled data under _internal, which is sys._MEIPASS.
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def _asset_path(name: str) -> Path:
    return _app_base_dir() / "assets" / name


def _extension_dir() -> Path:
    exe_dir = Path(sys.executable).resolve().parent
    candidates = (
        exe_dir / "extension",
        _app_base_dir() / "extension",
        Path(__file__).resolve().parent / "extension",
    )
    for candidate in candidates:
        try:
            if (candidate / "manifest.json").is_file():
                return candidate
        except OSError:
            continue
    return candidates[0]


def _bundled_helper_dirs() -> list[str]:
    base = _app_base_dir()
    dirs: list[str] = []
    for candidate in (base / "bin", base / "bin" / "yt-dlp"):
        try:
            if candidate.is_dir():
                dirs.append(str(candidate))
        except OSError:
            continue
    return dirs


def _prepend_bundled_paths() -> None:
    """Make the bundled ffmpeg/yt-dlp/Deno visible to in-process yt-dlp."""
    dirs = _bundled_helper_dirs()
    if not dirs:
        return
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    seen = {part.lower() for part in parts}
    prepend = [directory for directory in dirs if directory.lower() not in seen]
    if prepend:
        os.environ["PATH"] = os.pathsep.join([*prepend, *parts])


def find_ffmpeg() -> Optional[str]:
    """Return the directory containing ffmpeg (for yt-dlp), or None."""
    candidates: list[Path] = []
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(Path(found))
    base = _app_base_dir()
    candidates.extend((
        base / "bin" / "ffmpeg.exe",
        base / "ffmpeg.exe",
        base / "ffmpeg" / "bin" / "ffmpeg.exe",
    ))
    if IS_WIN:
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates.append(local / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
        packages = local / "Microsoft" / "WinGet" / "Packages"
        if packages.is_dir():
            candidates.extend(sorted(
                packages.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"), reverse=True))
        candidates.append(Path("C:/ffmpeg/bin/ffmpeg.exe"))
    elif IS_MAC:
        candidates.extend((Path("/opt/homebrew/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg")))
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate.parent)
        except OSError:
            continue
    return None


def find_ffmpeg_exe() -> Optional[str]:
    """Return the ffmpeg executable path, not just its directory."""
    directory = find_ffmpeg()
    if not directory:
        return None
    executable = Path(directory) / ("ffmpeg.exe" if IS_WIN else "ffmpeg")
    try:
        if executable.is_file():
            return str(executable)
    except OSError:
        pass
    return None


def find_js_runtime() -> Optional[str]:
    """Return a yt-dlp supported JS runtime name, or None."""
    for bundled in (
        _app_base_dir() / "bin" / "deno.exe",
        _app_base_dir() / "bin" / "yt-dlp" / "deno.exe",
    ):
        try:
            if bundled.is_file():
                return "deno"
        except OSError:
            continue
    for exe, runtime in (("deno", "deno"), ("node", "node"), ("bun", "bun"),
                         ("qjs", "quickjs"), ("quickjs", "quickjs")):
        if shutil.which(exe):
            return runtime
    if IS_WIN:
        node = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "nodejs" / "node.exe"
        try:
            if node.is_file():
                return "node"
        except OSError:
            pass
    return None


def cookie_read_failed(message: str) -> bool:
    lowered = (message or "").lower()
    return "could not copy" in lowered and "cookie database" in lowered


def config_dir() -> Path:
    if IS_WIN:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif IS_MAC:
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / APP_NAME


def startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --background'
    return (
        f'"{Path(sys.executable).resolve()}" '
        f'"{Path(__file__).resolve()}" --background'
    )


def is_start_with_windows() -> bool:
    if not IS_WIN or winreg is None:
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, APP_NAME)
            return bool(value)
    except OSError:
        return False


def set_start_with_windows(enabled: bool) -> bool:
    if not IS_WIN or winreg is None:
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        LOG.warning("Could not update the Windows startup entry: %s", exc)
        return False


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

class ConfigManager:
    """JSON config, written atomically on save."""

    def __init__(self) -> None:
        self.path = config_dir() / "config.json"
        self.data = dict(DEFAULT_CONFIG)
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(DEFAULT_CONFIG)
                merged.update({k: v for k, v in raw.items() if k in DEFAULT_CONFIG})
                self.data = merged
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError):
            # Corrupt config: keep defaults, do not destroy the user's file yet.
            pass
        self._clamp()

    def _clamp(self) -> None:
        self.data["connections"] = safe_int(self.data.get("connections") or 8, 8, 1, 128)
        self.data["concurrency"] = safe_int(self.data.get("concurrency") or 2, 2, 1, 4)
        self.data["skip_downloaded"] = bool(self.data.get("skip_downloaded", True))
        self.data["browser_ask_before_download"] = bool(
            self.data.get("browser_ask_before_download", False)
        )
        self.data["close_to_tray"] = bool(self.data.get("close_to_tray", True))
        self.data["music_crossfade"] = safe_float(
            self.data.get("music_crossfade"), 0.0, 0.0, MAX_CROSSFADE
        )
        self.data["music_gapless"] = bool(self.data.get("music_gapless", True))
        self.data["music_replaygain"] = bool(
            self.data.get("music_replaygain", True)
        )
        self.data["music_include_videos"] = bool(
            self.data.get("music_include_videos", False)
        )
        self.data["music_fetch_artwork"] = bool(
            self.data.get("music_fetch_artwork", True)
        )
        if not isinstance(self.data.get("music_extra_folders"), list):
            self.data["music_extra_folders"] = []
        if self.data.get("theme") not in ("dark", "light"):
            self.data["theme"] = "dark"
        if self.data.get("engine") not in ("video-get", "direct", "native"):
            self.data["engine"] = "video-get"
        if self.data.get("format") not in FORMAT_LABELS:
            self.data["format"] = "best"

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str, default=None):
        return self.data.get(key, default)


# --------------------------------------------------------------------------- #
# MDM discovery / validation
# --------------------------------------------------------------------------- #

@dataclass
class MdmTool:
    exe: str
    prefix: list[str] = field(default_factory=list)

    def build(self, *args) -> list[str]:
        return [self.exe, *self.prefix, *[str(a) for a in args]]


class MdmLocator:
    ENGINE_NAMES = ["mdm-video-engine.exe", "mdm-video-engine"]
    CLI_NAMES = ["misterdownloadmanager-cli.exe", "misterdownloadmanager-cli"]
    APP_NAMES = ["misterdownloadmanager.exe", "misterdownloadmanager"]

    @classmethod
    def candidates(cls):
        seen = set()

        def emit(path: Path):
            try:
                key = str(path).lower()
            except Exception:
                return
            if key not in seen:
                seen.add(key)
                return path
            return None

        base = _app_base_dir()
        for folder in (base / "engine", base):
            for name in cls.ENGINE_NAMES:
                cand = folder / name
                if emit(cand) and cand.is_file():
                    yield cand

        for name in cls.ENGINE_NAMES + cls.CLI_NAMES + cls.APP_NAMES:
            found = shutil.which(name)
            if found and emit(Path(found)):
                yield Path(found)

        if IS_WIN:
            local = Path(os.environ.get("LOCALAPPDATA", ""))
            pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            bases = [local / "Programs", local, pf, pf86, base]
            folders = ["Mister Download Manager", "misterdownloadmanager", "MrDownloadManager"]
            for base in bases:
                for folder in folders:
                    for name in cls.CLI_NAMES + cls.APP_NAMES:
                        cand = base / folder / name
                        if emit(cand):
                            yield cand
        elif IS_MAC:
            app_roots = [
                Path("/Applications/Mister Download Manager.app/Contents/MacOS"),
                Path("/Applications/MisterDownloadManager.app/Contents/MacOS"),
                Path.home() / "Applications/Mister Download Manager.app/Contents/MacOS",
            ]
            for root in app_roots:
                for name in cls.CLI_NAMES + cls.APP_NAMES:
                    cand = root / name
                    if emit(cand):
                        yield cand
        else:
            for folder in ("/usr/bin", "/usr/local/bin", "/opt/misterdownloadmanager",
                           "/opt/Mister Download Manager", "/snap/bin"):
                for name in cls.CLI_NAMES + cls.APP_NAMES:
                    cand = Path(folder) / name
                    if emit(cand):
                        yield cand
            for glob_dir in (Path.home() / "Applications", Path.home() / ".local/bin"):
                try:
                    for appimage in glob_dir.glob("*[Mm]ister*[Dd]ownload*.AppImage"):
                        if emit(appimage):
                            yield appimage
                except OSError:
                    pass

    @classmethod
    def resolve_tool(cls, path: str | Path) -> Optional[MdmTool]:
        p = Path(path)
        if not p.exists() or not p.is_file():
            return None
        stem = p.stem.lower()
        if re.search(r"(^|[-_. ])cli$", stem) or "engine" in stem:
            return MdmTool(str(p))
        # A GUI executable was chosen: prefer the CLI shipped beside it.
        suffix = ".exe" if IS_WIN else ""
        sibling = p.with_name(f"misterdownloadmanager-cli{suffix}")
        if sibling.exists():
            return MdmTool(str(sibling))
        # Last resort: the app executable understands `--cli <command>`.
        return MdmTool(str(p), ["--cli"])

    @classmethod
    def detect(cls, configured: str = "auto") -> Optional[MdmTool]:
        configured = (configured or "auto").strip()
        if configured and configured.lower() != "auto":
            tool = cls.resolve_tool(configured)
            if tool:
                return tool
        for candidate in cls.candidates():
            tool = cls.resolve_tool(candidate)
            if tool:
                return tool
        return None

    @staticmethod
    def validate(tool: MdmTool) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                tool.build("help"),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=CREATE_NO_WINDOW if IS_WIN else 0,
            )
        except FileNotFoundError:
            return False, f"Not found: {tool.exe}"
        except subprocess.TimeoutExpired:
            return False, "The CLI did not answer within 10 seconds."
        except OSError as exc:
            return False, f"Could not start: {exc}"
        if proc.returncode == 0:
            if "engine" in Path(tool.exe).name.lower():
                return True, "Mister Download Manager video engine is working."
            return True, "Mister Download Manager CLI is working."
        tail = (proc.stdout or "").strip().splitlines()[-3:]
        return False, "The CLI answered with an error.\n" + "\n".join(tail)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class VideoItem:
    key: str
    video_id: str
    title: str
    duration: Optional[int]
    url: str
    thumbnail: str = ""
    uploader: str = ""
    channel: str = ""
    resolution: str = ""
    abr: Optional[float] = None


@dataclass
class DownloadSettings:
    engine: str
    format_key: str
    connections: int
    concurrency: int
    subs: str
    embed_subs: bool
    playlist_dir: Path
    tool: Optional[MdmTool]
    cookies: str = ""


# --------------------------------------------------------------------------- #
# Playlist metadata worker
# --------------------------------------------------------------------------- #

class PlaylistFetcher(QThread):
    loaded = pyqtSignal(list, str)
    failed = pyqtSignal(str)
    warning = pyqtSignal(str)

    def __init__(self, url: str, cookies: str = "", parent=None):
        super().__init__(parent)
        self.url = url
        self.cookies = (cookies or "").strip()
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        # Honoured at the next yt-dlp log line (see _Logger below); yt-dlp logs
        # before each network request, so it takes effect quickly.
        self._cancelled.set()

    def _attempt(self, use_cookies: bool) -> tuple[int, str, str]:
        """Fetch metadata with the yt-dlp API: (returncode, json_text, error_text).

        Uses the library instead of `sys.executable -m yt_dlp`, which does not
        work in a PyInstaller build (sys.executable is the app itself).
        """
        cancelled = self._cancelled
        errors: list[str] = []

        class _Logger:
            def _check(self) -> None:
                if cancelled.is_set():
                    raise DownloadCancelled("cancelled")

            def debug(self, message) -> None:
                self._check()

            def info(self, message) -> None:
                self._check()

            def warning(self, message) -> None:
                self._check()

            def error(self, message) -> None:
                errors.append(str(message))

        opts = {
            "extract_flat": "in_playlist",
            "skip_download": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": 30,
            "logger": _Logger(),
        }
        js_runtime = find_js_runtime()
        if js_runtime:
            opts["js_runtimes"] = {js_runtime: {}}
        if use_cookies and self.cookies:
            parsed = parse_cookies_from_browser(self.cookies)
            if parsed:
                opts["cookiesfrombrowser"] = parsed
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=False)
                if info is None:
                    return 1, "", "yt-dlp returned no data.\n" + "\n".join(errors[-3:])
                return 0, json.dumps(ydl.sanitize_info(info), default=str), ""
        except DownloadCancelled:
            return 1, "", "cancelled"
        except Exception as exc:  # noqa: BLE001 - reported in the UI
            detail = str(exc) or exc.__class__.__name__
            return 1, "", "\n".join([detail, *errors[-3:]])

    def run(self) -> None:
        try:
            rc, stdout, stderr = self._attempt(True)
        except FileNotFoundError:
            self.failed.emit("Python could not start yt-dlp. Install it with: pip install yt-dlp")
            return
        except Exception as exc:  # noqa: BLE001 - surface anything to the UI
            if not self._cancelled.is_set():
                self.failed.emit(f"Could not fetch playlist metadata:\n{exc}")
            return

        if self._cancelled.is_set():
            return
        if rc != 0 and self.cookies and cookie_read_failed(stderr):
            self.warning.emit(
                "Could not read browser cookies (close the browser and retry to use them). "
                "Fetched without cookies."
            )
            try:
                rc, stdout, stderr = self._attempt(False)
            except FileNotFoundError:
                self.failed.emit("Python could not start yt-dlp. Install it with: pip install yt-dlp")
                return
            except Exception as exc:  # noqa: BLE001
                if not self._cancelled.is_set():
                    self.failed.emit(f"Could not fetch playlist metadata:\n{exc}")
                return
            if self._cancelled.is_set():
                return

        if rc != 0:
            lines = [ln for ln in (stderr or "").splitlines() if ln.strip()]
            reason = "\n".join(lines[-3:]) or f"yt-dlp exited with code {rc}."
            self.failed.emit(f"Could not read the video or playlist:\n{reason}")
            return

        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            start = stdout.find("{")
            try:
                data = json.loads(stdout[start:]) if start >= 0 else None
            except json.JSONDecodeError:
                data = None
            if data is None:
                self.failed.emit("yt-dlp did not return usable JSON metadata.")
                return

        entries = data.get("entries") or []
        container_extractor = str(data.get("extractor_key") or data.get("ie_key") or "")
        if not entries and data.get("id"):
            entries = [data]

        items: list[VideoItem] = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict) or not entry:
                continue
            video_id = str(entry.get("id") or index)
            title = str(entry.get("title") or video_id)
            url = self._entry_url(entry, container_extractor)
            if not url:
                continue
            duration = entry.get("duration")
            try:
                duration = int(float(duration)) if duration is not None else None
            except (TypeError, ValueError):
                duration = None
            thumbnail = self._entry_thumbnail(entry, video_id, container_extractor)
            uploader = str(
                entry.get("uploader")
                or entry.get("channel")
                or entry.get("uploader_id")
                or ""
            )
            channel = str(entry.get("channel") or entry.get("uploader") or "")
            resolution = str(entry.get("resolution") or "")
            if not resolution:
                height = entry.get("height")
                try:
                    if height:
                        resolution = f"{int(height)}p"
                except (TypeError, ValueError):
                    resolution = ""
            try:
                abr = float(entry["abr"]) if entry.get("abr") is not None else None
            except (TypeError, ValueError):
                abr = None
            items.append(VideoItem(
                key=f"{video_id}#{index}",
                video_id=video_id,
                title=title,
                duration=duration,
                url=url,
                thumbnail=thumbnail,
                uploader=uploader,
                channel=channel,
                resolution=resolution,
                abr=abr,
            ))

        playlist_title = str(data.get("title") or "Playlist")
        self.loaded.emit(items, playlist_title)

    @staticmethod
    def _entry_url(entry: dict, container_extractor: str) -> str:
        for key in ("webpage_url", "original_url"):
            value = entry.get(key)
            if value and str(value).startswith("http"):
                return str(value)
        value = str(entry.get("url") or "")
        if value.startswith("http"):
            return value
        video_id = entry.get("id")
        ie = str(entry.get("ie_key") or container_extractor or "").lower()
        if video_id and "youtube" in ie:
            return f"https://www.youtube.com/watch?v={video_id}"
        return value

    @staticmethod
    def _entry_thumbnail(entry: dict, video_id: str, container_extractor: str) -> str:
        thumbs = entry.get("thumbnails") or []
        if isinstance(thumbs, list) and thumbs:
            candidate = thumbs[-1]
            if isinstance(candidate, dict) and candidate.get("url"):
                return str(candidate["url"])
        if entry.get("thumbnail"):
            return str(entry["thumbnail"])
        ie = str(entry.get("ie_key") or container_extractor or "").lower()
        if "youtube" in ie and video_id:
            return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"
        return ""


# --------------------------------------------------------------------------- #
# Download tasks (QRunnable + QThreadPool)
# --------------------------------------------------------------------------- #

class TaskSignals(QObject):
    progress = pyqtSignal(str, float, str, str)   # key, percent(-1 unknown), speed, eta
    done = pyqtSignal(str, str)                   # key, path
    error = pyqtSignal(str, str)                  # key, message
    cancelled = pyqtSignal(str)                   # key
    finished = pyqtSignal(str)                    # key (always, last)


class BaseDownloadTask(QRunnable):
    def __init__(self, key: str, item: VideoItem, settings: DownloadSettings,
                 signals: TaskSignals):
        super().__init__()
        self.setAutoDelete(True)
        self.key = key
        self.item = item
        self.settings = settings
        self.signals = signals
        self._cancelled = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._proc_lock = threading.Lock()
        self._done_emitted = False
        self._error_emitted = False
        self._cancelled_emitted = False
        self._event_error = ""

    # -- cancellation -------------------------------------------------------
    def cancel(self) -> None:
        self._cancelled.set()
        with self._proc_lock:
            proc = self._proc
        stop_process_async(proc)

    def _set_proc(self, proc: Optional[subprocess.Popen]) -> None:
        with self._proc_lock:
            self._proc = proc

    # -- terminal emitters (idempotent) ------------------------------------
    def _emit_done(self, path: str) -> None:
        if not self._done_emitted and not self._error_emitted:
            self._done_emitted = True
            self.signals.done.emit(self.key, path or "")

    def _emit_error(self, message: str) -> None:
        if not self._error_emitted and not self._done_emitted:
            self._error_emitted = True
            self.signals.error.emit(self.key, message or "Unknown error")

    def _emit_cancelled(self) -> None:
        if not self._cancelled_emitted and not self._done_emitted and not self._error_emitted:
            self._cancelled_emitted = True
            self.signals.cancelled.emit(self.key)

    # -- MDM JSON event stream ---------------------------------------------
    def _handle_event(self, evt: dict) -> None:
        event = str(evt.get("event") or "").lower()
        if event == "progress":
            downloaded = evt.get("downloaded") or 0
            size = evt.get("size")
            speed = evt.get("speed") or 0
            try:
                percent = (float(downloaded) / float(size) * 100.0) if size else -1.0
            except (TypeError, ValueError, ZeroDivisionError):
                percent = -1.0
            eta = ""
            try:
                if size and speed:
                    eta = format_eta((float(size) - float(downloaded)) / float(speed))
            except (TypeError, ValueError, ZeroDivisionError):
                eta = ""
            self.signals.progress.emit(self.key, max(-1.0, min(100.0, percent)),
                                       format_speed(speed), eta)
        elif event == "done":
            self._emit_done(str(evt.get("path") or ""))
        elif event == "paused":
            self._emit_cancelled()
        elif evt.get("error"):
            self._event_error = str(evt.get("error"))
            self._emit_error(self._event_error)

    def _run_json_process(self, cmd: list[str]) -> bool:
        try:
            proc = popen_process(cmd)
        except FileNotFoundError:
            self._emit_error(f"MDM executable not found:\n{cmd[0]}")
            return False
        except OSError as exc:
            self._emit_error(f"Could not start Mister Download Manager:\n{exc}")
            return False

        self._set_proc(proc)
        if self._cancelled.is_set():
            # cancel() ran before the process was registered, so nothing else
            # would ever stop it.
            stop_process_async(proc)
        tail: list[str] = []
        rc = -1
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("{"):
                    try:
                        self._handle_event(json.loads(line))
                    except json.JSONDecodeError:
                        tail.append(line)
                else:
                    tail.append(line)
                    if len(tail) > 12:
                        tail.pop(0)
            rc = proc.wait()
        finally:
            self._set_proc(None)

        if self._cancelled.is_set():
            self._emit_cancelled()
            return False
        if self._error_emitted:
            return False
        if rc != 0 or not self._done_emitted:
            if not self._done_emitted:
                message = self._event_error
                if not message:
                    message = "\n".join(tail[-4:]) or f"MDM exited with code {rc} without reporting a file."
                self._emit_error(message)
            return False
        return True

    # -- QRunnable entry point ---------------------------------------------
    def run(self) -> None:
        try:
            self._execute()
        except Exception as exc:  # noqa: BLE001 - never let a worker kill the pool
            if self._cancelled.is_set():
                self._emit_cancelled()
            else:
                self._emit_error(str(exc) or exc.__class__.__name__)
        finally:
            self.signals.finished.emit(self.key)

    def _execute(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class MdmVideoGetTask(BaseDownloadTask):
    """MDM resolves + downloads the media with N connections and merges A/V."""

    def _execute(self) -> None:
        if self._cancelled.is_set():
            self._emit_cancelled()
            return
        tool = self.settings.tool
        if tool is None:
            self._emit_error("Mister Download Manager was not found.")
            return
        selector = VIDEO_GET_FORMATS.get(self.settings.format_key, VIDEO_GET_FORMATS["best"])
        self.settings.playlist_dir.mkdir(parents=True, exist_ok=True)
        cmd = tool.build(
            "--json", "video-get", self.item.url,
            "-f", selector,
            "-o", str(self.settings.playlist_dir),
            "-c", str(self.settings.connections),
        )
        if self.settings.subs:
            cmd += ["--subs", self.settings.subs]
            if self.settings.embed_subs:
                cmd += ["--embed-subs"]
        self._run_json_process(cmd)


class MdmDirectTask(BaseDownloadTask):
    """yt-dlp resolves a single-file media URL; MDM downloads it segmented."""

    def _execute(self) -> None:
        if self._cancelled.is_set():
            self._emit_cancelled()
            return
        tool = self.settings.tool
        if tool is None:
            self._emit_error("Mister Download Manager was not found.")
            return

        selector = DIRECT_FORMATS.get(self.settings.format_key, DIRECT_FORMATS["best"])
        if self.settings.format_key in AUDIO_CONVERSION_KEYS:
            raise RuntimeError(
                "Direct mode cannot convert audio to MP3, Opus or FLAC.\n"
                "Choose Audio only (Original), or use the video-get engine."
            )
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "format": selector,
            "socket_timeout": 30,
            "noprogress": True,
        }
        cookies = parse_cookies_from_browser(self.settings.cookies)
        if cookies:
            opts["cookiesfrombrowser"] = cookies
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                info = ydl.extract_info(self.item.url, download=False)
            except DownloadError as exc:
                if "format is not available" in str(exc).lower():
                    raise RuntimeError(
                        "Direct mode needs one ready-made file, but this video only "
                        "offers separate video and audio streams.\n"
                        "Use the video-get engine for it."
                    ) from exc
                raise
        if info.get("entries"):
            info = next((e for e in info["entries"] if e), None)
            if info is None:
                raise RuntimeError("The video has no downloadable formats.")
        if info.get("requested_formats"):
            raise RuntimeError(
                "Direct mode only supports single-file formats.\n"
                "Pick a lower preset or use the default video-get engine."
            )
        protocol = str(info.get("protocol") or "")
        if protocol.startswith("m3u8"):
            raise RuntimeError(
                "Direct mode cannot download HLS playlists.\n"
                "Use the default video-get engine for this video."
            )
        media_url = info.get("url")
        if not media_url:
            raise RuntimeError("No direct media URL was found for this format.")
        if self._cancelled.is_set():
            self._emit_cancelled()
            return

        title = str(info.get("title") or self.item.title)
        video_id = str(info.get("id") or self.item.video_id)
        ext = str(info.get("ext") or "mp4")
        target = reserve_unique_path(self.settings.playlist_dir / f"{sanitize_name(title)} [{video_id}].{ext}")
        self.settings.playlist_dir.mkdir(parents=True, exist_ok=True)

        cmd = tool.build(
            "--json", "get", str(media_url),
            "-o", str(target),
            "-c", str(self.settings.connections),
        )
        headers = info.get("http_headers") or {}
        # Cookie/Authorization are deliberately NOT forwarded: command-line
        # arguments are readable by other local processes. googlevideo URLs
        # are signed, so normal downloads do not need them.
        for header in ("User-Agent", "Referer", "Origin", "Accept", "Accept-Language"):
            value = headers.get(header)
            if value:
                cmd += ["-H", f"{header}: {value}"]

        if self._cancelled.is_set():
            self._emit_cancelled()
            return
        self._run_json_process(cmd)


class NativeYtDlpTask(BaseDownloadTask):
    """Fallback: yt-dlp's own downloader with per-row progress."""

    class _Logger:
        def __init__(self) -> None:
            self.errors: list[str] = []

        def debug(self, message) -> None:
            pass

        def info(self, message) -> None:
            pass

        def warning(self, message) -> None:
            pass

        def error(self, message) -> None:
            self.errors.append(str(message))

    def _execute(self) -> None:
        if self._cancelled.is_set():
            self._emit_cancelled()
            return

        ffmpeg_dir = find_ffmpeg()
        has_ffmpeg = ffmpeg_dir is not None
        js_runtime = find_js_runtime()
        selector = NATIVE_FORMATS.get(self.settings.format_key, NATIVE_FORMATS["best"])
        if self.settings.format_key in VIDEO_FORMAT_KEYS and not has_ffmpeg:
            selector = "b[ext=mp4]/b"  # no ffmpeg -> avoid merge-only selectors
        if self.settings.format_key in AUDIO_CONVERSION_KEYS and not has_ffmpeg:
            self._emit_error(
                "ffmpeg is required to convert audio to MP3, Opus or FLAC.\n"
                "Install it with:  winget install Gyan.FFmpeg\n"
                "Or choose Audio only (Original)."
            )
            return

        self.settings.playlist_dir.mkdir(parents=True, exist_ok=True)
        outtmpl = str(self.settings.playlist_dir / "%(title)s [%(id)s].%(ext)s")
        self._last_filename = ""
        self._pp_path = ""

        logger = self._Logger()
        opts = {
            "format": selector,
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "windowsfilenames": True,
            "socket_timeout": 30,
            "progress_hooks": [self._progress_hook],
            "postprocessor_hooks": [self._postprocessor_hook],
            "logger": logger,
        }
        if ffmpeg_dir:
            opts["ffmpeg_location"] = ffmpeg_dir
        if js_runtime:
            opts["js_runtimes"] = {js_runtime: {}}
        if has_ffmpeg:
            if self.settings.format_key == "audio":
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }]
            elif self.settings.format_key == "audio_opus":
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "opus",
                }]
            elif self.settings.format_key == "audio_flac":
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "flac",
                }]
        cookies = parse_cookies_from_browser(self.settings.cookies)
        if cookies:
            opts["cookiesfrombrowser"] = cookies

        retcode = 0
        failure = ""
        cookie_note = ""
        attempts = 2 if cookies else 1
        for attempt in range(attempts):
            self._last_filename = ""
            self._pp_path = ""
            logger.errors.clear()
            failure = ""
            retcode = 0
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    retcode = ydl.download([self.item.url])
            except DownloadCancelled:
                self._emit_cancelled()
                return
            except Exception as exc:  # noqa: BLE001 - surface yt-dlp failures in the row
                failure = str(exc) or exc.__class__.__name__

            if self._cancelled.is_set():
                self._emit_cancelled()
                return
            if not retcode and not failure:
                break
            problem = "\n".join([failure, *logger.errors])
            if attempt == 0 and cookies and cookie_read_failed(problem):
                cookie_note = (
                    "Browser cookies could not be read (the browser locks its cookie "
                    "database); retried without cookies."
                )
                opts.pop("cookiesfrombrowser", None)
                continue
            break

        if retcode or failure:
            detail = (failure or "\n".join(logger.errors[-3:])
                      or f"yt-dlp failed with code {retcode}.")
            if cookie_note:
                detail = f"{cookie_note}\n\n{detail}"
            if (not has_ffmpeg and self.settings.format_key in VIDEO_FORMAT_KEYS
                    and "format is not available" in detail.lower()):
                detail = (
                    "ffmpeg is required to merge YouTube's separate video and audio streams.\n"
                    "Install it with:  winget install Gyan.FFmpeg\n"
                    "(or use the MDM video-get engine, which brings its own helpers)\n\n"
                    + detail
                )
            if "format is not available" in detail.lower() and not js_runtime:
                detail += (
                    "\nTip: installing Node.js or Deno lets yt-dlp expose more YouTube formats."
                )
            self._emit_error(detail)
            return

        path = self._pp_path or self._last_filename
        if path and Path(path).exists():
            self._emit_done(path)
            return
        found = self._find_output()
        self._emit_done(str(found) if found else "")

    def _progress_hook(self, data: dict) -> None:
        if self._cancelled.is_set():
            raise DownloadCancelled("cancelled")
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            try:
                percent = float(downloaded) / float(total) * 100.0 if total else -1.0
            except (TypeError, ValueError, ZeroDivisionError):
                percent = -1.0
            self.signals.progress.emit(
                self.key,
                max(-1.0, min(100.0, percent)),
                format_speed(data.get("speed")),
                format_eta(data.get("eta")),
            )
        elif status == "finished":
            self._last_filename = str(data.get("filename") or "")

    def _postprocessor_hook(self, data: dict) -> None:
        if self._cancelled.is_set():
            raise DownloadCancelled("cancelled")
        if data.get("status") == "finished":
            info = data.get("info_dict") or {}
            filepath = info.get("filepath") or info.get("_filename")
            if filepath:
                self._pp_path = str(filepath)

    def _find_output(self) -> Optional[Path]:
        if self._last_filename and Path(self._last_filename).exists():
            return Path(self._last_filename)
        try:
            matches = [
                p for p in self.settings.playlist_dir.iterdir()
                if p.is_file() and f"[{self.item.video_id}]" in p.name
            ]
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            matches = []
        return matches[0] if matches else None


def make_task(settings: DownloadSettings, key: str, item: VideoItem,
              signals: TaskSignals) -> BaseDownloadTask:
    if settings.tool is not None:
        if settings.engine == "video-get":
            return MdmVideoGetTask(key, item, settings, signals)
        if settings.engine == "direct":
            return MdmDirectTask(key, item, settings, signals)
    return NativeYtDlpTask(key, item, settings, signals)


class DownloadManager(QObject):
    """Owns a QThreadPool and fans task signals out to the UI."""

    progress = pyqtSignal(str, float, str, str)
    done = pyqtSignal(str, str)
    error = pyqtSignal(str, str)
    cancelled = pyqtSignal(str)
    all_finished = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self._tasks: dict[str, BaseDownloadTask] = {}
        self._remaining = 0
        self._lock = threading.Lock()

    def busy(self) -> bool:
        with self._lock:
            return self._remaining > 0

    def start(self, jobs: list[tuple[str, VideoItem]], settings: DownloadSettings) -> None:
        with self._lock:
            self._remaining = len(jobs)
        if not jobs:
            QTimer.singleShot(0, self.all_finished.emit)
            return
        self.pool.setMaxThreadCount(max(1, settings.concurrency))
        for key, item in jobs:
            signals = TaskSignals()
            signals.progress.connect(self.progress)
            signals.done.connect(self._on_done)
            signals.error.connect(self._on_error)
            signals.cancelled.connect(self._on_cancelled)
            signals.finished.connect(self._finish)
            task = make_task(settings, key, item, signals)
            self._tasks[key] = task
            self.pool.start(task)

    def cancel(self, key: str) -> None:
        task = self._tasks.get(key)
        if task:
            task.cancel()

    def cancel_all(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()

    def _on_done(self, key: str, path: str) -> None:
        self.done.emit(key, path)

    def _on_error(self, key: str, message: str) -> None:
        LOG.warning("Download failed [%s]: %s", key, (message or "").replace("\n", " | "))
        self.error.emit(key, message)

    def _on_cancelled(self, key: str) -> None:
        self.cancelled.emit(key)

    def _finish(self, key: str) -> None:
        with self._lock:
            if key not in self._tasks:
                return
            self._tasks.pop(key, None)
            self._remaining = max(0, self._remaining - 1)
            left = self._remaining
        if left == 0:
            self.all_finished.emit()


# --------------------------------------------------------------------------- #
# Reusable UI components
# --------------------------------------------------------------------------- #

def wrap_cell(widget: QWidget, align=Qt.AlignmentFlag.AlignCenter,
              margins=(6, 2, 6, 2)) -> QWidget:
    wrapper = QWidget()
    wrapper.setObjectName("cellWrap")
    wrapper.setStyleSheet("background: transparent;")
    layout = QHBoxLayout(wrapper)
    layout.setContentsMargins(*margins)
    layout.setSpacing(0)
    layout.addWidget(widget, 0, align)
    return wrapper


class PlaylistTable(RecordTable):
    hover_left = pyqtSignal()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self.hover_left.emit()
        super().leaveEvent(event)


class StatusPill(QLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

    def set_status(self, status: str, tokens: dict, tooltip: str = "") -> None:
        foreground, background = status_palette(status, tokens)
        self.setText(status_label(status))
        self.setStyleSheet(
            "QLabel {"
            f" background-color: {background}; color: {foreground};"
            " border-radius: 9px; padding: 3px 10px;"
            " font-size: 11px; font-weight: 700;"
            "}"
        )
        self.setToolTip(tooltip or status_label(status))


class ProgressCell(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("cellWrap")
        self.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(2)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        self.percent = QLabel("—")
        self.detail = QLabel("")
        self.detail.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.detail.setMaximumWidth(170)
        self.detail.setMinimumWidth(0)
        self.detail.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        top.addWidget(self.percent, 0)
        top.addStretch(1)
        top.addWidget(self.detail, 0)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(5)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        layout.addLayout(top)
        layout.addWidget(self.bar)
        self._style_state: Optional[str] = None

    def set_state(self, status: str, percent: float, speed: str, eta: str,
                  tokens: dict, detail_override: str = "") -> None:
        status = status or "Pending"
        percent = float(percent) if percent is not None else -1.0
        color = tokens["muted"]
        percent_text = "—"
        detail_text = ""
        indeterminate = False

        if status == "Complete":
            color = tokens["emerald"]
            percent_text = "100%"
            detail_text = detail_override or "Done"
            self.bar.setRange(0, 100)
            self.bar.setValue(100)
        elif status == "Downloading":
            color = tokens["blue"]
            if percent >= 0:
                percent_text = f"{percent:.0f}%"
                self.bar.setRange(0, 100)
                self.bar.setValue(max(0, min(100, int(percent))))
            else:
                percent_text = "…"
                indeterminate = True
            parts = [speed] if speed else []
            if eta:
                parts.append(f"ETA {eta}")
            detail_text = " · ".join(parts)
        elif status == "Error":
            color = tokens["red"]
            percent_text = "Failed"
            detail_text = detail_override or ""
            self.bar.setRange(0, 100)
            if percent >= 0:
                self.bar.setValue(max(0, min(100, int(percent))))
            else:
                self.bar.setValue(0)
        elif status in ("Paused", "Cancelled"):
            color = tokens["amber"] if status == "Paused" else tokens["muted"]
            percent_text = status_label(status)
            self.bar.setRange(0, 100)
            if percent >= 0:
                self.bar.setValue(max(0, min(100, int(percent))))
            else:
                self.bar.setValue(0)
        elif status == "Queued":
            color = tokens["blue"]
            percent_text = "Queued"
            detail_text = detail_override or "Waiting"
            self.bar.setRange(0, 100)
            self.bar.setValue(0)
        else:
            percent_text = "—"
            detail_text = detail_override
            self.bar.setRange(0, 100)
            self.bar.setValue(0)

        if indeterminate:
            self.bar.setRange(0, 0)
        self.percent.setText(percent_text)
        metrics = self.detail.fontMetrics()
        elided = metrics.elidedText(detail_text, Qt.TextElideMode.ElideRight, 164)
        self.detail.setText(elided)
        self.detail.setToolTip(detail_text if detail_text != elided else "")

        if self._style_state != status:
            self._style_state = status
            self.percent.setStyleSheet(
                f"color: {color}; font-weight: 700; font-size: 11px;"
                " background: transparent;"
            )
            self.detail.setStyleSheet(
                f"color: {tokens['muted']}; font-size: 10px; background: transparent;"
            )
            self.bar.setStyleSheet(
                f"QProgressBar {{ background-color: {tokens['surface_alt']};"
                " border: none; border-radius: 3px; }"
                f" QProgressBar::chunk {{ background-color: {color};"
                " border-radius: 3px; }"
            )


class TrackPreview(QFrame):
    THUMB_W = 176
    THUMB_H = 99

    def __init__(self, parent=None):
        super().__init__(
            parent,
            Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint,
        )
        self.setObjectName("trackPreview")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 10, 12, 10)
        self._layout.setSpacing(12)

        self.thumb = QLabel("No preview")
        self.thumb.setObjectName("previewThumb")
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setFixedSize(self.THUMB_W, self.THUMB_H)
        self._layout.addWidget(self.thumb, 0, Qt.AlignmentFlag.AlignTop)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(4)
        self.title_label = QLabel("")
        self.title_label.setObjectName("previewTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setMaximumWidth(230)
        self.uploader_label = QLabel("")
        self.uploader_label.setObjectName("previewMeta")
        self.uploader_label.setMaximumWidth(230)
        self.spec_label = QLabel("")
        self.spec_label.setObjectName("previewMeta")
        self.spec_label.setMaximumWidth(230)
        info.addWidget(self.title_label)
        info.addWidget(self.uploader_label)
        info.addStretch(1)
        info.addWidget(self.spec_label)
        self._layout.addLayout(info, 1)
        self.hide()

    def apply_theme(self, tokens: dict) -> None:
        self.setStyleSheet(
            "QFrame#trackPreview {"
            f" background-color: {tokens['surface']};"
            f" border: 1px solid {tokens['border_strong']};"
            " border-radius: 10px;"
            "}"
            "QLabel { background: transparent; }"
            f"QLabel#previewTitle {{ color: {tokens['text']};"
            " font-size: 13px; font-weight: 700; }"
            f"QLabel#previewMeta {{ color: {tokens['muted']}; font-size: 11px; }}"
            f"QLabel#previewThumb {{ background-color: {tokens['surface_alt']};"
            f" color: {tokens['faint']}; border-radius: 6px; font-size: 11px; }}"
        )

    def set_item(self, item: VideoItem) -> None:
        self.title_label.setText(item.title)
        self.uploader_label.setText(
            item.uploader or item.channel or "Unknown channel"
        )
        specs = [format_duration(item.duration)]
        if item.resolution:
            specs.append(item.resolution)
        if item.abr:
            specs.append(f"{item.abr:.0f} kbps")
        specs.append(item.video_id)
        self.spec_label.setText(" · ".join(part for part in specs if part))
        self.set_thumbnail(None)

    def set_thumbnail(self, pixmap: Optional[QPixmap]) -> None:
        if pixmap is None or pixmap.isNull():
            self.thumb.setPixmap(QPixmap())
            self.thumb.setText("No preview")
            return
        self.thumb.setText("")
        self.thumb.setPixmap(pixmap.scaled(
            self.THUMB_W,
            self.THUMB_H,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ))

    def show_at(self, global_pos: QPoint) -> None:
        self.adjustSize()
        screen = QGuiApplication.screenAt(global_pos) or QGuiApplication.primaryScreen()
        geometry = screen.availableGeometry() if screen else None
        x = global_pos.x() + 18
        y = global_pos.y() + 18
        if geometry is not None:
            if x + self.width() > geometry.right() - 8:
                x = global_pos.x() - self.width() - 18
            if y + self.height() > geometry.bottom() - 8:
                y = geometry.bottom() - self.height() - 8
            x = max(geometry.left() + 8, x)
            y = max(geometry.top() + 8, y)
        self.move(x, y)
        self.show()
        self.raise_()


class Toast(QFrame):
    def __init__(self, parent: QWidget, tokens: dict):
        super().__init__(parent)
        self.setObjectName("toast")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._tokens = tokens
        self._kind = "success"
        self._bottom_offset = 18
        self.setMaximumWidth(480)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(0)
        self.label = QLabel("")
        self.label.setObjectName("toastText")
        self.label.setWordWrap(True)
        self.label.setMaximumWidth(430)
        layout.addWidget(self.label)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def set_theme(self, tokens: dict) -> None:
        self._tokens = tokens
        if self.isVisible():
            self._apply_style()

    def _accent(self) -> str:
        return {
            "success": self._tokens["emerald"],
            "info": self._tokens["blue"],
            "warning": self._tokens["amber"],
            "error": self._tokens["red"],
        }.get(self._kind, self._tokens["emerald"])

    def _apply_style(self) -> None:
        accent = self._accent()
        self.setStyleSheet(
            "QFrame#toast {"
            f" background-color: {self._tokens['surface_raised']};"
            f" border: 1px solid {self._tokens['border_strong']};"
            f" border-left: 4px solid {accent};"
            " border-radius: 9px;"
            "}"
            "QLabel#toastText {"
            f" color: {self._tokens['text']}; background: transparent;"
            " font-size: 12px; font-weight: 600;"
            "}"
        )

    def show_message(self, text: str, kind: str = "success") -> None:
        self._kind = kind
        self.label.setText(text)
        self._apply_style()
        self.label.setMinimumWidth(0)
        text_width = self.label.fontMetrics().horizontalAdvance(text) + 4
        self.label.setMinimumWidth(min(430, max(160, text_width)))
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        self._timer.start(3000)

    def set_bottom_offset(self, offset: int) -> None:
        self._bottom_offset = max(12, offset)
        if self.isVisible():
            self.reposition()

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        x = max(12, parent.width() - self.width() - 18)
        y = max(12, parent.height() - self.height() - self._bottom_offset)
        self.move(x, y)


# --------------------------------------------------------------------------- #
# Settings dialog
# --------------------------------------------------------------------------- #

def ytdlp_version() -> str:
    """Version of the yt-dlp this process is running."""
    try:
        from yt_dlp.version import __version__
        return str(__version__)
    except Exception:  # noqa: BLE001
        return "not installed"


class YtDlpUpdater(QThread):
    """`pip install --upgrade yt-dlp` off the GUI thread (source installs only)."""

    succeeded = pyqtSignal(str)
    failed = pyqtSignal(str)

    def run(self) -> None:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade",
               "--disable-pip-version-check", "yt-dlp"]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env=child_env(),
                creationflags=CREATE_NO_WINDOW if IS_WIN else 0,
            )
        except subprocess.TimeoutExpired:
            self.failed.emit("pip did not finish within 5 minutes.")
            return
        except OSError as exc:
            self.failed.emit(f"Could not run pip: {exc}")
            return
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout or "").strip().splitlines()[-4:])
            self.failed.emit(tail or f"pip exited with code {proc.returncode}.")
            return
        try:
            version = importlib.metadata.version("yt-dlp")
        except Exception:  # noqa: BLE001
            version = "(latest)"
        LOG.info("yt-dlp updated to %s", version)
        self.succeeded.emit(version)


class SettingsDialog(QDialog):
    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(520)
        screen = self.screen().availableGeometry()
        self.resize(min(720, screen.width()-40), min(600, screen.height()-60))
        self._config = dict(config)
        self._tokens = theme_tokens(str(self._config.get("theme", "dark")))

        self.sections = QTabWidget()
        forms = {}
        for name in ("Downloads", "Music", "Browser", "Appearance", "Advanced"):
            page = QWidget()
            section_form = QFormLayout(page)
            section_form.setContentsMargins(16, 16, 16, 16)
            section_form.setVerticalSpacing(16)
            section_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            section_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidget(page)
            self.sections.addTab(scroll, name)
            forms[name] = section_form
        form = forms["Advanced"]

        # --- MDM CLI --- #
        self.mdm_edit = QLineEdit(self._config.get("mdm_cli", "auto"))
        self.mdm_edit.setPlaceholderText("auto")
        browse_mdm = QPushButton("Browse…")
        browse_mdm.clicked.connect(self._browse_mdm)
        validate_btn = QPushButton("Validate")
        validate_btn.clicked.connect(self._validate_mdm)
        mdm_row = QHBoxLayout()
        mdm_row.addWidget(self.mdm_edit, 1)
        mdm_row.addWidget(browse_mdm)
        mdm_row.addWidget(validate_btn)
        form.addRow("Engine executable:", mdm_row)

        self.mdm_status = QLabel("")
        self.mdm_status.setObjectName("status")
        self.mdm_status.setWordWrap(True)
        form.addRow("", self.mdm_status)

        form = forms["Downloads"]
        # --- Output folder --- #
        self.output_edit = QLineEdit(self._config.get("output_dir", ""))
        browse_out = QPushButton("Browse…")
        browse_out.clicked.connect(self._browse_output)
        out_row = QHBoxLayout()
        out_row.addWidget(self.output_edit, 1)
        out_row.addWidget(browse_out)
        form.addRow("Save downloads to:", out_row)

        form = forms["Advanced"]
        # --- Engine --- #
        self.engine_combo = QComboBox()
        self.engine_combo.addItem("MDM video-get (recommended)", "video-get")
        self.engine_combo.addItem("MDM direct URL (experimental)", "direct")
        self.engine_combo.addItem("yt-dlp built-in (slower, single connection)", "native")
        engine_index = self.engine_combo.findData(self._config.get("engine", "video-get"))
        self.engine_combo.setCurrentIndex(max(0, engine_index))
        self.engine_combo.setToolTip(
            "video-get: MDM resolves, segments and merges audio/video.\n"
            "direct: yt-dlp resolves one URL, MDM segments that file only.\n"
            "native: yt-dlp downloads (use for private videos with cookies)."
        )
        form.addRow("Download engine:", self.engine_combo)

        form = forms["Downloads"]
        # --- Format --- #
        self.format_combo = QComboBox()
        for key, label in FORMAT_LABELS.items():
            self.format_combo.addItem(label, key)
        fmt_index = self.format_combo.findData(self._config.get("format", "best"))
        self.format_combo.setCurrentIndex(max(0, fmt_index))
        self.format_combo.setToolTip(
            "MP3, Opus and FLAC conversion is done by MDM video-get or by yt-dlp + ffmpeg.\n"
            "The direct engine only supports Audio only (Original)."
        )
        form.addRow("Default quality:", self.format_combo)

        form = forms["Advanced"]
        # --- Connections / concurrency --- #
        self.connections_spin = ThemedSpinBox()
        self.connections_spin.setRange(1, 128)
        self.connections_spin.setValue(safe_int(self._config.get("connections"), 8, 1, 128))
        form.addRow("Connections per download:", self.connections_spin)

        form = forms["Downloads"]
        self.concurrency_spin = ThemedSpinBox()
        self.concurrency_spin.setRange(1, 4)
        self.concurrency_spin.setValue(safe_int(self._config.get("concurrency"), 2, 1, 4))
        form.addRow("Simultaneous downloads:", self.concurrency_spin)

        self.skip_check = QCheckBox(
            "Skip videos already downloaded in any playlist folder"
        )
        self.skip_check.setChecked(bool(self._config.get("skip_downloaded", True)))
        self.skip_check.setToolTip(
            "When a playlist loads, songs already saved in this playlist folder\n"
            "or in another playlist folder under the download folder are shown\n"
            "as completed and unticked, and Download Selected skips them."
        )
        form.addRow("", self.skip_check)

        form = forms["Music"]
        # --- Music player --- #
        music_heading = QLabel("Music player")
        music_heading.setStyleSheet("font-weight: 700; margin-top: 8px;")
        form.addRow(music_heading)

        self.crossfade_spin = QDoubleSpinBox()
        self.crossfade_spin.setDecimals(1)
        self.crossfade_spin.setRange(0.0, MAX_CROSSFADE)
        self.crossfade_spin.setSingleStep(0.5)
        self.crossfade_spin.setSuffix(" s")
        self.crossfade_spin.setSpecialValueText("Off (gapless)")
        self.crossfade_spin.setValue(
            safe_float(self._config.get("music_crossfade"), 0.0, 0.0, MAX_CROSSFADE)
        )
        self.crossfade_spin.setToolTip(
            "Fade the end of one track into the next.\n"
            "At Off, playback is gapless when the tracks allow it."
        )
        self.gapless_check = QCheckBox("Gapless playback")
        self.gapless_check.setChecked(
            bool(self._config.get("music_gapless", True))
        )
        self.gapless_check.setToolTip(
            "Decode the next track in advance so albums play without a gap."
        )
        crossfade_row = QHBoxLayout()
        crossfade_row.addWidget(self.crossfade_spin)
        crossfade_row.addWidget(self.gapless_check)
        crossfade_row.addStretch(1)
        form.addRow("Crossfade:", crossfade_row)

        self.replaygain_check = QCheckBox("ReplayGain")
        self.replaygain_check.setChecked(
            bool(self._config.get("music_replaygain", True))
        )
        self.replaygain_check.setToolTip(
            "Even out loudness using ReplayGain tags when present."
        )
        self.artwork_check = QCheckBox("Fetch missing artwork")
        self.artwork_check.setChecked(
            bool(self._config.get("music_fetch_artwork", True))
        )
        self.artwork_check.setToolTip(
            "Look up missing cover art online and cache it locally."
        )
        self.music_videos_check = QCheckBox("Include videos")
        self.music_videos_check.setChecked(
            bool(self._config.get("music_include_videos", False))
        )
        self.music_videos_check.setToolTip(
            "Show downloaded video files in the music library as well."
        )
        music_options = QHBoxLayout()
        music_options.addWidget(self.replaygain_check)
        music_options.addWidget(self.artwork_check)
        music_options.addWidget(self.music_videos_check)
        music_options.addStretch(1)
        form.addRow("", music_options)

        form = forms["Downloads"]
        # --- Subtitles --- #
        self.subs_edit = QLineEdit(self._config.get("subs", ""))
        self.subs_edit.setPlaceholderText("e.g. en,fr (blank = no subtitles)")
        form.addRow("Subtitles (video-get engine):", self.subs_edit)

        self.embed_subs = QCheckBox("Embed subtitles into the video (needs ffmpeg)")
        self.embed_subs.setChecked(bool(self._config.get("embed_subs", False)))
        form.addRow("", self.embed_subs)

        form = forms["Browser"]
        # --- Cookies --- #
        self.cookies_edit = QLineEdit(self._config.get("cookies_from_browser", ""))
        self.cookies_edit.setPlaceholderText("chrome / firefox / edge … (blank = none)")
        form.addRow("Cookies from browser:", self.cookies_edit)

        form = forms["Browser"]
        # --- Browser extension --- #
        browser_heading = QLabel("Browser extension")
        browser_heading.setStyleSheet("font-weight: 700; margin-top: 8px;")
        form.addRow(browser_heading)

        self.browser_ask_check = QCheckBox(
            "Ask before downloading a playlist sent from the browser"
        )
        self.browser_ask_check.setChecked(
            bool(self._config.get("browser_ask_before_download", False))
        )
        self.browser_ask_check.setToolTip(
            "Off: a playlist sent from Brave starts downloading immediately.\n"
            "On: the app shows a confirmation with the track count first."
        )
        form.addRow("", self.browser_ask_check)

        form = forms["Appearance"]
        self.close_to_tray_check = QCheckBox(
            "Keep running in the notification area when the window is closed"
        )
        self.close_to_tray_check.setChecked(
            bool(self._config.get("close_to_tray", True))
        )
        form.addRow("", self.close_to_tray_check)

        self.startup_check = QCheckBox("Start YT Playlist MDM when Windows starts")
        self.startup_check.setChecked(is_start_with_windows())
        self.startup_check.setEnabled(IS_WIN)
        form.addRow("", self.startup_check)

        form = forms["Browser"]
        ext_row = QHBoxLayout()
        open_ext = QPushButton("Open extension folder")
        open_ext.clicked.connect(self._open_extension_folder)
        how_btn = QPushButton("How to install…")
        how_btn.clicked.connect(self._show_extension_help)
        ext_row.addWidget(open_ext)
        ext_row.addWidget(how_btn)
        ext_row.addStretch(1)
        form.addRow("Brave extension:", ext_row)

        form = forms["Advanced"]
        # --- yt-dlp --- #
        self._updater: Optional[YtDlpUpdater] = None
        self.ytdlp_status = QLabel(f"yt-dlp {ytdlp_version()}")
        self.ytdlp_status.setObjectName("status")
        self.ytdlp_status.setWordWrap(True)
        self.ytdlp_btn = QPushButton("Update yt-dlp")
        self.ytdlp_btn.clicked.connect(self._update_ytdlp)
        if getattr(sys, "frozen", False):
            self.ytdlp_btn.setEnabled(False)
            self.ytdlp_btn.setToolTip(
                "Packaged builds bundle yt-dlp; install a newer release of the app."
            )
        ytdlp_row = QHBoxLayout()
        ytdlp_row.addWidget(self.ytdlp_status, 1)
        ytdlp_row.addWidget(self.ytdlp_btn)
        form.addRow("yt-dlp:", ytdlp_row)

        form = forms["Appearance"]
        # --- Theme --- #
        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Dark", "dark")
        self.theme_combo.addItem("Light", "light")
        theme_index = self.theme_combo.findData(self._config.get("theme", "dark"))
        self.theme_combo.setCurrentIndex(max(0, theme_index))
        form.addRow("Theme:", self.theme_combo)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.sections, 1)
        layout.addWidget(buttons)
        self.buttons = buttons
        self.output_edit.setAccessibleName("Download folder")
        self.mdm_edit.setAccessibleName("Download engine executable")
        self.crossfade_spin.setAccessibleName("Crossfade duration")

        tool = MdmLocator.detect(self._config.get("mdm_cli", "auto"))
        self._show_detected(tool)

    def _update_ytdlp(self) -> None:
        if self._updater is not None and self._updater.isRunning():
            return
        self.ytdlp_btn.setEnabled(False)
        self.ytdlp_status.setText("Updating yt-dlp…")
        self.ytdlp_status.setStyleSheet(f"color: {self._tokens['warning_text']};")
        self._updater = YtDlpUpdater(self)
        self._updater.succeeded.connect(self._on_update_ok)
        self._updater.failed.connect(self._on_update_failed)
        self._updater.start()

    def _on_update_ok(self, version: str) -> None:
        self.ytdlp_btn.setEnabled(True)
        self.ytdlp_status.setText(f"Installed yt-dlp {version}. Restart the app to use it.")
        self.ytdlp_status.setStyleSheet(f"color: {self._tokens['success_text']};")

    def _on_update_failed(self, message: str) -> None:
        self.ytdlp_btn.setEnabled(True)
        self.ytdlp_status.setText(f"Update failed:\n{message}")
        self.ytdlp_status.setStyleSheet(f"color: {self._tokens['danger_text']};")

    def done(self, result: int) -> None:  # noqa: N802 - Qt naming
        # Never close while pip is running: the QThread would be destroyed live.
        if self._updater is not None and self._updater.isRunning():
            self.ytdlp_status.setText("Please wait for the yt-dlp update to finish…")
            return
        super().done(result)

    def _show_detected(self, tool: Optional[MdmTool]) -> None:
        if tool:
            self.mdm_status.setText(f"Detected: {tool.exe}")
            self.mdm_status.setStyleSheet(f"color: {self._tokens['success_text']};")
        else:
            self.mdm_status.setText(
                "Mister Download Manager CLI or the bundled video engine was not found. "
                "Downloads will use the slower yt-dlp fallback until a valid path is set."
            )
            self.mdm_status.setStyleSheet(f"color: {self._tokens['warning_text']};")

    def _browse_mdm(self) -> None:
        pattern = "Executable (*.exe);;All files (*)" if IS_WIN else "All files (*)"
        path, _ = QFileDialog.getOpenFileName(self, "Select the MDM executable", "", pattern)
        if path:
            self.mdm_edit.setText(path)
            self._validate_mdm()

    def _validate_mdm(self) -> None:
        raw = self.mdm_edit.text().strip()
        if not raw or raw.lower() == "auto":
            tool = MdmLocator.detect("auto")
        else:
            tool = MdmLocator.resolve_tool(raw)
        if tool is None:
            self.mdm_status.setText("Executable not found at that path.")
            self.mdm_status.setStyleSheet(f"color: {self._tokens['danger_text']};")
            return
        ok, message = MdmLocator.validate(tool)
        self.mdm_status.setText(message)
        color = self._tokens["success_text"] if ok else self._tokens["danger_text"]
        self.mdm_status.setStyleSheet(f"color: {color};")
        if ok:
            self.mdm_edit.setText(tool.exe)

    def _browse_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Choose download folder",
                                                self.output_edit.text())
        if path:
            self.output_edit.setText(path)

    def _open_extension_folder(self) -> None:
        folder = _extension_dir()
        try:
            if IS_WIN:
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif IS_MAC:
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except OSError as exc:
            QMessageBox.warning(
                self, "Extension folder", f"Cannot open the folder:\n{exc}"
            )

    def _show_extension_help(self) -> None:
        QMessageBox.information(
            self,
            "Install the Brave extension",
            "1. Open brave://extensions\n"
            "2. Turn on Developer mode (top right)\n"
            "3. Click Load unpacked\n"
            "4. Select this folder:\n"
            f"{_extension_dir()}\n\n"
            "The toolbar button and the panel on YouTube playlists talk to "
            "this app while it is running.",
        )

    def values(self) -> dict:
        return {
            "mdm_cli": self.mdm_edit.text().strip() or "auto",
            "output_dir": self.output_edit.text().strip() or str(Path.home() / "Downloads"),
            "engine": self.engine_combo.currentData(),
            "format": self.format_combo.currentData(),
            "connections": self.connections_spin.value(),
            "concurrency": self.concurrency_spin.value(),
            "subs": self.subs_edit.text().strip(),
            "embed_subs": self.embed_subs.isChecked(),
            "skip_downloaded": self.skip_check.isChecked(),
            "cookies_from_browser": self.cookies_edit.text().strip(),
            "theme": self.theme_combo.currentData(),
            "browser_ask_before_download": self.browser_ask_check.isChecked(),
            "close_to_tray": self.close_to_tray_check.isChecked(),
            "start_with_windows": self.startup_check.isChecked(),
            "music_crossfade": round(self.crossfade_spin.value(), 1),
            "music_gapless": self.gapless_check.isChecked(),
            "music_replaygain": self.replaygain_check.isChecked(),
            "music_fetch_artwork": self.artwork_check.isChecked(),
            "music_include_videos": self.music_videos_check.isChecked(),
        }


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #

class MainWindow(QMainWindow):
    _items = job_field("item")
    _checked = job_field("checked")
    _status = job_field("status")
    _progress = job_field("progress")
    _paths = job_field("path")
    _sizes = job_field("size")
    _errors = job_field("error")

    def __init__(self, config: ConfigManager):
        super().__init__()
        self.config = config
        self.session = DownloadSession()
        self._tokens = theme_tokens(str(config.get("theme", "dark")))
        self.mdm_tool: Optional[MdmTool] = None  # set by _refresh_mdm_state()

        self._items: dict[str, VideoItem] = {}
        self._order: list[str] = []
        self._checked: dict[str, bool] = {}
        self._status: dict[str, str] = {}
        self._progress: dict[str, dict] = {}
        self._paths: dict[str, str] = {}
        self._sizes: dict[str, int] = {}
        self._errors: dict[str, str] = {}
        self._row_of: dict[str, int] = {}
        self._row_widgets: dict[str, dict] = {}
        self._playlist_title = "Playlist"
        self._playlist_dir: Optional[Path] = None
        self._fetcher: Optional[PlaylistFetcher] = None
        self._fetching = False
        self._download_active = False
        self._ffmpeg_warned = False
        self._filter_text = ""
        self._hide_long = False
        self._hover_key = ""
        self._preview_url = ""
        self._thumb_cache: dict[str, QPixmap] = {}
        self._thumb_pending: set[str] = set()
        self._building_table = False
        self._syncing_header = False
        self._closing = False
        self._quitting = False
        self._pending_browser: Optional[dict] = None
        self._queued_browser: Optional[dict] = None
        self._tray: Optional[QSystemTrayIcon] = None
        self._tray_menu: Optional[QMenu] = None
        self._tray_now_action: Optional[QAction] = None
        self._tray_play_action: Optional[QAction] = None
        self._tray_hint_shown = False
        self._bridge: Optional[BridgeServer] = None
        self.music: Optional[MusicController] = None
        self._music_loaded = False
        self._base_window_title = "YT Playlist — Mister Download Manager"

        self._mono_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self._mono_font.setPointSize(9)
        self._title_font = QFont(self.font())
        self._title_font.setBold(True)

        self.setWindowTitle(self._base_window_title)
        self.resize(1180, 760)
        self.setMinimumSize(800, 660)

        self.manager = DownloadManager(self)
        self.manager.progress.connect(self._on_progress)
        self.manager.done.connect(self._on_done)
        self.manager.error.connect(self._on_error)
        self.manager.cancelled.connect(self._on_cancelled)
        self.manager.all_finished.connect(self._on_all_finished)

        self._net = QNetworkAccessManager(self)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(550)
        self._hover_timer.timeout.connect(self._show_preview)
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(180)
        self._filter_timer.timeout.connect(self._apply_filters)
        self._footer_timer = QTimer(self)
        self._footer_timer.setSingleShot(True)
        self._footer_timer.setInterval(120)
        self._footer_timer.timeout.connect(self._refresh_footer)

        self._preview = TrackPreview()
        self._preview.apply_theme(self._tokens)

        self._build_ui()
        self._setup_music()
        self._apply_theme()
        self._refresh_mdm_state()
        self._refresh_summary()
        self._refresh_footer()
        self._refresh_actions()
        self._setup_tray()

    # -- tray / browser bridge ---------------------------------------------
    def _tray_icon(self) -> QIcon:
        path = _asset_path("app.ico")
        try:
            if path.is_file():
                icon = QIcon(str(path))
                if not icon.isNull():
                    return icon
        except OSError:
            pass
        return self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay)

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self._tray_icon()
        self.setWindowIcon(icon)
        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip("YT Playlist — Mister Download Manager")
        menu = QMenu(self)
        show_action = QAction("Open YT Playlist MDM", menu)
        show_action.triggered.connect(self._show_from_tray)
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self._quit_from_tray)
        menu.addAction(show_action)
        if self.music is not None:
            menu.addSeparator()
            self._tray_now_action = QAction("Nothing playing", menu)
            self._tray_now_action.setEnabled(False)
            current_title = self.music.player.title_label.text().strip()
            if current_title and current_title != "Nothing playing":
                self._tray_now_action.setText(current_title)
            menu.addAction(self._tray_now_action)
            self._tray_play_action = QAction("Play", menu)
            self._tray_play_action.triggered.connect(self._tray_toggle_music)
            previous_action = QAction("Previous", menu)
            previous_action.triggered.connect(self._tray_previous_music)
            next_action = QAction("Next", menu)
            next_action.triggered.connect(self._tray_next_music)
            menu.addAction(self._tray_play_action)
            menu.addAction(previous_action)
            menu.addAction(next_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()
        self._tray_menu = menu

    def _show_from_tray(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(
        self, reason: QSystemTrayIcon.ActivationReason
    ) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._show_from_tray()

    def _quit_from_tray(self) -> None:
        self._quitting = True
        self.close()

    def _tray_toggle_music(self, *_args) -> None:
        if self.music is not None:
            self.music.toggle_play()

    def _tray_previous_music(self, *_args) -> None:
        if self.music is not None:
            self.music.previous_track()

    def _tray_next_music(self, *_args) -> None:
        if self.music is not None:
            self.music.next_track()

    def _notify_tray(self, title: str, message: str) -> None:
        if self._tray is not None:
            self._tray.showMessage(
                title,
                message,
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def open_playlist(
        self,
        url: str,
        action: str = "download",
        format_key: Optional[str] = None,
    ) -> str:
        """Entry point for the extension, protocol handler and second instance."""
        url = str(url or "").strip()
        if not is_youtube_url(url):
            return "invalid"
        if self._download_active:
            self._show_from_tray()
            self._toast.show_message("A download is already running", "warning")
            return "busy"
        if format_key and format_key in FORMAT_LABELS:
            self.config.data["format"] = format_key
            try:
                self.config.save()
            except OSError:
                pass
            self._sync_quality_combo()
        if action not in ("fetch", "download"):
            action = "download"
        request = {"url": url, "action": action, "format": format_key}
        self._show_from_tray()
        if self._fetcher is not None and self._fetcher.isRunning():
            self._queued_browser = request
            self._fetcher.cancel()
            self._set_status("Cancelling fetch…")
            return "queued"
        self._pending_browser = request
        self.url_edit.setText(url)
        self._fetch_playlist()
        return "started"

    def _handle_pending_browser(self) -> None:
        request, self._pending_browser = self._pending_browser, None
        if not request:
            return
        self._show_from_tray()
        if request["action"] == "fetch":
            self._toast.show_message(f"Loaded {len(self._order)} tracks", "info")
            return
        if not self._order:
            return
        if bool(self.config.get("browser_ask_before_download", False)):
            answer = QMessageBox.question(
                self,
                "Download from browser",
                f"Download {len(self._order)} videos from “{self._playlist_title}”?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._toast.show_message("Download cancelled", "info")
                return
        self._start_downloads(self._order)

    def bridge_snapshot(self) -> dict:
        if self._download_active:
            state = "downloading"
        elif self._fetching:
            state = "fetching"
        else:
            state = "idle"
        total = len(self._order)
        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "state": state,
            "playlist": self._playlist_title if total else "",
            "total": total,
            "completed": sum(
                1 for key in self._order if self._status.get(key) == "Complete"
            ),
            "failed": sum(
                1 for key in self._order if self._status.get(key) == "Error"
            ),
            "active": bool(self._download_active),
        }

    def bridge_mode(self) -> str:
        return "ask" if self.config.get("browser_ask_before_download", False) else "auto"

    # -- UI construction ----------------------------------------------------
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(14, 12, 14, 8)
        layout.setSpacing(10)

        header = QFrame()
        header.setObjectName("headerCard")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(14, 10, 14, 10)
        header_layout.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        brand = QLabel("YT Playlist")
        brand.setObjectName("brand")
        subtitle = QLabel("Mister Download Manager")
        subtitle.setObjectName("brandSub")
        self.engine_label = QLabel("")
        self.engine_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top_row.addWidget(brand)
        top_row.addWidget(subtitle)
        top_row.addSpacing(6)
        top_row.addWidget(self.engine_label)
        top_row.addStretch(1)
        self.theme_btn = QPushButton()
        self.theme_btn.setObjectName("ghost")
        self.theme_btn.setToolTip("Switch between the dark and light interface")
        self.theme_btn.clicked.connect(self._toggle_theme)
        self.settings_btn = QPushButton("Settings")
        self.settings_btn.setObjectName("ghost")
        self.settings_btn.clicked.connect(self._open_settings)
        top_row.addWidget(self.theme_btn)
        top_row.addWidget(self.settings_btn)
        header_layout.addLayout(top_row)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("Paste a YouTube playlist or video link…")
        self.url_edit.setMinimumWidth(160)
        self.url_edit.setAccessibleName("YouTube playlist or video link")
        self.url_edit.setClearButtonEnabled(True)
        self.url_edit.returnPressed.connect(self._fetch_playlist)
        self.fetch_btn = QPushButton("Load link")
        self.fetch_btn.setObjectName("accent")
        self.fetch_btn.setMinimumWidth(78)
        self.fetch_btn.clicked.connect(self._fetch_playlist)
        self.download_btn = QPushButton("Download Selected")
        self.download_btn.setObjectName("primary")
        self.download_btn.setMinimumWidth(178)
        self.download_btn.setToolTip("Download every ticked track that is not already complete")
        self.download_btn.clicked.connect(self._download_selected)
        self.quality_combo = QComboBox()
        for key, label in FORMAT_LABELS.items():
            self.quality_combo.addItem(label, key)
        self._sync_quality_combo()
        self.quality_combo.setMinimumWidth(150)
        self.quality_combo.setAccessibleName("Download quality")
        self.quality_combo.setToolTip(
            "Quality for the next download batch. Settings sets the default."
        )
        self.quality_combo.currentIndexChanged.connect(self._on_quality_changed)
        quality_label = QLabel("Quality")
        quality_label.setObjectName("muted")
        self.output_btn = QPushButton("Save to: Downloads")
        self.output_btn.setObjectName("ghost")
        self.output_btn.setToolTip("Change the download folder")
        self.output_btn.clicked.connect(self._change_output_dir)
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(self.fetch_btn)
        options_row = QHBoxLayout()
        options_row.setSpacing(8)
        options_row.addWidget(self.download_btn)
        options_row.addWidget(quality_label)
        options_row.addWidget(self.quality_combo)
        options_row.addWidget(self.output_btn)
        layout.addWidget(header)

        self.downloads_page = QWidget()
        downloads_layout = QVBoxLayout(self.downloads_page)
        downloads_layout.setContentsMargins(0, 0, 0, 0)
        downloads_layout.setSpacing(10)

        url_card = QFrame()
        url_card.setObjectName("headerCard")
        url_card_layout = QVBoxLayout(url_card)
        url_card_layout.setContentsMargins(14, 10, 14, 10)
        url_card_layout.setSpacing(0)
        url_card_layout.addLayout(url_row)
        url_card_layout.addSpacing(10)
        options_row.addStretch(1)
        url_card_layout.addLayout(options_row)
        downloads_layout.addWidget(url_card)

        self.banner = QLabel()
        self.banner.setObjectName("banner")
        self.banner.setWordWrap(True)
        self.banner.setTextFormat(Qt.TextFormat.RichText)
        self.banner.linkActivated.connect(self._open_settings)
        self.banner.hide()
        downloads_layout.addWidget(self.banner)

        self.summary_card = QFrame()
        self.summary_card.setObjectName("summaryCard")
        summary_layout = QHBoxLayout(self.summary_card)
        summary_layout.setContentsMargins(14, 10, 14, 10)
        summary_layout.setSpacing(10)
        summary_text = QVBoxLayout()
        summary_text.setSpacing(2)
        self.summary_title = QLabel("No playlist loaded")
        self.summary_title.setObjectName("summaryTitle")
        self.summary_meta = QLabel("Load a playlist to see its tracks here.")
        self.summary_meta.setWordWrap(True)
        self.summary_meta.setObjectName("summaryMeta")
        summary_text.addWidget(self.summary_title)
        summary_text.addWidget(self.summary_meta)
        self.summary_badge = QLabel("0 selected")
        self.summary_badge.setObjectName("summaryBadge")
        self.summary_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        summary_layout.addLayout(summary_text, 1)
        summary_layout.addWidget(self.summary_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        downloads_layout.addWidget(self.summary_card)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(10)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("search")
        self.search_edit.setAccessibleName("Search downloads")
        self.search_edit.setPlaceholderText("Search tracks or channels…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(220)
        self.search_edit.setMaximumWidth(360)
        self.search_edit.textChanged.connect(self._on_filter_text_changed)
        self.hide_long_check = QCheckBox("Hide mixes over 15 min")
        self.hide_long_check.setToolTip(
            "Hide videos longer than 15 minutes, such as full mixes and livestreams."
        )
        self.hide_long_check.toggled.connect(self._on_hide_long_changed)
        self.filter_count = QLabel("No tracks loaded")
        self.filter_count.setObjectName("filterCount")
        self.clear_selection_btn = QPushButton("Clear all selections")
        self.clear_selection_btn.setObjectName("ghost")
        self.clear_selection_btn.clicked.connect(self._clear_selection)
        filter_row.addWidget(self.search_edit)
        filter_row.addWidget(self.clear_selection_btn)
        filter_row.addStretch(1)
        filter_row.addWidget(self.hide_long_check)
        filter_row.addWidget(self.filter_count)
        downloads_layout.addLayout(filter_row)

        self.table = PlaylistTable(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["", "Title", "Duration", "Status", "Progress / Speed", ""]
        )
        self.table.setAccessibleName("Playlist tracks")
        self.table.setItemDelegate(DownloadDelegate(self, self.table))
        self.table.cellClicked.connect(lambda row, col: self._open_row_menu(self.table.key_at(row), self.table.viewport().mapToGlobal(self.table.visualRect(self.table.model().index(row, col)).bottomLeft())) if col == 5 else None)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(48)
        self.table.verticalHeader().setMinimumSectionSize(44)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setCornerButtonEnabled(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setMouseTracking(True)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        header_view = self.table.horizontalHeader()
        header_view.setHighlightSections(False)
        header_view.setSectionsClickable(False)
        header_view.setMinimumHeight(38)
        header_view.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 42)
        header_view.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 82)
        header_view.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 110)
        header_view.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 208)
        header_view.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(5, 46)

        self.header_check = QCheckBox(header_view)
        self.header_check.setObjectName("headerCheck")
        self.header_check.setTristate(True)
        self.header_check.setAccessibleName("Select all visible tracks")
        self.header_check.setFixedSize(20, 20)
        self.header_check.setStyleSheet(
            "QCheckBox { background: transparent; margin: 0; padding: 0; }"
            "QCheckBox::indicator { width: 16px; height: 16px; }"
        )
        self.header_check.setToolTip("Select or clear all visible tracks")
        self.header_check.clicked.connect(self._on_header_check_clicked)
        self.header_check.hide()

        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellEntered.connect(self._on_cell_entered)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.hover_left.connect(self._hide_preview)
        header_view.geometriesChanged.connect(self._position_header_check)
        header_view.sectionResized.connect(lambda *_: self._position_header_check())
        downloads_layout.addWidget(self.table, 1)

        self.footer_card = QFrame()
        self.footer_card.setObjectName("footerCard")
        footer_layout = QVBoxLayout(self.footer_card)
        footer_layout.setContentsMargins(14, 10, 14, 10)
        footer_layout.setSpacing(7)
        footer_top = QHBoxLayout()
        self.batch_label = QLabel("No tracks loaded")
        self.batch_label.setObjectName("batchLabel")
        self.size_label = QLabel("Downloaded: 0 B")
        self.size_label.setObjectName("muted")
        footer_top.addWidget(self.batch_label)
        footer_top.addStretch(1)
        footer_top.addWidget(self.size_label)
        footer_layout.addLayout(footer_top)
        self.batch_bar = QProgressBar()
        self.batch_bar.setTextVisible(False)
        self.batch_bar.setFixedHeight(6)
        self.batch_bar.setRange(0, 100)
        self.batch_bar.setValue(0)
        footer_layout.addWidget(self.batch_bar)
        footer_controls = QHBoxLayout()
        footer_controls.setSpacing(8)
        self.auto_scroll_check = QCheckBox("Auto-scroll to active")
        self.auto_scroll_check.setChecked(True)
        self.auto_scroll_check.setToolTip("Keep the track that is downloading in view")
        self.stop_btn = QPushButton("Stop All")
        self.stop_btn.setObjectName("danger")
        self.stop_btn.setMinimumWidth(90)
        self.stop_btn.clicked.connect(self._stop_all)
        self.retry_btn = QPushButton("Retry Failed")
        self.retry_btn.setMinimumWidth(120)
        self.retry_btn.clicked.connect(self._retry_failed)
        self.open_btn = QPushButton("Open Folder")
        self.open_btn.clicked.connect(self._open_folder)
        self.clear_btn = QPushButton("Clear List")
        self.clear_btn.setObjectName("ghost")
        self.clear_btn.clicked.connect(self._clear_list)
        footer_controls.addWidget(self.auto_scroll_check)
        footer_controls.addStretch(1)
        footer_controls.addWidget(self.stop_btn)
        footer_controls.addWidget(self.retry_btn)
        footer_controls.addWidget(self.open_btn)
        footer_controls.addWidget(self.clear_btn)
        footer_layout.addLayout(footer_controls)
        self.footer_card.setMinimumHeight(84)
        downloads_layout.addWidget(self.footer_card)
        self.footer_card.installEventFilter(self)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.addTab(self.downloads_page, "Downloads")
        layout.addWidget(self.tabs, 1)

        self._player_layout = QVBoxLayout()
        self._player_layout.setContentsMargins(0, 0, 0, 0)
        self._player_layout.setSpacing(0)
        layout.addLayout(self._player_layout)

        self.statusBar().showMessage("Ready")
        self._update_output_button()
        self._update_theme_button()
        self._toast = Toast(root, self._tokens)
        self._update_toast_margin()

    def _update_toast_margin(self) -> None:
        if not hasattr(self, "_toast"):
            return
        root = self.centralWidget()
        if root is None:
            return
        obstacle_top: Optional[int] = None
        if self.music is not None and self.music.player.isVisible():
            obstacle_top = self.music.player.mapTo(root, QPoint(0, 0)).y()
        if (
            hasattr(self, "tabs")
            and self.tabs.currentWidget() is getattr(self, "downloads_page", None)
            and self.footer_card.isVisible()
        ):
            footer_top = self.footer_card.mapTo(root, QPoint(0, 0)).y()
            obstacle_top = (
                footer_top if obstacle_top is None else min(obstacle_top, footer_top)
            )
        if obstacle_top is None:
            offset = 18
        else:
            offset = max(18, root.height() - obstacle_top + 10)
        self._toast.set_bottom_offset(offset)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt naming
        if event.type() == QEvent.Type.Resize and (
            obj is self.footer_card
            or (self.music is not None and obj is self.music.player)
        ):
            self._update_toast_margin()
        return super().eventFilter(obj, event)

    # -- music player -------------------------------------------------------
    def _setup_music(self) -> None:
        try:
            self.music = MusicController(
                self.config,
                config_dir(),
                self._tokens,
                ffmpeg_path=find_ffmpeg_exe(),
                parent=self,
            )
        except Exception as exc:  # noqa: BLE001 - music is optional
            LOG.exception("Could not start the music player")
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(24, 24, 24, 24)
            label = QLabel(
                "The music player could not start.\n\n"
                f"{type(exc).__name__}: {exc}\n\n"
                "Check that numpy, tinytag and PyQt6 QtMultimedia are installed."
            )
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            page_layout.addWidget(label)
            self.tabs.addTab(page, "Music")
            self._toast.show_message("The music player could not start.", "error")
            return

        self.tabs.addTab(self.music.tab, "Music")
        self._player_layout.addWidget(self.music.player)
        self.music.player.installEventFilter(self)
        self.music.notify.connect(self._on_music_notify)
        self.music.now_playing_changed.connect(self._on_music_now_playing)
        self.music.playback_state.connect(self._on_music_playback_state)
        self.music.show_main_requested.connect(self._show_music_from_mini)
        self.tabs.currentChanged.connect(self._on_main_tab_changed)
        self._update_toast_margin()

    def _on_main_tab_changed(self, index: int) -> None:
        self._update_toast_margin()
        if (
            self.music is not None
            and not self._music_loaded
            and self.tabs.widget(index) is self.music.tab
        ):
            self._music_loaded = True
            self.music.schedule_refresh(150)

    def _on_music_notify(self, message: str, kind: str) -> None:
        if kind not in ("success", "info", "warning", "error"):
            kind = "info"
        self._toast.show_message(message, kind)
        self.statusBar().showMessage(message, 5000)

    def _on_music_now_playing(self, title: str, artist: str) -> None:
        title = str(title or "").strip()
        artist = str(artist or "").strip()
        label = f"{title} — {artist}" if title and artist else title
        if self._tray_now_action is not None:
            self._tray_now_action.setText(elide_text(label or "Nothing playing", 52))
        if self._tray is not None:
            self._tray.setToolTip(
                f"{label} — {APP_NAME}" if label else self._base_window_title
            )
        if label:
            self.setWindowTitle(f"{elide_text(label, 80)} — YT Playlist MDM")
        else:
            self.setWindowTitle(self._base_window_title)

    def _on_music_playback_state(self, state: str) -> None:
        if self._tray_play_action is None:
            return
        if state == "playing":
            self._tray_play_action.setText("Pause")
        elif state == "paused":
            self._tray_play_action.setText("Resume")
        else:
            self._tray_play_action.setText("Play")

    def _show_music_from_mini(self) -> None:
        self._show_from_tray()
        if self.music is not None:
            self.tabs.setCurrentWidget(self.music.tab)

    def _play_music_key(self, key: str, mode: str = "play") -> None:
        path = self._paths.get(key, "")
        if self.music is None:
            self._toast.show_message("The music player is not available.", "warning")
            return
        if not path or not Path(path).is_file():
            self._toast.show_message("The downloaded file was not found.", "warning")
            return
        self.tabs.setCurrentWidget(self.music.tab)
        if mode == "play":
            self.music.play_paths([path], 0)
        elif mode == "next":
            self.music.queue_paths([path], play_next=True)
        else:
            self.music.queue_paths([path])

    # -- config-driven labels ----------------------------------------------
    def _update_output_button(self) -> None:
        path = str(self.config.get("output_dir", "") or "")
        folder_name = Path(path).name if path else "Downloads"
        if not folder_name:
            folder_name = path
        self.output_btn.setText(f"Save to: {elide_text(folder_name, 26)}")
        self.output_btn.setToolTip(f"Download folder:\n{path}\n\nClick to change")

    def _update_theme_button(self) -> None:
        current = str(self.config.get("theme", "dark"))
        self.theme_btn.setText("Light mode" if current == "dark" else "Dark mode")

    def _sync_quality_combo(self) -> None:
        index = self.quality_combo.findData(self.config.get("format", "best"))
        self.quality_combo.blockSignals(True)
        self.quality_combo.setCurrentIndex(max(0, index))
        self.quality_combo.blockSignals(False)

    def _on_quality_changed(self, index: int) -> None:
        key = self.quality_combo.itemData(index)
        if not key:
            return
        self.config.data["format"] = key
        self.config.save()
        self._set_status(f"Quality set to {self.quality_combo.itemText(index)}")

    def _refresh_mdm_state(self) -> None:
        self.mdm_tool = MdmLocator.detect(self.config.get("mdm_cli", "auto"))
        if self.mdm_tool:
            ok, _ = MdmLocator.validate(self.mdm_tool)
            if not ok:
                self.mdm_tool = None
        self._style_engine_label()
        self._refresh_banner()

    def _style_engine_label(self) -> None:
        if self.mdm_tool:
            text = "MDM ready"
            foreground = self._tokens["success_text"]
            background = self._tokens["emerald_soft"]
            tip = f"Using {self.mdm_tool.exe}"
        else:
            text = "yt-dlp fallback"
            foreground = self._tokens["warning_text"]
            background = self._tokens["amber_soft"]
            tip = "Mister Download Manager was not found; the built-in yt-dlp engine will be used."
        self.engine_label.setText(text)
        self.engine_label.setToolTip(tip)
        self.engine_label.setStyleSheet(
            "QLabel {"
            f" background-color: {background}; color: {foreground};"
            " border-radius: 9px; padding: 3px 9px;"
            " font-size: 11px; font-weight: 700;"
            "}"
        )

    def _refresh_banner(self) -> None:
        if self.mdm_tool:
            self.banner.hide()
            return
        link_color = self._tokens["warning_text"]
        self.banner.setText(
            "Mister Download Manager and the bundled video engine were not found "
            "or failed to start. Downloads will use the slower built-in yt-dlp "
            f'downloader. <a href="settings" style="color: {link_color};">'
            "Open Settings</a>."
        )
        self.banner.show()

    # -- theme --------------------------------------------------------------
    def _toggle_theme(self) -> None:
        new_theme = "light" if self.config.get("theme", "dark") == "dark" else "dark"
        self.config.data["theme"] = new_theme
        self.config.save()
        self._apply_theme()
        self._toast.show_message(f"Switched to {new_theme} theme", "info")

    def _apply_theme(self) -> None:
        self._tokens = theme_tokens(str(self.config.get("theme", "dark")))
        app = QApplication.instance()
        if app:
            style = getattr(app, "_themed_style", None) or app.style()
            if isinstance(style, ThemedStyle):
                style.set_tokens(self._tokens)
            app.setPalette(build_palette(self._tokens))
            app.setStyleSheet(build_stylesheet(self._tokens))
        self._update_theme_button()
        self._preview.apply_theme(self._tokens)
        self._toast.set_theme(self._tokens)
        if self.music is not None:
            self.music.apply_theme(self._tokens)
        self._style_engine_label()
        self._refresh_banner()
        self._rebuild_table()
        self._refresh_summary()
        self._refresh_footer()
        self._refresh_actions()

    # -- fetching -----------------------------------------------------------
    def _fetch_playlist(self) -> None:
        if self._download_active:
            return
        if self._fetcher and self._fetcher.isRunning():
            self._fetcher.cancel()
            self._set_status("Cancelling fetch…")
            return
        url = self.url_edit.text().strip()
        if not url:
            QMessageBox.information(self, "YouTube link", "Paste a YouTube link first.")
            return
        if not re.match(r"^https?://", url, re.IGNORECASE):
            QMessageBox.warning(
                self, "Playlist URL",
                "The address must start with http:// or https://."
            )
            return

        self._fetching = True
        self.fetch_btn.setText("Cancel loading")
        self._refresh_actions()
        self._set_status("Fetching playlist metadata…")

        self._fetcher = PlaylistFetcher(
            url, self.config.get("cookies_from_browser", ""), self
        )
        self._fetcher.loaded.connect(self._on_playlist_loaded)
        self._fetcher.failed.connect(self._on_playlist_failed)
        self._fetcher.warning.connect(self._on_fetch_warning)
        self._fetcher.finished.connect(self._on_fetch_finished)
        self._fetcher.start()
        self._refresh_summary()
        self.statusBar().showMessage("Reading playlist…")

    def _on_fetch_finished(self) -> None:
        self._fetching = False
        self.fetch_btn.setText("Load link")
        self._refresh_summary()
        sender = self.sender()
        if sender is self._fetcher:
            self._fetcher = None
        self._refresh_actions()
        queued, self._queued_browser = self._queued_browser, None
        if queued:
            self.open_playlist(queued["url"], queued["action"], queued.get("format"))

    def _on_fetch_warning(self, message: str) -> None:
        self.statusBar().showMessage(message, 12000)
        self._toast.show_message(message, "warning")

    def _on_playlist_loaded(self, items: list, playlist_title: str) -> None:
        self.session.batch = None
        self._playlist_title = str(playlist_title or "Playlist")
        self._playlist_dir = self._playlist_folder_path()
        self._items = {item.key: item for item in items}
        self._order = [item.key for item in items]
        self._checked = {key: True for key in self._order}
        self._status = {key: "Pending" for key in self._order}
        self._progress = {}
        self._paths = {}
        self._sizes = {}
        self._errors = {}
        already = self._mark_previously_downloaded()
        self._reset_filter()
        self._rebuild_table()
        self._refresh_summary()
        self._refresh_footer()
        self._refresh_actions()

        count = len(self._order)
        if count == 0:
            self._set_status("No videos were found at that URL.")
            self._toast.show_message("No videos were found at that URL.", "warning")
        elif already:
            self._set_status(
                f"Loaded {count} tracks · {already} already downloaded"
            )
            self._toast.show_message(
                f"Loaded {count} tracks · {already} already downloaded", "info"
            )
        else:
            self._set_status(f"Loaded {count} tracks · {self._playlist_title}")
            self._toast.show_message(f"Loaded {count} tracks", "success")
        self.statusBar().showMessage(f"Loaded {count} tracks")
        self._handle_pending_browser()

    def _mark_previously_downloaded(self) -> int:
        """Flag songs already present in the playlist folder; returns the count.

        Matching songs are shown as completed and unticked so a batch download
        only asks for what is missing. Deleting the file (or switching the
        setting off) makes them eligible again.
        """
        if not self._items or not self.config.get("skip_downloaded", True):
            return 0
        folder = self._playlist_dir
        if folder is None:
            return 0
        index = DownloadedIndex(
            playlist_folder_candidates(self._output_root(), folder)
        )
        found = 0
        for key in self._order:
            item = self._items.get(key)
            if item is None:
                continue
            path = index.find(item.video_id)
            if not path:
                continue
            self._paths[key] = path
            try:
                self._sizes[key] = Path(path).stat().st_size
            except OSError:
                self._sizes[key] = 0
            self._progress[key] = {"percent": 100, "speed": "", "eta": ""}
            self._status[key] = "Complete"
            self._checked[key] = False
            found += 1
        return found

    def _on_playlist_failed(self, message: str) -> None:
        self._pending_browser = None
        self._set_status("Could not read the playlist.")
        self.statusBar().showMessage("Fetch failed")
        if "cancel" in (message or "").lower():
            self._refresh_actions()
            return
        box = QMessageBox(self)
        box.setWindowTitle("Could not load this link")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText("Check the link and your connection, then try again. Your previous list is still available.")
        box.setDetailedText(message)
        box.exec()
        self._refresh_actions()

    # -- theme/filter helpers ----------------------------------------------
    def _on_filter_text_changed(self, text: str) -> None:
        self._filter_text = text.strip().lower()
        self._filter_timer.start()

    def _on_hide_long_changed(self, checked: bool) -> None:
        self._hide_long = bool(checked)
        self._apply_filters()

    def _apply_filters(self) -> None:
        self._filter_timer.stop()
        self._hide_preview()
        self._rebuild_table()

    def _reset_filter(self) -> None:
        self._filter_text = ""
        self._hide_long = False
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self.hide_long_check.blockSignals(True)
        self.hide_long_check.setChecked(False)
        self.hide_long_check.blockSignals(False)

    def _visible_keys(self) -> list[str]:
        text = self._filter_text
        keys = []
        for key in self._order:
            item = self._items.get(key)
            if item is None:
                continue
            if self._hide_long and item.duration and item.duration > 900:
                continue
            if text:
                haystack = f"{item.title} {item.uploader} {item.channel}".lower()
                if text not in haystack:
                    continue
            keys.append(key)
        return keys

    def _update_filter_count(self) -> None:
        if not self._items:
            self.filter_count.setText("No tracks loaded")
            return
        visible = len(self._visible_keys())
        total = len(self._order)
        self.filter_count.setText(f"Showing {visible} of {total}")

    # -- summary / footer ---------------------------------------------------
    def _refresh_summary(self) -> None:
        self.table.setVisible(bool(self._items))
        self.footer_card.setVisible(bool(self._items))
        self.search_edit.setVisible(bool(self._items))
        self.hide_long_check.setVisible(bool(self._items))
        self.clear_selection_btn.setVisible(bool(self._items))
        self.summary_card.show()
        if not self._items:
            self.summary_title.setText("Loading your playlist…" if self._fetching else "Your next listen starts here")
            self.summary_meta.setText("You can cancel loading at any time." if self._fetching else "Paste a YouTube link above, choose your tracks, and download them to your library.")
            self.summary_badge.hide()
            self._update_filter_count()
            return
        self.summary_badge.show()
        total = len(self._order)
        total_seconds = sum(
            item.duration or 0 for item in self._items.values()
        )
        checked = sum(1 for key in self._order if self._checked.get(key))
        self.summary_title.setText(elide_text(self._playlist_title, 68))
        self.summary_title.setToolTip(self._playlist_title)
        self.summary_meta.setText(
            f"{total} tracks · {format_duration(total_seconds)} total duration"
        )
        hidden = sum(self._checked.get(key, False) for key in set(self._order) - set(self._visible_keys()))
        self.summary_badge.setText(f"{checked} selected" + (f" · {hidden} hidden" if hidden else ""))
        self.summary_card.show()
        self._update_filter_count()

    def _refresh_footer(self) -> None:
        batch = self.session.batch
        if batch is None:
            self.batch_label.setText("Choose the tracks you want to keep")
            self.batch_bar.setValue(0)
            self.size_label.setText("")
        else:
            total, complete, failed, stopped, percent = batch.summary()
            self.batch_label.setText(f"{complete} of {total} downloads complete")
            self.batch_label.setToolTip(f"{failed} failed · {stopped} stopped")
            self.batch_bar.setValue(round(percent))
            self.size_label.setText(f"Downloaded: {format_size(sum(j.size for j in batch.jobs.values()))}")
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        selected = [
            key for key in self._order
            if self._checked.get(key) and self._status.get(key) != "Complete"
        ]
        failed = self._failed_keys()
        has_items = bool(self._items)
        active = self._download_active

        self.fetch_btn.setEnabled(not active)
        self.clear_btn.setEnabled(not active and not self._fetching and has_items)
        self.download_btn.setEnabled(
            not active and not self._fetching and bool(selected)
        )
        self.download_btn.setText(
            f"Download Selected ({len(selected)})" if selected else "Download Selected"
        )
        self.stop_btn.setEnabled(active)
        self.retry_btn.setEnabled(not active and bool(failed))
        self.retry_btn.setText(
            f"Retry Failed ({len(failed)})" if failed else "Retry Failed"
        )
        self.clear_btn.setEnabled(not active and not self._fetching and has_items)
        self.quality_combo.setEnabled(not active)
        self.auto_scroll_check.setEnabled(has_items)
        self.header_check.setEnabled(has_items)

    # -- table construction -------------------------------------------------
    def _rebuild_table(self) -> None:
        if not hasattr(self, "table"):
            return
        self._hide_preview()
        selected = self.table.key_at(self.table.currentRow())
        self.table.records.reader = self._download_cell
        self.table.records.writer = self._write_download_cell
        self.table.records.replace(self._order)
        self.table.proxy.show_keys(self._visible_keys())
        self._row_of = {key: row for row, key in enumerate(self.table.visible_keys())}
        if selected in self._row_of:
            self.table.selectRow(self._row_of[selected])
        self._sync_header_check()
        self._update_filter_count()
        self._refresh_summary()

    def _write_download_cell(self, key, column, value, role):
        if column == 0 and role == Qt.ItemDataRole.CheckStateRole:
            self._checked[key] = value in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
            return True
        return False

    def _download_cell(self, key, column, role):
        item = self._items.get(key)
        if item is None:
            return None
        job = self.session.jobs[key]
        if role == Qt.ItemDataRole.UserRole:
            return key
        if role == Qt.ItemDataRole.CheckStateRole and column == 0:
            return Qt.CheckState.Checked if job.checked else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._title_tooltip(item, key)
        if role == Qt.ItemDataRole.DisplayRole:
            progress = job.progress
            detail = self._progress_detail(key)
            if job.status == "Downloading":
                percent = max(0, float(progress.get("percent", 0)))
                detail = f"{percent:.0f}% · {progress.get('speed', '')} · {progress.get('eta', '')}"
            return ("", item.title, format_duration(item.duration), status_label(job.status), detail, "⋯")[column]
        if role == Qt.ItemDataRole.FontRole and column == 1:
            return self._title_font
        if role == Qt.ItemDataRole.TextAlignmentRole and column in (2, 5):
            return Qt.AlignmentFlag.AlignCenter
        return None

    def _title_tooltip(self, item: VideoItem, key: str) -> str:
        lines = [item.url]
        uploader = item.uploader or item.channel
        if uploader:
            lines.append(uploader)
        path = self._paths.get(key)
        if path:
            lines.append(f"Saved to: {path}")
        return "<br>".join(html.escape(line) for line in lines)

    def _status_tooltip(self, key: str) -> str:
        status = self._status.get(key, "Pending")
        if status == "Error":
            detail = self._errors.get(key, "")
            first = (detail.splitlines() or ["Unknown error"])[0]
            return html.escape(f"Failed: {first}")
        if status == "Complete":
            path = self._paths.get(key, "")
            if path:
                return html.escape(f"Saved to: {path}")
            return "Completed"
        if status == "Downloading":
            return "Downloading now"
        if status == "Queued":
            return "Waiting for a download slot"
        if status == "Paused":
            return "Stopped. Use Retry to resume."
        return status_label(status)

    def _progress_detail(self, key: str) -> str:
        status = self._status.get(key, "Pending")
        if status == "Error":
            detail = self._errors.get(key, "")
            return (detail.splitlines() or [""])[0]
        if status == "Complete":
            return "Done"
        return ""

    def _progress_percent(self, key: str) -> float:
        raw = self._progress.get(key, {}).get("percent", -1)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return -1.0

    def _update_progress_widget(self, key: str) -> None:
        self.table.records.refresh_key(key)

    def _update_row_widgets(self, key: str) -> None:
        self.table.records.refresh_key(key)

    # -- header selection ---------------------------------------------------
    def _sync_header_check(self) -> None:
        if not hasattr(self, "header_check"):
            return
        if self._building_table:
            return
        self._syncing_header = True
        try:
            visible = self._visible_keys()
            if not visible:
                state = Qt.CheckState.Unchecked
            else:
                checked = sum(1 for key in visible if self._checked.get(key))
                if checked == len(visible):
                    state = Qt.CheckState.Checked
                elif checked == 0:
                    state = Qt.CheckState.Unchecked
                else:
                    state = Qt.CheckState.PartiallyChecked
            self.header_check.blockSignals(True)
            self.header_check.setCheckState(state)
            self.header_check.blockSignals(False)
        finally:
            self._syncing_header = False
        if self.table.rowCount() == 0:
            self.header_check.hide()
        else:
            self.header_check.show()
            self.header_check.raise_()
            QTimer.singleShot(0, self._position_header_check)

    def _position_header_check(self) -> None:
        if not hasattr(self, "header_check"):
            return
        header = self.table.horizontalHeader()
        if self.table.rowCount() == 0:
            self.header_check.hide()
            return
        x = header.sectionViewportPosition(0)
        x += max(0, (header.sectionSize(0) - self.header_check.width()) // 2)
        y = max(0, (header.height() - self.header_check.height()) // 2)
        self.header_check.move(max(0, x), y)
        self.header_check.show()
        self.header_check.raise_()

    def _clear_selection(self):
        for key in self._order:
            self._checked[key] = False
        self._rebuild_table()
        self._refresh_summary()
        self._refresh_actions()

    def _on_header_check_clicked(self, _checked: bool = False) -> None:
        visible = self._visible_keys()
        if not visible:
            return
        all_checked = all(self._checked.get(key, True) for key in visible)
        target = not all_checked
        self._syncing_header = True
        self.table.blockSignals(True)
        try:
            for key in visible:
                self._checked[key] = target
                row = self._row_of.get(key)
                if row is None:
                    continue
                cell = self.table.item(row, 0)
                if cell:
                    cell.setCheckState(
                        Qt.CheckState.Checked if target else Qt.CheckState.Unchecked
                    )
        finally:
            self.table.blockSignals(False)
            self._syncing_header = False
        self._sync_header_check()
        self._refresh_summary()
        self._refresh_actions()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._building_table or self._syncing_header or item.column() != 0:
            return
        row = item.row()
        title = self.table.item(row, 1)
        if title is None:
            return
        key = title.data(Qt.ItemDataRole.UserRole)
        if not key:
            return
        self._checked[key] = item.checkState() == Qt.CheckState.Checked
        self._sync_header_check()
        self._refresh_summary()
        self._refresh_actions()

    # -- download orchestration --------------------------------------------
    def _failed_keys(self) -> list[str]:
        return [
            key for key in self._order
            if self._status.get(key) in ("Error", "Paused", "Cancelled")
        ]

    def _has_failed(self) -> bool:
        return bool(self._failed_keys())

    def _download_selected(self) -> None:
        if self._download_active:
            return
        checked = [key for key in self._order if self._checked.get(key)]
        if not checked:
            QMessageBox.information(
                self, "Nothing selected", "Tick at least one video first."
            )
            return
        ready = [key for key in checked if self._status.get(key) != "Complete"]
        if not ready:
            QMessageBox.information(
                self, "Already complete",
                "All selected videos are already downloaded in this session."
            )
            return
        self._start_downloads(ready)

    def _retry_failed(self) -> None:
        if self._download_active:
            return
        failed = self._failed_keys()
        if not failed:
            return
        self._start_downloads(failed)

    def _start_downloads(self, keys: list[str]) -> bool:
        if self._download_active:
            return False
        keys = [key for key in keys if key in self._items]
        if not keys:
            return False
        folder = self._ensure_playlist_dir()
        if folder is None:
            return False
        self._playlist_dir = folder

        if self.config.get("skip_downloaded", True):
            index = DownloadedIndex(
                playlist_folder_candidates(self._output_root(), folder)
            )
            remaining: list[str] = []
            skipped = 0
            for key in keys:
                existing = index.find(self._items[key].video_id)
                if existing:
                    self._mark_already_downloaded(key, existing)
                    skipped += 1
                else:
                    remaining.append(key)
            if skipped:
                self._toast.show_message(
                    f"Skipped {skipped} already downloaded", "info"
                )
                self._refresh_summary()
                self._refresh_footer()
            keys = remaining
            if not keys:
                return False

        settings = self._build_settings()
        if (settings.engine == "native"
                and settings.format_key in AUDIO_CONVERSION_KEYS
                and find_ffmpeg() is None):
            QMessageBox.warning(
                self,
                "ffmpeg not found",
                "ffmpeg is required to convert audio to MP3, Opus or FLAC.\n\n"
                "Install it with:\n    winget install Gyan.FFmpeg\n\n"
                "Or choose Audio only (Original).",
            )
            return False
        if (settings.engine == "native" and settings.format_key in VIDEO_FORMAT_KEYS
                and not self._ffmpeg_warned and find_ffmpeg() is None):
            self._ffmpeg_warned = True
            choice = QMessageBox.warning(
                self,
                "ffmpeg not found",
                "yt-dlp needs ffmpeg to merge YouTube's separate video and audio "
                "streams, and most videos no longer offer a combined format.\n\n"
                "Install it with:\n    winget install Gyan.FFmpeg\n\n"
                "Download anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if choice != QMessageBox.StandardButton.Yes:
                return False

        self.session.begin(keys)
        engine_name = {
            "video-get": "Mister Download Manager (video-get)",
            "direct": "Mister Download Manager (direct URL)",
            "native": "yt-dlp fallback",
        }.get(settings.engine, settings.engine)
        for key in keys:
            self._progress.pop(key, None)
            self._errors.pop(key, None)
            self._set_row_status(key, "Queued")

        self._set_busy(True)
        jobs = [(key, self._items[key]) for key in keys]
        self.manager.start(jobs, settings)
        self._set_status(
            f"Downloading {len(keys)} video(s) · "
            f"{settings.connections} connections · {engine_name}"
        )
        self.statusBar().showMessage(f"Started {len(jobs)} downloads")
        self._toast.show_message(f"Started {len(jobs)} download(s)", "info")
        self._refresh_footer()
        return True

    def _mark_already_downloaded(self, key: str, path: str) -> None:
        self._paths[key] = path
        try:
            self._sizes[key] = Path(path).stat().st_size
        except OSError:
            self._sizes[key] = 0
        self._progress[key] = {"percent": 100, "speed": "", "eta": ""}
        self._errors.pop(key, None)
        self._set_row_status(key, "Complete")

    def _set_busy(self, busy: bool) -> None:
        self._download_active = busy
        self._refresh_actions()

    # -- downloader signals -------------------------------------------------
    def _set_row_status(self, key: str, status: str) -> None:
        old = self._status.get(key)
        self._status[key] = status
        self._update_row_widgets(key)
        if (status == "Downloading" and old != "Downloading"
                and self.auto_scroll_check.isChecked()):
            row = self._row_of.get(key)
            if row is not None:
                title = self.table.item(row, 1)
                if title:
                    self.table.scrollToItem(
                        title, QAbstractItemView.ScrollHint.EnsureVisible
                    )
        self._footer_timer.start()

    def _on_progress(self, key: str, percent: float, speed: str, eta: str) -> None:
        self._progress[key] = {
            "percent": percent,
            "speed": speed or "",
            "eta": eta or "",
        }
        if self._status.get(key) != "Downloading":
            self._set_row_status(key, "Downloading")
        else:
            self._update_progress_widget(key)
        self._footer_timer.start()

    def _on_done(self, key: str, path: str) -> None:
        if path:
            self._paths[key] = path
            try:
                self._sizes[key] = Path(path).stat().st_size
            except OSError:
                self._sizes[key] = 0
        done_item = self._items.get(key)
        if done_item is not None and path and self._playlist_dir is not None:
            DownloadArchive(self._playlist_dir).add(done_item.video_id, path)
        self._progress[key] = {"percent": 100, "speed": "", "eta": ""}
        self._errors.pop(key, None)
        self._set_row_status(key, "Complete")
        row = self._row_of.get(key)
        if row is not None:
            title = self.table.item(row, 1)
            item = self._items.get(key)
            if title and item:
                title.setToolTip(self._title_tooltip(item, key))
        self.statusBar().showMessage(f"Saved: {path or 'completed'}")
        self._footer_timer.start()

    def _on_error(self, key: str, message: str) -> None:
        self._errors[key] = message or "Unknown error"
        self._set_row_status(key, "Error")
        row = self._row_of.get(key)
        if row is not None:
            title = self.table.item(row, 1)
            item = self._items.get(key)
            if title and item:
                title.setToolTip(self._title_tooltip(item, key))
        first = (message or "Unknown error").splitlines()[0]
        self.statusBar().showMessage(f"Error: {first}")
        self._footer_timer.start()

    def _on_cancelled(self, key: str) -> None:
        self._set_row_status(key, "Paused")
        self.statusBar().showMessage("Stopped — use Retry Failed to start it again")
        self._footer_timer.start()

    def _on_all_finished(self) -> None:
        if self._closing:
            return
        self._set_busy(False)
        self._refresh_footer()
        if self.music is not None:
            self.music.schedule_refresh(1200)
        if not self._items:
            return
        batch = self.session.batch
        if batch is None:
            return
        total, complete, errors, stopped, _ = batch.summary()
        message = f"{complete} of {total} downloads complete"
        if errors or stopped:
            message += f" · {errors} failed · {stopped} stopped"
        self.statusBar().showMessage(message)
        self._refresh_summary()
        self._toast.show_message(message, "success" if complete == total else "warning")

    def _stop_all(self) -> None:
        if not self._download_active:
            return
        self._set_status("Stopping… (MDM keeps resumable state)")
        self._toast.show_message("Stopping all downloads…", "warning")
        self.manager.cancel_all()

    # -- row actions --------------------------------------------------------
    def _show_context_menu(self, pos: QPoint) -> None:
        viewport_pos = self.table.viewport().mapFrom(self.table, pos)
        index = self.table.indexAt(viewport_pos)
        if not index.isValid():
            return
        title = self.table.item(index.row(), 1)
        if title is None:
            return
        key = title.data(Qt.ItemDataRole.UserRole)
        if not key:
            return
        self.table.selectRow(index.row())
        menu = self._build_row_menu(key)
        menu.exec(self.table.viewport().mapToGlobal(viewport_pos))
        menu.deleteLater()

    def _open_row_menu(self, key: str, global_pos: QPoint) -> None:
        if key not in self._items:
            return
        row = self._row_of.get(key)
        if row is not None:
            self.table.selectRow(row)
        menu = self._build_row_menu(key)
        menu.exec(global_pos)
        menu.deleteLater()

    def _build_row_menu(self, key: str) -> QMenu:
        item = self._items.get(key)
        status = self._status.get(key, "Pending")
        path = self._paths.get(key, "")
        error = self._errors.get(key, "")
        menu = QMenu(self)
        heading = menu.addAction(elide_text(item.title if item else "Track", 64))
        heading.setEnabled(False)
        menu.addSeparator()

        move = menu.addAction("Move to Top")
        move.setEnabled(self._order.index(key) > 0 if key in self._order else False)
        move.triggered.connect(lambda _=False, k=key: self._move_to_top(k))

        pause = menu.addAction("Pause / Cancel")
        pause.setEnabled(self._download_active and status in ("Queued", "Downloading"))
        pause.triggered.connect(lambda _=False, k=key: self._cancel_key(k))

        retry = menu.addAction("Retry")
        retry.setEnabled(
            not self._download_active
            and status in ("Error", "Paused", "Cancelled")
        )
        retry.triggered.connect(lambda _=False, k=key: self._retry_key(k))

        remove = menu.addAction("Remove from Queue")
        remove.setEnabled(not self._download_active)
        remove.triggered.connect(lambda _=False, k=key: self._remove_key(k))

        if path:
            exists = Path(path).exists()
            menu.addSeparator()
            open_action = menu.addAction("Open File")
            open_action.setEnabled(exists)
            open_action.triggered.connect(lambda _=False, k=key: self._open_file(k))
            reveal_action = menu.addAction("Show in Folder")
            reveal_action.setEnabled(exists)
            reveal_action.triggered.connect(
                lambda _=False, k=key: self._reveal_file(k)
            )
            if self.music is not None:
                menu.addSeparator()
                play_music = menu.addAction("Play in Music")
                play_music.setEnabled(exists)
                play_music.triggered.connect(
                    lambda _=False, k=key: self._play_music_key(k, "play")
                )
                queue_music = menu.addAction("Add to Music Queue")
                queue_music.setEnabled(exists)
                queue_music.triggered.connect(
                    lambda _=False, k=key: self._play_music_key(k, "queue")
                )
                queue_next = menu.addAction("Play Next in Music")
                queue_next.setEnabled(exists)
                queue_next.triggered.connect(
                    lambda _=False, k=key: self._play_music_key(k, "next")
                )

        if error:
            menu.addSeparator()
            details = menu.addAction("Show Error Details")
            details.triggered.connect(
                lambda _=False, k=key: self._show_error_details(k)
            )
        return menu

    def _move_to_top(self, key: str) -> None:
        if key not in self._order:
            return
        self._order.remove(key)
        self._order.insert(0, key)
        self._rebuild_table()
        self.table.scrollToTop()
        self._set_status("Moved track to the top")

    def _cancel_key(self, key: str) -> None:
        if self._status.get(key) not in ("Queued", "Downloading"):
            return
        self.manager.cancel(key)
        self._set_status("Stopping track…")

    def _retry_key(self, key: str) -> None:
        if self._download_active:
            return
        if key not in self._items:
            return
        self._start_downloads([key])

    def _remove_key(self, key: str) -> None:
        if self._download_active:
            return
        if key not in self._items:
            return
        if self._download_active and self._status.get(key) in ("Queued", "Downloading"):
            self.manager.cancel(key)
        self._hide_preview()
        self._order = [k for k in self._order if k != key]
        self._items.pop(key, None)
        self._checked.pop(key, None)
        self._status.pop(key, None)
        self._progress.pop(key, None)
        self._paths.pop(key, None)
        self._sizes.pop(key, None)
        self._errors.pop(key, None)
        self._rebuild_table()
        self._refresh_summary()
        self._refresh_footer()
        self._set_status("Track removed from the queue")

    def _show_error_details(self, key: str) -> None:
        message = self._errors.get(key) or "No details were reported."
        item = self._items.get(key)
        title = item.title if item else "Download error"
        QMessageBox.critical(self, title, message)

    def _open_file(self, key: str) -> None:
        path = self._paths.get(key, "")
        if not path or not Path(path).exists():
            self._toast.show_message("The downloaded file was not found.", "warning")
            return
        try:
            if IS_WIN:
                os.startfile(path)  # type: ignore[attr-defined]
            elif IS_MAC:
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except OSError as exc:
            self._toast.show_message(f"Could not open the file: {exc}", "error")

    def _reveal_file(self, key: str) -> None:
        path = self._paths.get(key, "")
        if not path or not Path(path).exists():
            self._toast.show_message("The downloaded file was not found.", "warning")
            return
        try:
            if IS_WIN:
                subprocess.Popen(["explorer", "/select,", path])
            elif IS_MAC:
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", str(Path(path).parent)])
        except OSError as exc:
            self._toast.show_message(f"Could not open the folder: {exc}", "error")

    # -- hover preview ------------------------------------------------------
    def _on_cell_entered(self, row: int, column: int) -> None:
        if column != 1:
            self._hover_timer.stop()
            self._hide_preview()
            return
        title = self.table.item(row, 1)
        key = title.data(Qt.ItemDataRole.UserRole) if title else ""
        if not key or key not in self._items:
            self._hide_preview()
            return
        if key == self._hover_key and self._preview.isVisible():
            return
        self._hover_key = key
        self._hover_timer.start()

    def _show_preview(self) -> None:
        key = self._hover_key
        item = self._items.get(key)
        if item is None or not self.isActiveWindow():
            return
        self._preview.set_item(item)
        self._preview_url = item.thumbnail
        cached = self._thumb_cache.get(item.thumbnail)
        if cached is not None:
            self._preview.set_thumbnail(cached)
        else:
            self._preview.set_thumbnail(None)
            self._request_thumbnail(item.thumbnail)
        self._preview.show_at(QCursor.pos())

    def _request_thumbnail(self, url: str) -> None:
        if not url or url in self._thumb_cache or url in self._thumb_pending:
            return
        self._thumb_pending.add(url)
        request = QNetworkRequest(QUrl(url))
        request.setHeader(
            QNetworkRequest.KnownHeaders.UserAgentHeader,
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) YTPlaylistMDM/1.0",
        )
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
        )
        reply = self._net.get(request)
        reply.finished.connect(
            lambda r=reply, u=url: self._on_thumbnail_loaded(u, r)
        )

    def _on_thumbnail_loaded(self, url: str, reply) -> None:
        data = bytes(reply.readAll())
        reply.deleteLater()
        self._thumb_pending.discard(url)
        if not data:
            return
        pixmap = QPixmap()
        if not pixmap.loadFromData(data):
            return
        self._thumb_cache[url] = pixmap
        if self._preview.isVisible() and self._preview_url == url:
            self._preview.set_thumbnail(pixmap)

    def _hide_preview(self) -> None:
        self._hover_timer.stop()
        self._hover_key = ""
        self._preview_url = ""
        if self._preview.isVisible():
            self._preview.hide()

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        if column == 0:
            return
        title = self.table.item(row, 1)
        key = title.data(Qt.ItemDataRole.UserRole) if title else ""
        if key and self._paths.get(key):
            self._open_file(key)

    # -- settings / output --------------------------------------------------
    def _open_settings(self, *_args) -> None:
        dialog = SettingsDialog(self.config.data, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.values()
        start_with_windows = bool(values.pop("start_with_windows", False))
        old_output = str(self.config.get("output_dir", "") or "")
        self.config.data.update(values)
        self.config.save()
        set_start_with_windows(start_with_windows)
        self._refresh_mdm_state()
        self._update_output_button()
        self._sync_quality_combo()
        self._apply_theme()
        if self.music is not None:
            self.music.apply_settings()
            if old_output != str(self.config.get("output_dir", "") or ""):
                self.music.on_output_dir_changed()
        self.statusBar().showMessage("Settings saved")
        if self._download_active:
            self._toast.show_message(
                "Settings saved. They apply to the next download batch.", "info"
            )
        else:
            self._toast.show_message("Settings saved.", "success")

    def _change_output_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Choose download folder", self.config.get("output_dir", "")
        )
        if not path:
            return
        self.config.data["output_dir"] = path
        self.config.save()
        self._update_output_button()
        if self.music is not None:
            self.music.on_output_dir_changed()
        self.statusBar().showMessage("Output folder changed")
        self._toast.show_message("Download folder updated", "info")

    def _output_root(self) -> Path:
        return Path(self.config.get("output_dir") or (Path.home() / "Downloads"))

    def _playlist_folder_path(self) -> Path:
        return self._output_root() / sanitize_name(self._playlist_title or "Playlist")

    def _ensure_playlist_dir(self) -> Optional[Path]:
        root = self._output_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(
                self, "Output folder", f"Cannot create the output folder:\n{exc}"
            )
            return None
        folder = self._playlist_folder_path()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(
                self, "Output folder",
                f"Cannot create the playlist folder:\n{exc}"
            )
            return None
        return folder

    def _build_settings(self) -> DownloadSettings:
        engine = self.config.get("engine", "video-get")
        tool = self.mdm_tool  # detected and validated by _refresh_mdm_state()
        if tool is None:
            engine = "native"
        return DownloadSettings(
            engine=engine,
            format_key=self.config.get("format", "best"),
            connections=safe_int(self.config.get("connections"), 8, 1, 128),
            concurrency=safe_int(self.config.get("concurrency"), 2, 1, 4),
            subs=self.config.get("subs", ""),
            embed_subs=bool(self.config.get("embed_subs", False)),
            playlist_dir=self._playlist_dir or (Path.home() / "Downloads"),
            tool=tool,
            cookies=self.config.get("cookies_from_browser", ""),
        )

    # -- misc actions -------------------------------------------------------
    def _set_status(self, text: str, _kind: str = "muted") -> None:
        self.statusBar().showMessage(text)

    def _clear_list(self) -> None:
        if self._download_active:
            QMessageBox.information(
                self, "Downloads running", "Stop the current downloads first."
            )
            return
        self._reset_results()
        self._set_status("List cleared.")
        self._toast.show_message("List cleared", "info")

    def _reset_results(self) -> None:
        self.session.batch = None
        self._footer_timer.stop()
        self._hide_preview()
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        try:
            self.table.clearContents()
            self.table.setRowCount(0)
        finally:
            self.table.setUpdatesEnabled(True)
            self.table.blockSignals(False)
        self._items.clear()
        self._order.clear()
        self._checked.clear()
        self._status.clear()
        self._progress.clear()
        self._paths.clear()
        self._sizes.clear()
        self._errors.clear()
        self._row_of.clear()
        self._row_widgets.clear()
        self._playlist_title = "Playlist"
        self._playlist_dir = None
        self._reset_filter()
        self._sync_header_check()
        self._refresh_summary()
        self._refresh_footer()
        self._refresh_actions()

    def _open_folder(self) -> None:
        folder = self._playlist_dir
        if folder is None:
            folder = Path(self.config.get("output_dir") or (Path.home() / "Downloads"))
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "Open folder", f"Cannot open the folder:\n{exc}")
            return
        try:
            if IS_WIN:
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif IS_MAC:
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except OSError as exc:
            QMessageBox.warning(self, "Open folder", f"Cannot open the folder:\n{exc}")

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._update_toast_margin()
        if hasattr(self, "_toast") and self._toast.isVisible():
            self._toast.reposition()
        self._position_header_check()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if (
            not self._quitting
            and self._tray is not None
            and self._tray.isVisible()
            and bool(self.config.get("close_to_tray", True))
        ):
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray.showMessage(
                    "YT Playlist MDM",
                    "Still running in the notification area. "
                    "Right-click the tray icon to quit.",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return
        self._closing = True
        self._hide_preview()
        self._toast.hide()
        if self._download_active:
            answer = QMessageBox.question(
                self,
                "Downloads running",
                "Downloads are still running. Stop them and exit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._closing = False
                self._quitting = False
                event.ignore()
                return
            self.manager.cancel_all()
            self.manager.pool.waitForDone(3000)
        if self._fetcher and self._fetcher.isRunning():
            self._fetcher.cancel()
            if not self._fetcher.wait(3000):
                # Qt aborts the process if a running QThread is destroyed.
                self._fetcher.terminate()
                self._fetcher.wait(1000)
        if self.music is not None:
            self.music.shutdown()
        try:
            self.config.save()
        except OSError:
            pass
        event.accept()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def setup_logging() -> Path:
    """Rotating log file in the config folder; silent if it is not writable."""
    log_path = config_dir() / "app.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=512_000, backupCount=2, encoding="utf-8"
        )
    except OSError:
        return log_path
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"
    ))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    return log_path


def install_excepthooks(log_path: Path) -> None:
    """Log unhandled errors (a windowless run has no console) and tell the user.

    PyQt also aborts the whole process on an unhandled exception in a slot
    unless a hook like this is installed.
    """
    def hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        LOG.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
        app = QApplication.instance()
        if app is not None and QThread.currentThread() == app.thread():
            try:
                QMessageBox.critical(
                    None, "Unexpected error",
                    f"{exc_type.__name__}: {exc}\n\nDetails were written to:\n{log_path}",
                )
            except Exception:  # noqa: BLE001
                pass

    def thread_hook(args) -> None:
        if args.exc_type is SystemExit:
            return
        LOG.critical(
            "Unhandled exception in thread %s",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = hook
    threading.excepthook = thread_hook


def main() -> int:
    _prepend_bundled_paths()
    args = sys.argv[1:]
    if "--version" in args:
        if sys.stdout is not None:
            print(f"YT Playlist MDM {APP_VERSION}")
        return 0
    background = "--background" in args
    protocol_raw = next(
        (arg for arg in args if arg.lower().startswith("ytplmdm://")), ""
    )
    initial_request = parse_protocol_url(protocol_raw) if protocol_raw else None

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    icon_path = _asset_path("app.ico")
    try:
        if icon_path.is_file():
            app.setWindowIcon(QIcon(str(icon_path)))
    except OSError:
        pass
    log_path = setup_logging()
    install_excepthooks(log_path)
    if yt_dlp is None:
        QMessageBox.critical(
            None, "yt-dlp missing",
            "yt-dlp is not installed.\n\nInstall it with:\n    pip install yt-dlp",
        )
        return 1
    LOG.info(
        "Starting %s; yt-dlp %s; log file %s", APP_VERSION, ytdlp_version(), log_path
    )

    server_name = "YTPlaylistMDM-" + re.sub(
        r"[^A-Za-z0-9_.-]", "_", getpass.getuser() or "user"
    )
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(400):
        payload = json.dumps(
            {"protocol": protocol_raw, "args": args, "background": background}
        )
        probe.write((payload + "\n").encode("utf-8"))
        probe.flush()
        probe.waitForBytesWritten(1000)
        probe.disconnectFromServer()
        return 0
    QLocalServer.removeServer(server_name)
    local_server = QLocalServer(app)
    if not local_server.listen(server_name):
        LOG.warning(
            "Could not start the single-instance server: %s",
            local_server.errorString(),
        )

    config = ConfigManager()
    tokens = theme_tokens(str(config.get("theme", "dark")))
    base_style = QStyleFactory.create("Fusion") or app.style()
    themed_style = ThemedStyle(base_style, tokens)
    app.setStyle(themed_style)
    app._themed_style = themed_style
    app.setPalette(build_palette(tokens))
    app.setStyleSheet(build_stylesheet(tokens))
    window = MainWindow(config)
    bridge = BridgeServer(
        window,
        allowed_origins={f"chrome-extension://{EXTENSION_ID}"},
        app_version=APP_VERSION,
    )
    bridge.start()
    window._bridge = bridge

    def _handle_local_connection() -> None:
        connection = local_server.nextPendingConnection()
        if connection is None:
            return
        handled = False

        def _read_request() -> None:
            nonlocal handled
            if handled:
                return
            if connection.canReadLine():
                raw = bytes(connection.readLine()).decode("utf-8", "replace")
            else:
                raw = bytes(connection.readAll()).decode("utf-8", "replace")
            if not raw.strip():
                return
            handled = True
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {}
            request = parse_protocol_url(str(payload.get("protocol") or ""))
            if request:
                window.open_playlist(
                    request["url"], request["action"], request.get("format")
                )
            connection.disconnectFromServer()

        connection.readyRead.connect(_read_request)
        connection.disconnected.connect(_read_request)

    local_server.newConnection.connect(_handle_local_connection)

    if initial_request:
        window.open_playlist(
            initial_request["url"],
            initial_request["action"],
            initial_request.get("format"),
        )
    elif background and window._tray is not None:
        LOG.info("Started in the background; waiting in the notification area")
    else:
        window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
