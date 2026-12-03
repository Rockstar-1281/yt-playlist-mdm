"""Virtual record tables: no widgets or allocated item objects per cell."""
from PyQt6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import QTableView, QStyledItemDelegate, QStyle


class RecordModel(QAbstractTableModel):
    def __init__(self, headers, parent=None):
        super().__init__(parent)
        self.headers = headers
        self.keys = []
        self.positions = {}
        self.reader = lambda key, col, role: None
        self.writer = None

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.keys)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid():
            return self.reader(self.keys[index.row()], index.column(), role)
        return None

    def flags(self, index):
        flags = super().flags(index)
        if self.writer and index.column() == 0:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if self.writer and index.isValid() and self.writer(self.keys[index.row()], index.column(), value, role):
            self.dataChanged.emit(index, index, [role])
            return True
        return False

    def replace(self, keys):
        keys = list(keys)
        if self.keys == keys:
            if keys:
                self.dataChanged.emit(self.index(0, 0), self.index(len(keys)-1, len(self.headers)-1))
            return
        self.beginResetModel()
        self.keys = keys
        self.positions = {key: row for row, key in enumerate(keys)}
        self.endResetModel()

    def refresh_key(self, key):
        row = self.positions.get(key)
        if row is not None:
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.headers)-1))


class RecordFilter(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.allowed = None

    def filterAcceptsRow(self, row, parent):
        return self.allowed is None or self.sourceModel().keys[row] in self.allowed

    def show_keys(self, keys):
        allowed = None if keys is None else set(keys)
        if allowed != self.allowed:
            self.allowed = allowed
            self.invalidateFilter()


class CellReference:
    """Transient adapter for callers that still use item-style selection APIs."""
    def __init__(self, table, row, column):
        self.table, self._row, self._column = table, row, column

    def row(self): return self._row
    def column(self): return self._column
    def data(self, role): return self.table.model().index(self._row, self._column).data(role)
    def text(self): return str(self.data(Qt.ItemDataRole.DisplayRole) or "")
    def checkState(self): return self.data(Qt.ItemDataRole.CheckStateRole)
    def setCheckState(self, state):
        self.table.model().setData(self.table.model().index(self._row, self._column), state, Qt.ItemDataRole.CheckStateRole)
    def setToolTip(self, text):
        # Tooltips are derived from current records, never copied into cells.
        self.table.viewport().update()


class RecordTable(QTableView):
    cellClicked = pyqtSignal(int, int)
    cellDoubleClicked = pyqtSignal(int, int)
    cellEntered = pyqtSignal(int, int)
    itemChanged = pyqtSignal(object)

    def __init__(self, rows=0, columns=0, parent=None):
        super().__init__(parent)
        self.records = RecordModel([""] * columns, self)
        self.proxy = RecordFilter(self)
        self.proxy.setSourceModel(self.records)
        self.setModel(self.proxy)
        self.clicked.connect(lambda i: self.cellClicked.emit(i.row(), i.column()))
        self.doubleClicked.connect(lambda i: self.cellDoubleClicked.emit(i.row(), i.column()))
        self.entered.connect(lambda i: self.cellEntered.emit(i.row(), i.column()))
        self.proxy.dataChanged.connect(self._changed)

    def _changed(self, first, last, roles=None):
        if roles and Qt.ItemDataRole.CheckStateRole in roles:
            self.itemChanged.emit(self.item(first.row(), first.column()))

    def setHorizontalHeaderLabels(self, labels):
        self.records.headers = list(labels)
        self.records.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(labels)-1)

    def rowCount(self): return self.proxy.rowCount()
    def currentRow(self): return self.currentIndex().row()
    def item(self, row, col):
        return CellReference(self, row, col) if 0 <= row < self.rowCount() else None
    def scrollToItem(self, item, hint=QTableView.ScrollHint.EnsureVisible):
        self.scrollTo(self.model().index(item.row(), item.column()), hint)
    def clearContents(self): self.records.replace([])
    def setRowCount(self, count):
        if count == 0: self.records.replace([])
    def key_at(self, row):
        index = self.proxy.mapToSource(self.proxy.index(row, 0))
        return self.records.keys[index.row()] if index.isValid() else None
    def visible_keys(self): return [self.key_at(row) for row in range(self.rowCount())]


class DownloadDelegate(QStyledItemDelegate):
    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paint(self, painter, option, index):
        if index.column() not in (3, 4):
            return super().paint(painter, option, index)
        key = index.data(Qt.ItemDataRole.UserRole)
        job = self.owner.session.jobs.get(key)
        if job is None: return
        painter.save()
        t = self.owner._tokens
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected:
            painter.fillRect(option.rect, QColor(t['selection']))
        if index.column() == 3:
            role = {'Complete':'success_text', 'Error':'danger_text',
                    'Downloading':'info_text', 'Queued':'info_text',
                    'Paused':'warning_text'}.get(job.status, 'muted')
            painter.setPen(QColor(t['text'] if selected else t[role]))
            rect = option.rect.adjusted(8, 0, -8, 0)
            painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter, index.data() or '')
        else:
            rect = option.rect.adjusted(10, 8, -10, -8)
            text = index.data() or ''
            painter.setPen(QColor(t['text'] if selected else t['muted']))
            painter.drawText(rect.adjusted(0, 0, 0, -8), Qt.AlignmentFlag.AlignVCenter,
                             painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, rect.width()))
            if job.status in ('Queued','Downloading','Complete'):
                bar = rect.adjusted(0, rect.height()-3, 0, 0)
                painter.fillRect(bar, QColor(t['border']))
                pct = 100 if job.status == 'Complete' else max(0,min(100,float(job.progress.get('percent',0))))
                bar.setWidth(round(bar.width()*pct/100))
                painter.fillRect(bar, QColor(t['success_text']))
        if option.state & QStyle.StateFlag.State_HasFocus:
            painter.setPen(QPen(QColor(t['focus']), 2))
            painter.drawRect(option.rect.adjusted(1,1,-2,-2))
        painter.restore()
