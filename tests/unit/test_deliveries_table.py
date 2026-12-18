import pytest
from PyQt5.QtCore import QEvent, Qt
from PyQt5.QtGui import QHelpEvent
from PyQt5.QtWidgets import QToolTip

from models.delivery_table_model import DeliveryRowStatus as Status, DeliveryTableModel
from models.velide_delivery_models import Order
from visual import fonts
from visual.main_view import WINDOW_SIZE
from visual.screens.dashboard_screen import DashboardScreen


def order(key, address="Rua das Flores, 213", sync_details=None):
    return Order(
        internal_id=key,
        customerName="Cliente",
        address=address,
        createdAt="2026-11-11T08:45:30",
        sync_details=sync_details,
    )


@pytest.mark.parametrize("status, label, explanation", [
    (Status.RECONCILED_COMPLETED, "Entregue s/ hora", "sem registro da hora"),
    (Status.INDETERMINATE, "Sem confirmação", "não determinou se a entrega"),
    (Status.MISSING, "Fora da lista", "não confirma o cancelamento"),
    (Status.UNDEFINED, "Sem informação", "Não foi possível identificar"),
    (Status.PARTIAL, "Farmax: parcial", "representa apenas parte"),
    (Status.UNSUPPORTED, "Farmax: sem equivalente", "não tem um estado equivalente"),
])
def test_compact_status_explains_its_meaning_on_hover(status, label, explanation):
    model = DeliveryTableModel()
    delivery = order("1")
    model.add_delivery_acknowledge("1", delivery)
    model.update_delivery("1", delivery, status)
    index = model.index(0, 1)
    assert index.data() == label
    assert explanation in index.data(Qt.ToolTipRole)


@pytest.fixture
def table(qtbot, monkeypatch):
    monkeypatch.setattr(fonts, "fonts", None)
    fonts.load_fonts()
    dashboard = DashboardScreen()
    qtbot.addWidget(dashboard)
    dashboard.resize(*WINDOW_SIZE)
    dashboard.show()
    yield dashboard.deliveries_table


def test_default_dashboard_keeps_street_numbers_visible_across_statuses(table, qapp):
    def add(status):
        delivery = order(status.name)
        table.add_delivery(status.name, delivery)
        table.update_delivery(status.name, delivery, status)

    add(Status.DELIVERED)
    qapp.processEvents()
    model = table.model()
    assert model.headerData(0, Qt.Horizontal) == "Criado em"
    assert model.index(0, 0).data() == "11/11 08:45:30"
    assert model.index(0, 1).data() == "Entregue"
    address_width = table.columnWidth(2)
    assert address_width >= table.sizeHintForColumn(2)

    add(Status.RECONCILED_COMPLETED)
    qapp.processEvents()
    assert table.columnWidth(2) == address_width

    for status in Status:
        if status not in (Status.DELIVERED, Status.RECONCILED_COMPLETED):
            add(status)
    qapp.processEvents()
    # The vertical scrollbar can now take space, but every label and number fits.
    assert not table.horizontalScrollBar().isVisible()
    for column in range(model.columnCount()):
        assert table.columnWidth(column) >= table.sizeHintForColumn(column)


def test_clipped_address_tooltip_includes_explanation_and_sync_details(table, qapp):
    sync = "Velide: COMPLETED | Farmax: PARTIAL — Detalhes da sincronização"
    delivery = order("1", "Avenida das Flores, 213, " + "Bloco A " * 10, sync)
    table.add_delivery("1", delivery)
    table.update_delivery("1", delivery, Status.PARTIAL)
    qapp.processEvents()
    index = table.model().index(0, 2)
    point = table.visualRect(index).center()
    event = QHelpEvent(QEvent.ToolTip, point, table.viewport().mapToGlobal(point))
    qapp.sendEvent(table.viewport(), event)
    try:
        assert delivery.address in QToolTip.text()
        assert "representa apenas parte" in QToolTip.text()
        assert sync in QToolTip.text()
    finally:
        QToolTip.hideText()

    table.update_delivery("1", delivery, Status.DELIVERED)
    assert index.data(Qt.ToolTipRole) == sync
