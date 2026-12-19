# models/log_table_model.py

import re
from typing import Any, List, Optional
from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt
from PyQt5.QtGui import QBrush, QColor
from pydantic import BaseModel, Field

STATUS_COLORS = {
    "Info": QBrush(QColor(0, 152, 210)),
    "Crítico": QBrush(QColor(78, 29, 31)),
    "Erro": QBrush(QColor(231, 98, 104)),
    "Aviso": QBrush(QColor(211, 118, 0)),
}


def compact_message(message):
    """Keep order and next action in the two-line preview. Details stay verbatim."""
    message = re.sub(r"^(Erro: |Aviso: )+", "", message)
    match = re.search(r"Sincronização pendente \(([^)]+)\): (.*)", message, re.S)
    if not match:
        return message
    order, detail = match.groups()
    for fragment, guidance in (
        ("alterados após", "dados alterados. Confira no Velide antes de reenviar."),
        ("informações diferentes", "dados divergentes. Peça ajuda ao suporte antes de reenviar."),
        ("fuso horário", "horário incerto. Confira o fuso da loja com o suporte."),
        ("espaço", "libere espaço neste computador e tente novamente."),
        ("ocupado", "histórico ocupado. Aguarde a próxima tentativa."),
        ("endereço", "confira o endereço na origem e no Velide."),
    ):
        if fragment in detail:
            detail = guidance
            break
    return message[:match.start()] + ("" if order.startswith("Pedido ") else "Pedido ") + order + ": " + detail


class LogRowModel(BaseModel):
    """
    Represents a single row of data in the log table.
    """

    timestamp: str = Field(..., description="The formatted timestamp of the log entry.")
    level: str = Field(..., description="The log level (e.g., INFO, ERROR).")
    message: str = Field(..., description="The log message content.")


class LogTableModel(QAbstractTableModel):
    """
    A model to hold log data for the LogTable QTableView.
    """

    # The dashboard is a live tail. The rotating files retain the full log.
    MAX_ROWS = 500

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._headers = ["Horário", "Tipo", "Mensagem · Enter para detalhes"]
        self._data: List[LogRowModel] = []

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._data)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self._headers)

    def _font_data(self, index) -> Optional[QBrush]:
        """
        Provides a hook for custom font/color styling based on data.
        Currently returns None, but can be expanded to, for example,
        color rows based on the log level (e.g., ERROR in red).
        """
        row = index.row()
        col = index.column()

        if col != 1:
            return None

        item = self._data[row]
        return STATUS_COLORS.get(item.level, None)

    def data(self, index, role=Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None

        # Handle font/color role, as requested
        if role == Qt.ForegroundRole:
            return self._font_data(index)

        if role in (Qt.ToolTipRole, Qt.AccessibleTextRole) and index.column() == 2:
            return self._data[index.row()].message

        if role != Qt.DisplayRole:
            return None

        row = index.row()
        col = index.column()
        item = self._data[row]

        if col == 0:
            return item.timestamp
        elif col == 1:
            return item.level
        elif col == 2:
            return compact_message(item.message)

        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole) -> Any:
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self._headers[section]
        return None

    def add_log_entry(self, timestamp: str, level: str, message: str) -> None:
        self.add_log_entries([(timestamp, level, message)])

    def add_log_entries(self, entries) -> None:
        rows = [LogRowModel(timestamp=t, level=level, message=msg) for t, level, msg in entries]
        if not rows:
            return
        rows = rows[-self.MAX_ROWS:]
        overflow = self.rowCount() + len(rows) - self.MAX_ROWS
        if overflow > 0:
            self.beginRemoveRows(QModelIndex(), 0, overflow - 1)
            del self._data[:overflow]
            self.endRemoveRows()
        start = self.rowCount()
        self.beginInsertRows(QModelIndex(), start, start + len(rows) - 1)
        self._data.extend(rows)
        self.endInsertRows()
