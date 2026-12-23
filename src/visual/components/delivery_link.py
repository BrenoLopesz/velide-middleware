"""Confirm an existing Velide delivery without sending another import."""
import pytz
from PyQt5.QtCore import Qt, QThreadPool, pyqtSlot
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton, QVBoxLayout,
)


def label(text):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    widget.setText(text)
    return widget


class DeliveryLinkDialog(QDialog):
    def __init__(self, parent, dispatcher, repository, case, address, received):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Vincular a uma entrega existente")
        self.setMinimumWidth(440)
        self.resize(540, 460)
        self.dispatcher, self.repository, self.case = dispatcher, repository, case
        self.ticket = dispatcher._ticket()
        self.saving = False
        self.candidates = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        title = label(f"Pedido {case['internal_id']} · Farmax")
        title.setObjectName("title")
        layout.addWidget(title)
        self.source = label(received)
        self.received = received
        layout.addWidget(self.source)
        layout.addWidget(label("Endereço original: " + address))
        self.status = label("Consultando as entregas disponíveis no Velide…")
        layout.addWidget(self.status)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filtrar por endereço, horário ou código")
        self.search.textChanged.connect(self.filter)
        self.search.hide()
        layout.addWidget(self.search)
        self.list = QListWidget()
        self.list.setAccessibleName("Entregas manuais disponíveis")
        self.list.setWordWrap(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setStyleSheet("""
            QListWidget { border: 1px solid #cbd5e1; border-radius: 6px; }
            QListWidget::item { padding: 10px; border-bottom: 1px solid #e2e8f0; }
            QListWidget::item:selected { background: #dbeafe; color: #1e3a8a; }
        """)
        self.list.itemSelectionChanged.connect(self.selection_changed)
        layout.addWidget(self.list, 1)
        self.hint = label("A saída e o retorno da rota serão informados ao Farmax. Cancelar a venda também "
                          "poderá cancelar a entrega vinculada. Nenhuma entrega será criada.")
        self.hint.hide()
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        self.back = QPushButton("Voltar")
        self.back.setObjectName("neutral")
        self.back.clicked.connect(self.reject)
        self.confirm = QPushButton("Confirmar vínculo")
        self.confirm.setEnabled(False)
        self.confirm.clicked.connect(self.submit)
        self.back.setAutoDefault(False)
        self.confirm.setAutoDefault(False)
        actions.addWidget(self.back)
        actions.addWidget(self.confirm, 1)
        layout.addLayout(actions)
        dispatcher.scope_invalidated.connect(self.invalidate)
        self.request()

    def invalidate(self):
        # A replacement session must not see the previous connection's data.
        # Any in-flight commit will be recovered from the authoritative feed.
        super().reject()

    def reject(self):
        if not self.saving:
            super().reject()

    def request(self, candidate=None):
        if not self.dispatcher.link_ready(self.ticket):
            self.finish("Aguarde a sincronização da conexão de origem e abra o pedido novamente.")
            return
        self.saving = candidate is not None
        worker = self.dispatcher.delivery_link_worker(self.ticket, self.case, self.repository, candidate)
        worker.signals.result.connect(self.completed)
        worker.signals.failed.connect(self.failed)
        QThreadPool.globalInstance().start(worker)

    @pyqtSlot(object)
    def completed(self, result):
        if not self.dispatcher.link_ready(self.ticket):
            self.invalidate()
            return
        if self.saving:
            self.dispatcher.mutation_changed.emit(self.case["internal_id"])
            self.finish("Entrega vinculada. Acompanhe o pedido no Histórico após a sincronização.", success=True)
            return
        if not result or not result.deliveries:
            self.finish("Nenhuma entrega disponível para este pedido. Confira a loja e se a entrega manual "
                        "está pendente, sem bloqueio e ainda não saiu para entrega.")
            return
        self.source.setText(f"{result.connectionName} · {self.received}")
        self.status.setText("Qual entrega foi criada para esta venda?")
        zone = pytz.timezone(self.dispatcher.native.timezone)
        self.candidates = result.deliveries
        for row in self.candidates:
            destination = " · ".join(part for part in (row.address, row.additionalInfo) if part)
            created = row.createdAt.astimezone(zone).strftime("%d/%m/%Y às %H:%M")
            self.list.addItem(f"{destination}\n{created}  ·  {str(row.id)[:8]}")
        self.list.setCurrentRow(-1)
        self.search.setVisible(len(self.candidates) > 5)
        self.hint.show()

    def filter(self, value):
        self.list.setCurrentRow(-1)
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setHidden(value.strip().casefold() not in item.text().casefold())

    def selection_changed(self):
        self.confirm.setEnabled(not self.saving and bool(self.list.selectedItems()))

    def submit(self):
        selected = self.list.selectedItems()
        if self.saving or len(selected) != 1 or selected[0].isHidden():
            return
        candidate = self.candidates[self.list.row(selected[0])]
        for control in (self.list, self.search, self.back, self.confirm):
            control.setEnabled(False)
        self.confirm.setText("Vinculando…")
        self.request(candidate)

    @pyqtSlot(dict)
    def failed(self, error):
        if not self.dispatcher.link_ready(self.ticket):
            self.invalidate()
            return
        if self.saving:
            # A lost HTTP response can follow a successful commit. Reconcile
            # through the normal order feed; never synthesize a local mapping.
            self.dispatcher.mutation_changed.emit(self.case["internal_id"])
        if error["code"] in ("FORBIDDEN", "PERMISSION_DENIED", "SOURCE_FORBIDDEN", "HTTP_403"):
            message = "Sem acesso para vincular esta entrega. Confira a loja, a conexão e suas permissões."
        elif error["code"] in ("STALE_LINK", "LOCAL_PRECONDITION"):
            message = "Os dados mudaram. Confira a venda ativa no Farmax e abra a pendência novamente."
        elif self.saving:
            message = "Vínculo sem confirmação. Aguarde a sincronização e confira o Histórico antes de tentar novamente."
        else:
            message = "Não foi possível consultar as entregas. Confira a conexão com o Velide e tente novamente."
        self.finish(message)

    def finish(self, message, success=False):
        self.saving = False
        self.status.setObjectName("success" if success else "error")
        self.status.style().polish(self.status)
        self.status.setText(message)
        for control in (self.list, self.search, self.hint, self.confirm):
            control.hide()
        self.back.setEnabled(True)
        self.back.setText("Fechar" if success else "Voltar")
        self.adjustSize()
