"""CDS operator references are independent of the immutable transport key."""
import json
import ntpath
from datetime import datetime


def reference(filename=None, receipt=None):
    name = " ".join(ntpath.basename(filename or "").split())
    if len(name) > 26:
        name = name[:13] + "…" + name[-12:]
    try:
        clock = datetime.fromisoformat(str(receipt).replace("Z", "+00:00")).strftime("%d/%m %H:%M")
    except ValueError:
        clock = ""
    return " · ".join(filter(None, ("CDS", name, clock)))


def describe_hold(order, row, filename=None):
    review = row.get("source_review") or {}
    if isinstance(review, str):
        review = json.loads(review)
    label = reference(review.get("filename") or filename, row.get("source_receipt_raw") or order.created_at)
    if review.get("kind") == "CDS_UPGRADE_UNRESOLVED":
        reason = "envio antigo sem confirmação. Fale com o suporte."
    elif review.get("kind") == "SOURCE_CONFLICT":
        reason = "dados alterados. Confira no Velide para evitar duplicidade."
    else:
        reason = "envio sem confirmação. Confira no Velide."
    order.sync_details = f"Não reenvie. {label}: {reason}"
    order._cds_hold = True
    return order.sync_details
