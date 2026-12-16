"""One interpretation of VENDAS for intake, cancellation and the item ledger."""

# SP_PREVENDAS(PDV) selects unfinished, non-cancelled V/P/R/M sales.
# The delivery workflow also emits E, confirmed only for an open type V.
# Neither code proves delivery: intake still needs a unique pending ENTREGAS.
PRESALE_TYPES = {"P": ("V", "P", "R", "M"), "E": ("V",)}
ACTIVE = frozenset({"S", "V", *PRESALE_TYPES})
KNOWN = ACTIVE | {"C", "D", "I"}


def item_status(status, concluded, sale_type):
    if status in PRESALE_TYPES and (concluded != "N" or sale_type not in PRESALE_TYPES[status]):
        return "UNKNOWN"
    return status if status in KNOWN else "UNKNOWN"
