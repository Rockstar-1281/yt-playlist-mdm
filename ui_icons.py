"""Consistent scalable outline icons and width-aware labels for Chloe Music."""
from PyQt6.QtCore import QByteArray, QSize, Qt
from PyQt6.QtGui import QIcon, QPixmap, QPainter
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QLabel

PATHS = {
    'play': '<path d="M8 5l11 7-11 7z"/>',
    'pause': '<path d="M8 5v14M16 5v14"/>',
    'previous': '<path d="M6 5v14M18 5L8 12l10 7z"/>',
    'next': '<path d="M18 5v14M6 5l10 7-10 7z"/>',
    'shuffle': '<path d="M3 6h3c5 0 7 12 12 12h3M3 18h3c2 0 4-3 6-6s4-6 6-6h3M18 3l3 3-3 3M18 15l3 3-3 3"/>',
    'repeat': '<path d="M4 9V6h15M16 3l3 3-3 3M20 15v3H5M8 15l-3 3 3 3"/>',
    'repeat-one': '<path d="M4 9V6h15M16 3l3 3-3 3M20 15v3H5M8 15l-3 3 3 3M11 10l2-1v6"/>',
    'queue': '<path d="M3 5h18M3 10h18M3 15h10M17 14l5 3-5 3z"/>',
    'mini': '<rect x="3" y="4" width="18" height="16" rx="2"/><rect x="12" y="12" width="7" height="6" rx="1"/>',
    'restore': '<path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/>',
    'close': '<path d="M6 6l12 12M6 18L18 6"/>',
    'more': '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    'music': '<path d="M9 18V5l11-2v13M9 8l11-2"/><ellipse cx="6" cy="18" rx="3" ry="2"/><ellipse cx="17" cy="16" rx="3" ry="2"/>',
    'heart': '<path d="M12 20S2 14 2 8a5 5 0 0 1 10-1A5 5 0 0 1 22 8c0 6-10 12-10 12z"/>',
    'moon': '<path d="M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z"/>',
    'equalizer': '<path d="M4 7h16M4 12h16M4 17h16"/><circle cx="9" cy="7" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="7" cy="17" r="2"/>',
}


def icon(name, color='#CBD5E1', size=20):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
           f'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
           f'stroke-linejoin="round">{PATHS.get(name, PATHS["music"])}</svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pixmap = QPixmap(size*2, size*2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def set_button_icon(button, name, label, color='#CBD5E1', size=20):
    button.setText('')
    button.setProperty('iconName', name)
    button.setIcon(icon(name, color, size))
    button.setIconSize(QSize(size, size))
    button.setToolTip(label)
    button.setAccessibleName(label)


class ElidedLabel(QLabel):
    def __init__(self, text='', parent=None):
        super().__init__('', parent)
        self._full_text = text
        self.setMinimumWidth(0)
        self.setText(text)

    def setText(self, text):
        self._full_text = str(text)
        self.setAccessibleName(self._full_text)
        self._elide()

    def _elide(self):
        super().setText(self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, max(20, self.width())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()
