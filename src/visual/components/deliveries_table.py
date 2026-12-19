from PyQt5.QtWidgets import (
    QTableView,
    QAbstractItemView,
    QHeaderView,
    QToolTip,
    QStyledItemDelegate,
    QMenu,
)

from PyQt5.QtCore import Qt, QEvent, QPersistentModelIndex, pyqtSignal
from PyQt5.QtGui import QFontMetrics
from models.velide_delivery_models import Order
from models.delivery_table_model import DeliveryRowStatus, DeliveryTableModel
from visual.fonts import get_fonts


class ElidingTooltipDelegate(QStyledItemDelegate):
    """
    A delegate that shows a tooltip for an item if the text
    is truncated or elided ('...').
    """

    def helpEvent(self, event, view, option, index):
        """
        This event is triggered when a tooltip is about to be shown.
        """
        # We only handle ToolTip events
        if event.type() != QEvent.ToolTip:
            return super().helpEvent(event, view, option, index)

        # Get the full text for the item
        full_text = index.model().data(index, Qt.DisplayRole)
        if not full_text:
            return False  # Nothing to show

        # Get the font metrics to calculate text width
        font = view.font()
        font_metrics = QFontMetrics(font)

        # Calculate the required width for the full text
        required_width = font_metrics.horizontalAdvance(full_text)

        # Get the available width in the cell's rectangle
        # We subtract a small margin for better visual appearance
        available_width = option.rect.width() - 5

        # If the required width is greater than what's available, show the tooltip
        if required_width > available_width:
            details = index.data(Qt.ToolTipRole)
            tooltip = f"{full_text}\n{details}" if details else full_text
            QToolTip.showText(event.globalPos(), tooltip, view)
            return True  # We handled the event
        else:
            # If text fits, hide any existing tooltip and do nothing
            QToolTip.hideText()

        return super().helpEvent(event, view, option, index)


class DeliveriesTable(QTableView):
    configure_courier = pyqtSignal()
    retry_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fonts = get_fonts()
        self._model = DeliveryTableModel()
        self.configure_table()
        self.retry_enabled = False
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._retry_menu)
        self.activated.connect(self._activate)

    def _activate(self, index):
        if index.isValid() and index.sibling(index.row(), 1).data() == DeliveryRowStatus.LINK_COURIER.value:
            self.configure_courier.emit()

    def _retry_menu(self, position):
        # A rejection can remove this row while the menu's event loop is open.
        index = QPersistentModelIndex(self.indexAt(position))
        if not index.isValid():
            return
        menu = QMenu(self)
        if self._model.index(index.row(), 1).data() == DeliveryRowStatus.LINK_COURIER.value:
            action = menu.addAction("Configurar Entregadores")
            if menu.exec_(self.viewport().mapToGlobal(position)) == action and index.isValid():
                self._activate(self._model.index(index.row(), 1))
            return
        if not self.retry_enabled:
            return
        if self._model.index(index.row(), 1).data() != DeliveryRowStatus.RETRY_JOB.value:
            menu.addAction("Nova tentativa manual indisponível").setEnabled(False)
            menu.exec_(self.viewport().mapToGlobal(position))
            return
        action = menu.addAction("Tentar sincronização novamente")
        if (menu.exec_(self.viewport().mapToGlobal(position)) == action and index.isValid()
                and self._model.index(index.row(), 1).data() == DeliveryRowStatus.RETRY_JOB.value):
            self.retry_requested.emit(index.data(Qt.UserRole))

    def configure_table(self):
        """Sets up the visual properties and behavior of the table."""
        self.setModel(self._model)

        # Disables editting
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)

        h_header = self.horizontalHeader()

        # Changes font
        self.setFont(self.fonts["regular_small"])
        h_header.setFont(self.fonts["regular_small"])

        # Enables horizontal scroll
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        h_header.setSectionResizeMode(QHeaderView.Interactive)

        # Column 0 ("Criado em"): Resize to content
        h_header.setSectionResizeMode(0, QHeaderView.ResizeToContents)

        # Size once from the compact labels so status updates never shift addresses.
        h_header.setSectionResizeMode(1, QHeaderView.Fixed)
        metrics = self.fontMetrics()
        label_width = max(metrics.horizontalAdvance(s.value) for s in DeliveryRowStatus)
        self.setColumnWidth(1, label_width + 12)  # Cell margins and grid line

        # Column 2 ("Endereço"): Takes all remaining space
        h_header.setSectionResizeMode(2, QHeaderView.Stretch)

        # Create and apply the custom delegate ONLY to the column that needs it
        self.setItemDelegateForColumn(2, ElidingTooltipDelegate(self))

        # Optional: Hide the vertical header (the row numbers on the left)
        self.verticalHeader().setVisible(False)

    def add_delivery(self, delivery_id: str, order: Order):
        """Public method to add a new acknowledged delivery."""
        self._model.add_delivery_acknowledge(delivery_id, order)

    def update_delivery(
        self, delivery_id: str, order: Order, new_status: DeliveryRowStatus
    ):
        """Public method to update the status of an existing delivery."""
        self._model.update_delivery(delivery_id, order, new_status)
