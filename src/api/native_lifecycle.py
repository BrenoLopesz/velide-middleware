"""Interpret the native delivery snapshot before deciding any ERP work."""
from typing import NamedTuple, Optional

from api.sqlite_manager import DeliveryStatus


class DeliveryEvidence(NamedTuple):
    status: Optional[DeliveryStatus] = None
    error: Optional[str] = None

    @property
    def administrative(self):
        return self.status in (DeliveryStatus.INDETERMINATE, DeliveryStatus.RECONCILED_COMPLETED)


def delivery_evidence(state) -> DeliveryEvidence:
    status, code = state.get("deliveryStatus"), state.get("code")
    route = state.get("execution")
    if state.get("deleted") or status == "CANCELLED":
        return DeliveryEvidence(DeliveryStatus.CANCELLED)
    if code == "RECONCILED_OUTCOME":
        declared = {"INDETERMINATE": DeliveryStatus.INDETERMINATE,
                    "COMPLETED": DeliveryStatus.RECONCILED_COMPLETED}.get(status)
        if (declared and state.get("found") and state.get("deliveryId") and state.get("revision") is not None
                and state.get("importStatus") in (None, "COMPLETED")
                and route is None and not state.get("error") and not state.get("retryable")
                and state.get("cancellation") in ("NONE", "SUPERSEDED")
                and not state.get("cancelledAt") and not state.get("heldAt") and not state.get("retainedOutcome")):
            return DeliveryEvidence(declared)
        return DeliveryEvidence(error="Resultado da conferência inconsistente. Confira a entrega no Velide.")
    if (code == "UNRESOLVED_HISTORY" or status == "INDETERMINATE"
            or (state.get("importStatus") == "COMPLETED" and not state.get("deliveryId")
                and not state.get("retainedOutcome"))
            or (state.get("deliveryId") and status not in ("PENDING", "IN_TRANSIT", "COMPLETED"))):
        return DeliveryEvidence(error="Histórico insuficiente para confirmar a situação da entrega no Velide.")
    if status == "PENDING":
        return DeliveryEvidence(DeliveryStatus.ADDED)
    if status not in ("IN_TRANSIT", "COMPLETED"):
        return DeliveryEvidence()  # Import or retained receipt without a delivery.
    if (not state.get("deliveryId") or not isinstance(route, dict) or not route.get("id")
            or not route.get("startedAt") or not route.get("courierId")):
        return DeliveryEvidence(error="Authoritative route/courier/time is missing")
    route_statuses = ("COMPLETED",) if status == "COMPLETED" else ("IN_PROGRESS", "PAUSED")
    if (route.get("abortedAt") or (route.get("status") and route["status"] not in route_statuses)
            or (status == "IN_TRANSIT" and route.get("completedAt"))):
        return DeliveryEvidence(error="A situação da entrega diverge da rota no Velide.")
    if status == "COMPLETED":
        if not route.get("completedAt"):
            return DeliveryEvidence(error="Authoritative completion time is missing")
        return DeliveryEvidence(DeliveryStatus.DELIVERED)
    return DeliveryEvidence(DeliveryStatus.IN_PROGRESS)
