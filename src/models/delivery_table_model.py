# models/delivery_table_model.py

from enum import Enum
import json
import time
from datetime import datetime
import pytz
from typing import Any, Dict, List, Optional
from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt
from PyQt5.QtGui import QColor, QBrush
from pydantic import BaseModel, Field

from api.native_lifecycle import delivery_evidence
from api.sqlite_manager import DeliveryStatus
from models.velide_delivery_models import Order
from utils.cds_messages import reference


class DeliveryIdNotFoundError(LookupError):
    """Exception raised when a delivery ID is not found in the model."""

    def __init__(self, delivery_id: str):
        self.delivery_id = delivery_id
        message = f"Entrega com ID '{self.delivery_id}' não encontrado."
        super().__init__(message)


class DeliveryRowStatus(Enum):
    WRITE_PENDING = "Farmax pendente"
    RETURN_PRESERVED = "Dados no Farmax"
    CHECKOUT = "Aguardando caixa"
    CHECK_PRESALE = "Conferir pré-venda"
    LINK_COURIER = "Vincular entregador"
    UNDEFINED = "Sem informação"
    ACKNOWLEDGE = "Recebido aqui"
    SENDING = "Enviando..."
    PROCESSING = "Processando"
    ADDED = "No Velide"
    RETRY = "Nova tentativa"
    UNCONFIRMED = "Sem resposta"
    ADDRESS = "Rever endereço"
    COVERAGE = "Fora da área de entrega"
    REVIEW = "A conferir"
    RETRY_JOB = "Repetir no Velide"
    IN_PROGRESS = "Em Rota"
    MISSING = "Fora da lista"
    DELIVERED = "Entregue"
    INDETERMINATE = "Sem confirmação"
    RECONCILED_COMPLETED = "Entregue s/ hora"
    DELETING = "Cancelando…"
    ROUTE_WAIT = "Aguarda rota"
    CANCEL_REVIEW = "Rever cancel."
    WITHDRAWN = "Não enviado"
    REMOVED = "Removida"
    CANCELLED = "Cancelado"
    ERROR = "Erro"
    PARTIAL = "Farmax: parcial"
    UNSUPPORTED = "Só no Velide"


STATUS_DETAILS = {
    DeliveryRowStatus.DELETING: "Aguardando o Velide confirmar o cancelamento.",
    DeliveryRowStatus.ROUTE_WAIT: "Cancelado no Farmax. No Velide, aguarda sair da rota ativa.",
    DeliveryRowStatus.CANCEL_REVIEW: "Confira o cancelamento no Velide antes de continuar.",
    DeliveryRowStatus.WITHDRAWN: "Cancelado antes do envio ao Velide.",
    DeliveryRowStatus.REMOVED: "Entrega removida no Velide.",
    DeliveryRowStatus.RETRY: "Nova tentativa automática agendada. Aguarde.",
    DeliveryRowStatus.UNCONFIRMED: "Envio não confirmado. Confira no Velide antes de reenviar.",
    DeliveryRowStatus.ADDRESS: "Confira o endereço no sistema de origem e no Velide.",
    DeliveryRowStatus.COVERAGE: "Confira o destino e a área de entrega do estabelecimento em Pendências.",
    DeliveryRowStatus.REVIEW: "Confira os dados no Velide antes de tentar novamente.",
    DeliveryRowStatus.RETRY_JOB: "O Velide permite repetir o processamento deste pedido.",
    DeliveryRowStatus.PROCESSING: "Pedido recebido e em processamento no Velide.",
    DeliveryRowStatus.CHECK_PRESALE: "Confira a pré-venda no Farmax. Se não houver fechamento, acione o suporte. Não reenvie.",
    DeliveryRowStatus.CHECKOUT: "O retorno será registrado após a confirmação do caixa.",
    DeliveryRowStatus.WRITE_PENDING: "A atualização no Farmax ainda não foi confirmada.",
    DeliveryRowStatus.RETURN_PRESERVED: "Dados da entrega preservados no Farmax.",
    DeliveryRowStatus.LINK_COURIER: "Abra Configurar Entregadores nesta conexão. Não reenvie o pedido.",
    DeliveryRowStatus.UNDEFINED: "Não foi possível identificar a situação da entrega.",
    DeliveryRowStatus.MISSING: (
        "A entrega não aparece na lista ativa do Velide. "
        "Isso não confirma o cancelamento."
    ),
    DeliveryRowStatus.INDETERMINATE: (
        "A conferência não determinou se a entrega foi realizada."
    ),
    DeliveryRowStatus.RECONCILED_COMPLETED: (
        "Entrega confirmada depois, sem registro da hora de entrega."
    ),
    DeliveryRowStatus.PARTIAL: (
        "O Farmax representa apenas parte da situação da entrega no Velide."
    ),
    DeliveryRowStatus.UNSUPPORTED: (
        "O Farmax não tem um estado equivalente ao da entrega no Velide."
    ),
}


STATUS_COLORS: Dict[DeliveryRowStatus, Optional[QBrush]] = {
    DeliveryRowStatus.RETRY: QBrush(QColor(5, 129, 206)),
    DeliveryRowStatus.UNCONFIRMED: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.ADDRESS: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.COVERAGE: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.REVIEW: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.RETRY_JOB: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.CHECKOUT: QBrush(QColor(5, 129, 206)),
    DeliveryRowStatus.CHECK_PRESALE: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.WRITE_PENDING: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.RETURN_PRESERVED: QBrush(QColor(5, 129, 206)),
    DeliveryRowStatus.LINK_COURIER: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.UNDEFINED: None,
    DeliveryRowStatus.ACKNOWLEDGE: None,
    DeliveryRowStatus.SENDING: QBrush(QColor(0, 152, 210)),
    DeliveryRowStatus.PROCESSING: QBrush(QColor(0, 152, 210)),
    DeliveryRowStatus.ADDED: QBrush(QColor(74, 160, 53)),
    DeliveryRowStatus.IN_PROGRESS: QBrush(QColor(5, 129, 206)),
    DeliveryRowStatus.DELIVERED: QBrush(QColor(13, 84, 43)),
    DeliveryRowStatus.INDETERMINATE: QBrush(QColor(161, 161, 161)),
    DeliveryRowStatus.RECONCILED_COMPLETED: QBrush(QColor(13, 84, 43)),
    DeliveryRowStatus.MISSING: QBrush(QColor(161, 161, 161)),
    DeliveryRowStatus.ERROR: QBrush(QColor(231, 98, 104)),
    DeliveryRowStatus.DELETING: QBrush(QColor(233, 149, 33)),
    DeliveryRowStatus.ROUTE_WAIT: QBrush(QColor(5, 129, 206)),
    DeliveryRowStatus.CANCEL_REVIEW: QBrush(QColor(190, 99, 0)),
    DeliveryRowStatus.WITHDRAWN: None,
    DeliveryRowStatus.REMOVED: None,
    DeliveryRowStatus.CANCELLED: QBrush(QColor(211, 118, 0)),
    DeliveryRowStatus.PARTIAL: QBrush(QColor(211, 118, 0)),
    DeliveryRowStatus.UNSUPPORTED: QBrush(QColor(211, 118, 0)),
}

# This serves as the single source of truth for converting Backend -> UI.
DB_TO_UI_MAP: Dict[DeliveryStatus, DeliveryRowStatus] = {
    # Backend (SQLite)          # UI (Table Row)
    DeliveryStatus.PENDING: DeliveryRowStatus.SENDING,
    DeliveryStatus.SENDING: DeliveryRowStatus.SENDING,
    DeliveryStatus.ADDED: DeliveryRowStatus.ADDED,
    DeliveryStatus.IN_PROGRESS: DeliveryRowStatus.IN_PROGRESS,
    # Terminal States (Mapped for completeness/live updates)
    DeliveryStatus.DELIVERED: DeliveryRowStatus.DELIVERED,
    DeliveryStatus.INDETERMINATE: DeliveryRowStatus.INDETERMINATE,
    DeliveryStatus.RECONCILED_COMPLETED: DeliveryRowStatus.RECONCILED_COMPLETED,
    DeliveryStatus.CANCELLED: DeliveryRowStatus.CANCELLED,
    DeliveryStatus.REMOVED: DeliveryRowStatus.REMOVED,
    DeliveryStatus.MISSING: DeliveryRowStatus.MISSING,
    DeliveryStatus.FAILED: DeliveryRowStatus.ERROR,
}


def map_db_status_to_ui(db_status: DeliveryStatus) -> DeliveryRowStatus:
    """Safe retrieval wrapper with a fallback."""
    return DB_TO_UI_MAP.get(db_status, DeliveryRowStatus.UNDEFINED)


def scoped_effect_status(sale, remote, effect, warning_minutes):
    """Show the Velide outcome alongside the first outstanding ERP operation."""
    if effect.get("kind") in ("CORRECTION_REVIEW", "PARTIAL"):
        status = (DeliveryRowStatus.PARTIAL if effect["kind"] == "PARTIAL" else DeliveryRowStatus.REVIEW)
        return status, f"Pedido {sale} · Velide: {remote.value}. Farmax: {effect['reason']}"
    operation = {"COMPLETE_DELIVERY": "retorno", "START_ROUTE": "saída"}.get(
        effect["operation"], "atualização")
    if effect["occurred_at"]:
        recorded = datetime.fromisoformat(effect["occurred_at"].replace("Z", "+00:00"))
        operation += recorded.strftime(" das %H:%M")
    status = DeliveryRowStatus.WRITE_PENDING
    details = f"Pedido {sale} · Velide: {remote.value}. Farmax: {operation} pendente."
    if "since" in effect:
        minutes = max(0, int((time.time() - effect["since"]) // 60))
        details += f" Espera: {minutes} min."
        if effect["state"] == "inflight":
            details += " Aguardando verificação do recibo. Último motivo: " + effect["reason"]
        else:
            details += " " + effect["reason"]
            if effect["kind"] == "CHECKOUT_PENDING":
                status = (DeliveryRowStatus.CHECK_PRESALE if minutes >= warning_minutes
                          else DeliveryRowStatus.CHECKOUT)
    return status, details


def checkout_minutes(row):
    return max(0, int((time.time() - row["projection_since"]) // 60))


def projection_details(row):
    if row.get("cancellation") in ("REQUESTED", "CONFLICT"):
        return STATUS_DETAILS.get(sync_row_status(row))
    if row.get("dispatch_reason") and not (row.get("external_id") or row.get("job_id")):
        return row["dispatch_reason"]
    if row.get("projection_blocker") == "RETURN_RECORDED":
        return row.get("projection_reason")
    if row.get("projection_blocker") in ("HEADER", "ITEMS", "DETAILS", "CLOCKS"):
        return " ".join(filter(None, (row.get("projection_reason"), "Confira Pendências. A leitura será repetida.")))
    if row.get("submission") == "RETRY" and row.get("cancellation") == "NONE":
        return "Há uma nova tentativa automática agendada. Aguarde."
    facts = json.loads(row.get("effect_authority") or "{}").get("facts", {})
    remote = json.loads(row.get("remote_state") or "{}") or facts
    outcome = row.get("projection_outcome")
    if remote and ("|CDS|" in row.get("scope", "") or row.get("internal_id", "").startswith("cds-")):
        # A feed invalidation may set projection_outcome=PENDING even on CDS.
        # There is no Farmax write to wait for on this connector.
        if row.get("source_review") or not remote.get("found"):
            return None
        status = sync_row_status(row)
        label = reference(receipt=row.get("source_receipt_raw"))
        if status in (DeliveryRowStatus.INDETERMINATE, DeliveryRowStatus.RECONCILED_COMPLETED):
            return f"Não reenvie. {label}: confira o resultado da conferência no Velide."
        if status == DeliveryRowStatus.REVIEW:
            return f"Não reenvie. {label}: confira o histórico da entrega no Velide."
        return None
    if outcome == "ADMINISTRATIVE":
        return "Conferência no Velide sem baixa automática no Farmax. Confira a venda no Farmax."
    if outcome == "PENDING" and row.get("remote_state"):
        evidence = delivery_evidence(remote)
        if evidence.error or evidence.administrative:
            return "Sem confirmação da rota no Velide. Confira a venda no Farmax antes de prosseguir."
    if outcome == "RETURN_PRESERVED":
        message = ("Aguardando finalização da rota no Velide." if remote.get("deliveryStatus") == "IN_TRANSIT"
                   else "Dados mantidos até a próxima alteração da rota no Velide.")
        return "\n".join(filter(None, (message, row.get("projection_reason"))))
    if outcome == "UNSUPPORTED":
        action = "removida" if remote.get("deleted") else "cancelada"
        return f"Entrega {action} no Velide. Essa alteração não cancela a venda no Farmax."
    if outcome == "PARTIAL":
        if remote.get("heldAt"):
            return "Saída em espera no Velide. O Farmax não mostra esse bloqueio. Confira antes de despachar."
        status = {"IN_TRANSIT": "Em rota", "COMPLETED": "Entregue", "PENDING": "Aguardando saída"}
        return (status.get(remote.get("deliveryStatus"), "Situação atualizada") +
                " no Velide. O Farmax manteve a situação de itens da venda. Confira os itens no Farmax.")
    if row.get("projection_blocker") == "CHECKOUT_PENDING":
        completed = (facts.get("execution") or {}).get("completedAt")
        when = ""
        if completed and row.get("source_timezone"):
            instant = datetime.fromisoformat(completed.replace("Z", "+00:00"))
            if instant.tzinfo:
                when = instant.astimezone(pytz.timezone(row["source_timezone"])).strftime(" às %H:%M")
        return (f"Entregue no Velide{when}. Pré-venda {row['internal_id']} aberta no Farmax. "
                f"Retorno pendente há {checkout_minutes(row)} min.")
    if row.get("projection_blocker") == "MAPPING_MISSING":
        if facts.get("deliveryStatus") == "COMPLETED":
            return "Entregue no Velide. Saída e retorno sem confirmação no Farmax."
        return "Em rota no Velide. Saída pendente no Farmax."
    if row.get("projection_outcome") == "PENDING" and facts.get("deliveryStatus") == "COMPLETED":
        return "Entregue no Velide. Retorno sem confirmação no Farmax."
    if outcome == "MATCHED":
        return "Situação da entrega conferida no Farmax."
    if outcome == "CONFLICT":
        return "Confira a venda no Farmax com o suporte antes de continuar."
    if outcome == "PENDING":
        return "Aguardando confirmação da atualização no Farmax."
    return None


def sync_row_status(row) -> DeliveryRowStatus:
    if row.get("cancellation") == "CONFLICT":
        return DeliveryRowStatus.CANCEL_REVIEW
    if row.get("source_review"):
        return DeliveryRowStatus.REVIEW
    if row.get("projection_blocker") == "RETURN_RECORDED" and row.get("cancellation") == "NONE":
        return DeliveryRowStatus.RETURN_PRESERVED
    if row.get("cancellation") == "REQUESTED":
        state = json.loads(row.get("remote_state") or "{}")
        if (state.get("code") == "CANCELLATION_DEFERRED" or
                "aguardando a entrega sair da rota ativa" in (row.get("last_error") or "").lower()):
            return DeliveryRowStatus.ROUTE_WAIT
        return DeliveryRowStatus.DELETING
    remote = json.loads(row.get("remote_state") or "{}")
    if row.get("cancellation") in (None, "NONE"):
        if not (row.get("external_id") or row.get("job_id")):
            dispatch = row.get("dispatch_state")
            if dispatch == "RECONCILE":
                return DeliveryRowStatus.UNCONFIRMED
            if dispatch == "HISTORY":
                return DeliveryRowStatus.WITHDRAWN
            if dispatch == "WAIT_READ" or (row.get("dispatch_reason") and row.get("submission") in ("QUEUED", "ACCEPTED")):
                return DeliveryRowStatus.RETRY
        submission = row.get("submission")
        error = row.get("last_error") or ""
        try:
            saved = json.loads(error)
        except (TypeError, ValueError):
            saved = {}
        code = remote.get("code") or (saved.get("code") if isinstance(saved, dict) else None) or error
        if submission == "RETRY":
            if code in ("INVALID_RESPONSE", "TRANSPORT_ERROR", "TIMEOUT", "RESPONSE_LOST"):
                return DeliveryRowStatus.UNCONFIRMED
            return DeliveryRowStatus.RETRY
        if submission == "UNKNOWN":
            return DeliveryRowStatus.UNCONFIRMED
        if submission == "NEEDS_REVIEW":
            from api.address_cases import ADDRESS_CODES, COVERAGE, rejection
            if code == COVERAGE and rejection(row) == COVERAGE:
                return DeliveryRowStatus.COVERAGE
            if isinstance(code, str) and code in ADDRESS_CODES:
                return DeliveryRowStatus.ADDRESS
            if row.get("job_id") and not row.get("external_id") and remote.get("retryable") is True:
                return DeliveryRowStatus.RETRY_JOB
            return DeliveryRowStatus.REVIEW
        if error and submission != "SUBMITTING":
            return DeliveryRowStatus.REVIEW
    if row.get("projection_outcome") in ("PARTIAL", "UNSUPPORTED", "RETURN_PRESERVED"):
        return DeliveryRowStatus[row["projection_outcome"]]
    if row.get("cancellation") == "ACKNOWLEDGED":
        if (row.get("submission") == "QUEUED" and row.get("attempts") == 0
                and not any(row.get(key) for key in ("external_id", "job_id", "request"))):
            return DeliveryRowStatus.WITHDRAWN
        if remote.get("deleted"):
            return DeliveryRowStatus.REMOVED
        return DeliveryRowStatus.CANCELLED
    # The snapshot survives restart and feed invalidation independently
    # of any connector-specific projection.
    evidence = delivery_evidence(remote)
    if evidence.error:
        return DeliveryRowStatus.REVIEW
    if evidence.administrative and evidence.status is not None:
        return map_db_status_to_ui(evidence.status)
    if row.get("projection_blocker") == "MAPPING_MISSING":
        return DeliveryRowStatus.LINK_COURIER
    if row.get("projection_blocker") == "CHECKOUT_PENDING":
        return (DeliveryRowStatus.CHECK_PRESALE if checkout_minutes(row) >= row.get("checkout_warning_minutes", 30)
                else DeliveryRowStatus.CHECKOUT)
    facts = json.loads(row.get("effect_authority") or "{}").get("facts", {})
    physical_target = facts.get("deliveryStatus")
    if not physical_target and "|Farmax|" in row.get("scope", ""):
        physical_target = remote.get("deliveryStatus")
    if row.get("projection_outcome") == "PENDING" and physical_target in ("IN_TRANSIT", "COMPLETED"):
        return DeliveryRowStatus.WRITE_PENDING
    if row.get("submission") == "QUEUED":
        return DeliveryRowStatus.ACKNOWLEDGE
    if row.get("submission") == "SUBMITTING":
        return DeliveryRowStatus.SENDING
    if row.get("submission") == "ACCEPTED":
        return DeliveryRowStatus.PROCESSING
    fallback = DeliveryRowStatus.ADDED if row.get("external_id") else DeliveryRowStatus.ACKNOWLEDGE
    if remote:
        return map_db_status_to_ui(evidence.status) if evidence.status else fallback
    # Legacy projections store only the route facts.
    return {"IN_TRANSIT": DeliveryRowStatus.IN_PROGRESS, "COMPLETED": DeliveryRowStatus.DELIVERED,
            "CANCELLED": DeliveryRowStatus.CANCELLED}.get(facts.get("deliveryStatus"), fallback)


class DeliveryRowModel(BaseModel):
    id: str = Field(..., description="Unique ID related to this delivery.")
    status: DeliveryRowStatus = Field(
        default=DeliveryRowStatus.UNDEFINED, description="Delivery status."
    )
    order: Order = Field(..., description="Original order details.")

    def get_formatted_created_at(self) -> str:
        instant = self.order.created_at
        if instant.tzinfo is not None and self.order.display_timezone:
            instant = instant.astimezone(pytz.timezone(self.order.display_timezone))
        return instant.strftime("%d/%m %H:%M:%S")


class DeliveryTableModel(QAbstractTableModel):
    """
    A model to hold delivery data for the QTableView.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._headers = ["Criado em", "Status", "Endereço"]
        self._data: List[DeliveryRowModel] = []
        self._id_map: Dict[str, int] = {}  # For fast lookups

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._data)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self._headers)

    def _font_data(self, index) -> Optional[QBrush]:
        row = index.row()
        col = index.column()

        if col != 1:
            return None

        item = self._data[row]
        status = item.status

        return STATUS_COLORS[status]

    def data(self, index, role=Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None
        if role == Qt.UserRole:
            return self._data[index.row()].id
        if role == Qt.ToolTipRole:
            item = self._data[index.row()]
            details = (STATUS_DETAILS.get(item.status), item.order.sync_details)
            return "\n".join(filter(None, details)) or None

        if role == Qt.ForegroundRole:
            return self._font_data(index)

        if role != Qt.DisplayRole:
            return None

        row = index.row()
        col = index.column()
        item = self._data[row]

        if col == 0:
            return item.get_formatted_created_at()
        elif col == 1:
            return item.status.value
        elif col == 2:
            return item.order.address

        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole) -> Any:
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self._headers[section]
        return None

    def add_delivery_acknowledge(self, id: str, order_data: Order) -> None:
        """Adds a new delivery to the model with 'Reconhecido' status."""
        row_position = self.rowCount()
        self.beginInsertRows(QModelIndex(), row_position, row_position)

        new_entry = DeliveryRowModel(
            id=id,
            order=order_data,
            status=DeliveryRowStatus.ACKNOWLEDGE,
        )

        self._data.append(new_entry)
        self._id_map[new_entry.id] = row_position

        self.endInsertRows()

    def remove_delivery(self, id: str) -> None:
        position = self._id_map.get(id)
        if position is None:
            return
        self.beginRemoveRows(QModelIndex(), position, position)
        del self._data[position]
        del self._id_map[id]
        for i in range(position, len(self._data)):
            self._id_map[self._data[i].id] = i
        self.endRemoveRows()

    def update_delivery(
        self, id: str, order: Order, new_status: DeliveryRowStatus
    ) -> None:
        """
        Finds a delivery by its ID and updates its status and order data.

        Raises:
            DeliveryIdNotFoundError: If the provided ID does not exist in the model.
        """
        if id not in self._id_map:
            raise DeliveryIdNotFoundError(delivery_id=id)

        row_index = self._id_map[id]

        # Modify the object IN-PLACE. This actually works.
        self._data[row_index].status = new_status
        self._data[row_index].order = order

        # Emit signal to tell the view what actually changed
        start_index = self.index(row_index, 0)
        end_index = self.index(row_index, self.columnCount() - 1)
        self.dataChanged.emit(start_index, end_index)
