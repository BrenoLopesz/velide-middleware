"""Profile-owned exception inbox for reviewing, correcting and linking orders."""
import json
import time
from datetime import datetime, timezone

import pytz
from PyQt5.QtCore import QObject, QTimer, QUrl, Qt
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout,
)
from api.address_cases import ADDRESS_CODES, COVERAGE, correction_link
from api.farmax_reviews import GAP_SECONDS


GUIDANCE = {
    "HISTORY": ("Viagem encontrada após a saída", "Confira o histórico do Velide, inclusive entregas manuais e canceladas. "
                "Não reenvie. Marcar como conferido apenas arquiva este aviso."),
    "DESTINATION": ("Destino diferente", "Compare o destino no Farmax e no Velide antes de despachar. "
                    "A integração mantém a logística e não altera os endereços."),
    "HEADER": ("Entrega ausente no Farmax", "Confira se a entrega ainda existe na venda. A ausência não confirma cancelamento."),
    "REMOVED": ("Exclusão registrada", "Confira a remoção da entrega e os itens no Farmax. Não reenvie."),
    "EPISODE": ("Histórico de criação divergente", "Confira se o número da venda foi reutilizado. Procure o suporte."),
    "ITEMS": ("Itens a confirmar", "Confira os itens e as posições da venda no Farmax. Aguarde a nova leitura."),
    "CLOCKS": ("Horários divergentes", "Confira a origem da venda e os horários dos itens no Farmax."),
    "DETAILS": ("Dados dos itens divergentes", "Confira endereço, referência e horários dos itens no Farmax."),
    "IDENTITY": ("Origem em conflito", "Confira a venda original, os itens e o vínculo com o suporte. Não reenvie."),
    "DATE": ("Data divergente", "Confira as datas da venda e da entrega com o suporte. Não reenvie."),
    "BRANCH": ("Filial divergente", "Confira a filial da venda e a conexão de origem com o suporte."),
    "CUSTOMER": ("Cliente divergente", "Confira se a venda e a entrega pertencem ao mesmo cliente."),
    "ADDRESS": ("Endereço a conferir", "Confira o endereço e a identidade da venda com o suporte."),
    "CANCELLATION": ("Cancelamento em conflito", "Confira o cancelamento no Velide e no Farmax. Não reenvie."),
    "UNCERTAIN": ("Envio sem confirmação", "Confira o histórico da conexão de origem. Não reenvie."),
    "PARTIAL": ("Farmax: atualização parcial", "Confira os itens e a situação da entrega no Farmax e no Velide."),
    "MAPPING_MISSING": ("Vincular entregador", "Abra Configurar Entregadores na conexão de origem."),
    "CHECKOUT_PENDING": ("Conferir pré-venda", "Retorno pendente. Confira a finalização no caixa do Farmax."),
}


def label(row):
    if row.get("reason"):
        return GUIDANCE[row["reason"]][0]
    if row.get("address_reason") == COVERAGE:
        return "Fora da área de entrega"
    return "Rever endereço"


def address(payload):
    return " · ".join(str(payload[key]) for key in ("address", "address2", "neighbourhood", "reference")
                      if payload.get(key))


def receipt(row, zone):
    raw = (row.get("source_receipt_raw") or json.loads(row.get("original_payload") or "{}").get("createdAt")
           or json.loads(row.get("evidence") or "{}").get("created"))
    try:
        instant = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if instant.tzinfo and zone:
            instant = instant.astimezone(pytz.timezone(zone))
        return instant.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return "Data não informada"


def explanation(row, native):
    state = row["case_state"]
    if row.get("reason"):
        reason = row["reason"]
        parts = list(GUIDANCE[reason])
        if reason == "DESTINATION" and state == "MATCHED":
            parts = ["Diferença de destino resolvida na última conferência. Nenhum endereço foi alterado pela integração."]
        if row.get("action") == "INTAKE":
            parts.append("Entrada pendente. A integração fará outra leitura antes de enviar.")
        if row.get("action") == "READ":
            parts.append("Aguardando a conferência da venda no Farmax.")
        episode = row.get("farmax_episode") or json.loads(row.get("evidence") or "{}").get("episode")
        if episode == "CONFLICT":
            parts.append("Histórico de criação da entrega em conflito. Confira com o suporte.")
        elif episode:
            parts.append("Registro de criação no Farmax: " + str(episode))
        if reason == "HISTORY":
            data = json.loads(row["evidence"])
            parts.append("Na leitura: " + {"R": "em rota", "V": "retorno registrado"}.get(data.get("status"), "saída registrada"))
            if data.get("departure"):
                parts.append("Saída: " + data["departure"])
            if data.get("arrival"):
                parts.append("Retorno: " + data["arrival"])
            if data.get("returned"):
                parts.append("Leitura posterior: retorno registrado" +
                             (" às " + data["return_time"] if data.get("return_time") else "."))
            if data.get("previous_scan"):
                previous = datetime.fromtimestamp(data["previous_scan"], timezone.utc)
                parts.append("Consulta anterior (UTC): " + previous.strftime("%d/%m/%Y %H:%M"))
            if state == "LINKED":
                parts.append("Vínculo confirmado posteriormente no Velide.")
            if state == "REDISCOVERED":
                parts.append("A venda voltou à fila de entrada. Confira o estado atual no painel.")
        if row.get("owner") == "unknown":
            parts.append("Conexão proprietária desconhecida. Confira as duas conexões.")
        if row.get("operation"):
            target = {"PENDING": "aguardando saída", "IN_TRANSIT": "em rota", "COMPLETED": "entregue",
                      "CANCELLED": "cancelada"}.get(row["operation"], "a confirmar")
            parts.append("Situação no Velide: " + target)
        if row.get("first_seen"):
            parts.append("Primeira observação (UTC): " + row["first_seen"])
        if row.get("projection_since"):
            first = datetime.fromtimestamp(row["projection_since"], timezone.utc)
            parts.append("Pendente desde (UTC): " + first.strftime("%d/%m/%Y %H:%M"))
        if row.get("observations", 0) > 1 and row.get("last_seen"):
            parts.append(f"Leituras: {row['observations']}. Última (UTC): {row['last_seen']}")
        return "\n\n".join(parts)
    if row["address_reason"] == COVERAGE:
        return "\n\n".join([label(row), "Destino enviado: " + address(json.loads(row["original_payload"])),
            "Processamento: " + str(row["job_id"] or row["original_job"]),
            "Confira o endereço, o ponto no mapa e a área de entrega do estabelecimento no Velide. "
            "Se o destino estiver correto e dentro da área, procure o suporte.",
            {"LINKED": "Entrega vinculada posteriormente no Velide.",
             "CONFLICT": "Confira o cancelamento e a origem com o suporte.",
             "REVIEWED": "Conferido sem enviar."}.get(state, "Sem reenvio automático. Não crie outra entrega sem conferir o histórico.")])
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
        self._known = set()
        self._new = set()
        self._notified = None
        self._started = time.time()
        self._notify = QTimer(self)
        self._notify.setSingleShot(True)
        self._notify.timeout.connect(self.notify)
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
        self.scan = QLabel()
        self.scan.setWordWrap(True)
        layout.addWidget(self.scan)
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
        # History-only discoveries have no order or dispatch signal.
        self._periodic = QTimer(self)
        self._periodic.timeout.connect(self.schedule)
        self._periodic.start(15000)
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
        self.store.submit("review_snapshot", self.history and self.dialog.isVisible(),
                          success=lambda value: self.loaded(*value), failure=self.failed)

    def loaded(self, rows, scan=None):
        self.busy = False
        self.review.setEnabled(True)
        self.correct.setEnabled(True)
        self.link.setEnabled(True)
        self.rows = rows
        scan = scan or {}
        if self._notified is None:
            self._notified = set(map(tuple, json.loads(scan.get("notices", "[]"))))
        current = {(row["internal_id"], row.get("reason") or row["address_reason"], row.get("version")) for row in rows
                   if not self.resolved(row) and row["case_state"] != "PROCESSING"}
        if self.scan_status(scan):
            current.add(("", "OVERDUE", None))
        if self._notified - current:
            self._notified.intersection_update(current)
            self.save_notices()
        self._new.intersection_update(current)
        self._new.update(current - self._known - self._notified)
        self._known = current
        if self._new and not self._notify.isActive():
            self._notify.start(3000)
        suffix = " · Consulta atrasada" if ("", "OVERDUE", None) in current else ""
        self.pending.setText("Pendências ({})".format(sum(not self.resolved(row) for row in rows)) + suffix)
        if self.dialog.isVisible():
            self.populate()

    def scan_status(self, scan):
        def local(value):
            instant = datetime.fromtimestamp(value, timezone.utc)
            if self.zone:
                instant = instant.astimezone(pytz.timezone(self.zone))
            return instant.strftime("%d/%m %H:%M")

        last = scan.get("last_success")
        overdue = self.dispatcher._running and time.time() - max(last or 0, self._started) > GAP_SECONDS
        text = "Última consulta ao Farmax: " + local(last) if last else "Aguardando consulta ao Farmax."
        if scan.get("gap_end"):
            text += "\nIntervalo sem consulta confirmada: " + local(scan["gap_start"]) + " a " + local(scan["gap_end"])
        if overdue:
            text += "\nConsulta atrasada. Confira a conexão com o Farmax."
        self.scan.setText(text)
        return overdue

    def save_notices(self):
        if not self.dispatcher._rollout_paused and not getattr(self.store, "_rollout_sealed", False):
            self.store.submit("save_notices", list(self._notified))

    def notify(self):
        tray = getattr(self.parent().window(), "tray_icon", None)
        if self._new and tray and tray.has_tray_access() and not self.dispatcher._rollout_paused:
            owner = "Velide" if self.native else "Velide Legado"
            count = len({key for key, _, _ in self._new if key})
            text = "Consulta atrasada. " if ("", "OVERDUE", None) in self._new else ""
            if count:
                text += "1 pedido para conferir. " if count == 1 else f"{count} pedidos para conferir. "
            tray.showMessage(owner + " · Farmax", text + "Abra Pendências nesta conexão.")
            self._notified.update(self._new)
            self.save_notices()
        else:
            self._known.difference_update(self._new)
        self._new.clear()

    @staticmethod
    def resolved(row):
        return row["case_state"] in ("LINKED", "REVIEWED", "REDISCOVERED", "MATCHED")

    def open(self, history):
        self.history = history
        self.dialog.setWindowTitle("Histórico de pendências" if history else "Pendências do Farmax")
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
            if selected and selected["internal_id"] == row["internal_id"] and label(selected) == label(row):
                index = i
            self.list.addItem(f"Pedido {row['internal_id']} · {label(row)} · {receipt(row, self.zone)} · {owner}")
        self.list.setCurrentRow(index if self.visible else -1)
        self.show_details()

    def show_details(self):
        row = self.selected()
        self.details.setPlainText(explanation(row, self.native) if row else "Nenhum pedido nesta lista.")
        self.review.setText("Reabrir pendência" if self.history else "Marcar como conferido, sem enviar")
        self.review.setVisible(bool(row and row["case_state"] in ("PENDING", "REVIEWED")))
        self.correct.setText("Corrigir no Velide" if self.native else "Reler endereço do Farmax")
        editable = row and not row.get("reason") and row["address_reason"] in ADDRESS_CODES
        self.correct.setVisible(bool(editable and row["case_state"] == "PENDING" and
                                      (not self.native or correction_link(self.native, row))))
        self.link.setVisible(bool(self.native and editable and row["case_state"] == "PENDING" and row["job_id"]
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
        if row and row["case_state"] in ("PENDING", "REVIEWED") and row.get("reason"):
            self.run("mark_review", row["internal_id"], row["reason"], row["version"], not self.history)
        elif row and row["case_state"] in ("PENDING", "REVIEWED"):
            self.run("review_address", row["internal_id"], row["version"], not self.history)

    def correct_address(self):
        row = self.selected()
        if not row or row.get("address_reason") not in ADDRESS_CODES:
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
