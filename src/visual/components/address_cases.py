"""Profile-owned exception inbox for reviewing, correcting and linking orders."""
import json
from datetime import datetime

import pytz
from PyQt5.QtCore import QObject, QTimer, QUrl, Qt
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout,
)
from api.address_cases import ADDRESS_CODES, correction_link


def address(payload):
    return " · ".join(str(payload[key]) for key in ("address", "address2", "neighbourhood", "reference")
                      if payload.get(key))


def receipt(row, zone):
    raw = row["source_receipt_raw"] or json.loads(row["original_payload"]).get("createdAt")
    try:
        instant = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if instant.tzinfo and zone:
            instant = instant.astimezone(pytz.timezone(zone))
        return instant.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return "Data não informada"


def explanation(row, native):
    state = row["case_state"]
    detail = {
        "CONFLICT": "Confira a origem e o cancelamento com o suporte. Não reenvie.",
        "LINKED": "Entrega vinculada e confirmada no Velide.",
        "REVIEWED": "Conferido sem enviar. Nenhuma entrega foi vinculada. "
                    "A rota de uma entrega manual não atualiza esta venda no Farmax.",
        "PENDING": ("Já criou a entrega no Velide? Vincule-a aqui antes de iniciar a rota. " if native else
                    "O envio recusado não criou uma entrega. Confira no Velide Legado antes de corrigir a venda no Farmax. ")
                   + "Marcar como conferido não vincula uma entrega manual nem atualiza o Farmax.",
        "PROCESSING": "Correção em processamento. Aguarde a confirmação do Velide.",
        "UNCERTAIN": "Resultado sem confirmação. Confira no Velide. Não reenvie.",
    }[state]
    scheduled = state == "PROCESSING" and row["submission"] in ("QUEUED", "RETRY")
    parts = ["Endereço original: " + address(json.loads(row["original_payload"])),
             "Motivo da recusa: " + ADDRESS_CODES[row["address_reason"]]]
    if row["corrected_payload"]:
        parts.append("Última leitura: " + address(json.loads(row["corrected_payload"])))
    parts.extend([detail, "Tentativa agendada. Aguarde." if scheduled else "Sem nova tentativa agendada."])
    return "\n\n".join(parts)


class AddressInbox(QObject):
    def __init__(self, dashboard, deliveries, repository):
        super().__init__(dashboard)
        self.store = deliveries._journal
        self.dispatcher = deliveries._dispatcher
        self.native = deliveries._api_config.native
        self.zone = self.native.timezone if self.native else self.store.journal.source_timezone
        self.repository = repository
        self.rows = []
        self.visible = []
        self.busy = False
        self.history = False
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Entregas"))
        bar.addStretch()
        self.pending = QPushButton("Pendências (0)")
        self.archive = QPushButton("Histórico")
        bar.addWidget(self.pending)
        bar.addWidget(self.archive)
        dashboard.main_layout.insertLayout(0, bar)
        self.pending.clicked.connect(lambda: self.open(False))
        self.archive.clicked.connect(lambda: self.open(True))
        self.dialog = QDialog(dashboard)
        self.dialog.resize(560, 520 if self.native else 460)
        layout = QVBoxLayout(self.dialog)
        self.list = QListWidget()
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.list)
        layout.addWidget(self.details)
        self.review = QPushButton()
        self.correct = QPushButton()
        self.link = QPushButton("Vincular a uma entrega existente")
        if self.native:
            self.review.setObjectName("neutral")
            self.correct.setObjectName("neutral")
        layout.addWidget(self.review)
        layout.addWidget(self.correct)
        layout.addWidget(self.link)
        self.list.currentRowChanged.connect(self.show_details)
        self.review.clicked.connect(self.mark)
        self.correct.clicked.connect(self.correct_address)
        self.link.clicked.connect(self.link_delivery)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        self.dispatcher.scope_ready.connect(self.schedule)
        self.dispatcher.address_rejected.connect(self.schedule)
        self.dispatcher.mutation_changed.connect(self.schedule)
        self.dispatcher.delivery_success.connect(self.schedule)
        deliveries.delivery_update.connect(self.status_changed)
        if deliveries._recovery:
            deliveries._recovery.order_state.connect(self.remote_changed)
        self.schedule()

    def remote_changed(self, state):
        if state.get("_address_case"):
            self.schedule()
        else:
            self.status_changed(state["externalOrderId"], None)

    def status_changed(self, internal, _status):
        if any(row["internal_id"] == internal for row in self.rows):
            self.schedule()

    def schedule(self, *_):
        if not self.timer.isActive():
            self.timer.start(400)

    def refresh(self):
        if self.busy:
            self.schedule()
            return
        if getattr(self.store, "_rollout_sealed", False) or self.dispatcher._rollout_paused:
            return
        self.busy = True
        self.review.setEnabled(False)
        self.correct.setEnabled(False)
        self.link.setEnabled(False)
        self.store.submit("address_history", success=self.loaded, failure=self.failed)

    def loaded(self, rows):
        self.busy = False
        self.review.setEnabled(True)
        self.correct.setEnabled(True)
        self.link.setEnabled(True)
        self.rows = rows
        self.pending.setText("Pendências ({})".format(sum(not self.resolved(row) for row in rows)))
        if self.dialog.isVisible():
            self.populate()

    @staticmethod
    def resolved(row):
        return row["case_state"] in ("LINKED", "REVIEWED")

    def open(self, history):
        self.history = history
        self.dialog.setWindowTitle("Histórico de endereços" if history else "Pendências de endereço")
        self.populate()
        self.dialog.show()
        self.dialog.raise_()
        self.refresh()

    def selected(self):
        index = self.list.currentRow()
        return self.visible[index] if 0 <= index < len(self.visible) else None

    def populate(self):
        selected = self.selected()
        self.list.clear()
        self.visible = [row for row in self.rows if self.resolved(row) == self.history]
        owner = "Velide" if self.native else "Velide Legado"
        index = 0
        for i, row in enumerate(self.visible):
            if selected and selected["internal_id"] == row["internal_id"]:
                index = i
            self.list.addItem(f"Pedido {row['internal_id']} · {receipt(row, self.zone)} · {owner}")
        self.list.setCurrentRow(index if self.visible else -1)
        self.show_details()

    def show_details(self):
        row = self.selected()
        self.details.setPlainText(explanation(row, self.native) if row else "Nenhum pedido nesta lista.")
        self.review.setText("Reabrir pendência" if self.history else "Marcar como conferido, sem enviar")
        self.review.setVisible(bool(row and row["case_state"] in ("PENDING", "REVIEWED")))
        self.correct.setText("Corrigir no Velide" if self.native else "Reler endereço do Farmax")
        self.correct.setVisible(bool(row and row["case_state"] == "PENDING" and
                                     (not self.native or correction_link(self.native, row))))
        self.link.setVisible(bool(self.native and row and row["case_state"] == "PENDING" and row["job_id"]
                                  and row["scope"].split("|")[1:] == ["Farmax", self.native.merchant_id,
                                                                      self.native.connection_id]))

    def link_delivery(self):
        from visual.components.delivery_link import DeliveryLinkDialog
        row = self.selected()
        if not row or self.busy or not self.link.isVisible():
            return
        dialog = DeliveryLinkDialog(self.dialog, self.dispatcher, self.repository, row,
                                    address(json.loads(row["original_payload"])), receipt(row, self.zone))
        dialog.finished.connect(self.schedule)
        dialog.open()

    def run(self, method, *args, success=None):
        if self.busy or self.dispatcher._rollout_paused or getattr(self.store, "_rollout_sealed", False):
            return
        self.busy = True
        self.dialog.setEnabled(False)

        def done(result):
            self.busy = False
            self.dialog.setEnabled(True)
            if success:
                success(result)
            self.schedule()

        self.store.submit(method, *args, success=done, failure=self.failed)

    def failed(self, _error):
        self.busy = False
        self.dialog.setEnabled(True)
        self.pending.setText("Conferir pendências")
        self.details.setPlainText("Não foi possível confirmar esta ação. Confira a venda ativa, o endereço alterado "
                                  "e a conexão de origem. Abra a lista novamente.")

    def mark(self):
        row = self.selected()
        if row:
            self.run("review_address", row["internal_id"], row["version"], not self.history)

    def correct_address(self):
        row = self.selected()
        if not row:
            return
        if self.native:
            link = correction_link(self.native, row)
            if not link or not QDesktopServices.openUrl(QUrl(link)):
                self.failed(None)
            return
        args = (row["internal_id"], row["version"], self.repository)

        def confirm(payload):
            prompt = QMessageBox(self.dialog)
            prompt.setTextFormat(Qt.PlainText)
            prompt.setWindowTitle("Confirmar correção no Velide Legado")
            prompt.setText(f"Pedido {row['internal_id']}\nOriginal: {address(json.loads(row['original_payload']))}"
                           f"\nNovo: {address(payload)}\n\nConfira se já existe uma entrega no Velide Legado antes de enviar.")
            send = prompt.addButton("Conferi e quero enviar", QMessageBox.AcceptRole)
            cancel = prompt.addButton("Voltar", QMessageBox.RejectRole)
            prompt.setDefaultButton(cancel)
            prompt.exec_()
            if prompt.clickedButton() is send:
                self.run("reread_address", *args, payload, success=lambda _: self.dispatcher._pump())

        self.run("reread_address", *args, success=confirm)
