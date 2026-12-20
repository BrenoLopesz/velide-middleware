from collections import deque

from PyQt5.QtCore import QTimer, pyqtSlot, Qt, QPersistentModelIndex
from PyQt5.QtWidgets import QTableView, QHeaderView, QAbstractItemView, QDialog, QPlainTextEdit, QVBoxLayout, QPushButton
from models.log_table_model import LogTableModel
from visual.fonts import get_fonts


class LogTable(QTableView):
    def __init__(self):
        super().__init__()
        self.fonts = get_fonts()

        self._model = LogTableModel(self)
        self.setModel(self._model)
        self._pending = deque(maxlen=self._model.MAX_ROWS)
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.timeout.connect(self._flush)
        self._configure_table()
        self.activated.connect(self._details)
        self.setAccessibleDescription("Selecione uma mensagem e pressione Enter para abrir os detalhes.")
        self.setSelectionBehavior(QAbstractItemView.SelectRows)

    def _details(self, index):
        if not index.isValid():
            return
        popup = QDialog(self)
        popup.setAttribute(Qt.WA_DeleteOnClose)
        popup.setWindowTitle(f"{index.sibling(index.row(), 0).data()} · {index.sibling(index.row(), 1).data()}")
        layout = QVBoxLayout(popup)
        text = QPlainTextEdit(popup)
        text.setReadOnly(True)
        text.setPlainText(index.sibling(index.row(), 2).data(Qt.ToolTipRole))
        layout.addWidget(text)
        close = QPushButton("Fechar", popup)
        close.clicked.connect(popup.accept)
        layout.addWidget(close)
        popup.resize(460, 230)
        popup.show()

    def _configure_table(self):
        """Sets up the visual properties and behavior of the table."""

        # Disables editting
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)

        self.setFont(self.fonts["regular_small"])
        # --- Column Sizing ---
        h_header = self.horizontalHeader()
        h_header.setFont(self.fonts["regular_small"])

        # Column 0 ("Horário"): Fixed width
        h_header.setSectionResizeMode(0, QHeaderView.Fixed)
        self.setColumnWidth(0, 110)

        # Column 1 ("Tipo"): Fixed width
        h_header.setSectionResizeMode(1, QHeaderView.Fixed)
        self.setColumnWidth(1, 65)  # Adjusted width slightly

        # Column 2 ("Mensagem"): Takes all remaining space
        h_header.setSectionResizeMode(2, QHeaderView.Stretch)

        # ResizeToContents remeasures every previous row on each scroll.
        # Allow two lines and expose the full message in the tooltip.
        self.setWordWrap(True)
        self.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.verticalHeader().setDefaultSectionSize(2 * self.fontMetrics().lineSpacing() + 8)
        self.verticalHeader().setVisible(False)

    @pyqtSlot(str, str, str)
    def add_row(self, formatted_time: str, level: str, message: str):
        self._pending.append((str(formatted_time), str(level), str(message)))
        if not self._flush_timer.isActive():
            self._flush_timer.start(50)

    def _flush(self):
        scroll = self.verticalScrollBar()
        follow = scroll.value() >= scroll.maximum() and not scroll.isSliderDown()
        anchor = QPersistentModelIndex(self._model.index(self.rowAt(0), 0))
        self._model.add_log_entries(self._pending)
        self._pending.clear()
        if follow:
            self.scrollToBottom()
        elif anchor.isValid():
            self.scrollTo(self._model.index(anchor.row(), 0), QAbstractItemView.PositionAtTop)
        else:
            self.scrollToTop()
