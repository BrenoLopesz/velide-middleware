from api.sqlite_manager import DeliveryStatus as LocalStatus


def map_velide_status_to_local(
    velide_status: str, outcome_reconciliation_id=None, fulfilled_by_courier_id=None
) -> LocalStatus:
    """
    Translates Velide GraphQL Status strings to Local SQLite Enums.
    """
    # Normalize input (uppercase, stripped)
    v_status = velide_status.strip().upper()
    if outcome_reconciliation_id and v_status not in ("COMPLETED", "INDETERMINATE"):
        raise ValueError("Active/cancelled delivery has reconciliation provenance")
    if v_status == "INDETERMINATE" and not outcome_reconciliation_id:
        raise ValueError("Indeterminate outcome requires provenance")
    if fulfilled_by_courier_id and not (
        v_status == "COMPLETED" and outcome_reconciliation_id
    ):
        raise ValueError("Declared authorship requires reconciled completion")

    mapping = {
        "PENDING": LocalStatus.ADDED,  # Waiting for assignment
        "ROUTED": LocalStatus.IN_PROGRESS,  # Left the warehouse
        "IN_TRANSIT": LocalStatus.IN_PROGRESS,
        "INDETERMINATE": LocalStatus.INDETERMINATE,
        "COMPLETED": (
            LocalStatus.RECONCILED_COMPLETED
            if outcome_reconciliation_id else LocalStatus.DELIVERED
        ),
        "CANCELLED": LocalStatus.CANCELLED,  # Cancelled
        "FAILED": LocalStatus.FAILED,  # Delivery exception
    }

    if v_status not in mapping:
        raise ValueError("Unsupported delivery status: " + v_status)
    return mapping[v_status]
