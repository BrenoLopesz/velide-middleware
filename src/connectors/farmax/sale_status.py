"""One interpretation of VENDAS for intake, cancellation and the item ledger."""

ACTIVE = frozenset({"S", "V", "P"})
KNOWN = ACTIVE | {"C", "D", "I"}


def item_status(status, concluded, sale_type):
    # SP_PREVENDAS(PDV) limits open sales to these types. P by itself is
    # insufficient: even a counter sale can have a P item. The caller must
    # independently establish an actual ENTREGAS row for delivery intake.
    if status == "P" and (concluded != "N" or sale_type not in ("V", "P", "R", "M")):
        return "UNKNOWN"
    return status if status in KNOWN else "UNKNOWN"
