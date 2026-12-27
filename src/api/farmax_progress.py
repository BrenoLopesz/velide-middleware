"""Correlate full item snapshots without adding percentages across polling cycles."""
from connectors.farmax.identity import normalize_farmax_id
from connectors.farmax.sale_status import KNOWN, item_status

_FIELDS = {
    "branch_id": "filial", "sale_id": "número da venda", "customer_id": "cliente",
    "sale_date": "data da venda", "delivery_date": "data da entrega",
    "address": "endereço", "sale_time": "horário da venda",
}


def _mismatch(result, field):
    # A sale clock is required to establish the cancellation lifetime, but is
    # not a dispatch identity field. Never include the differing values here.
    action = ("Conferência do cancelamento pendente." if field in ("sale_time", "address")
              else "Atualização bloqueada. Confira o pedido no Farmax.")
    return dict(result, mismatch=field, reason=f"Farmax: divergência de {_FIELDS[field]}. {action}")


def ambiguous_positions(evidence, expected):
    """An unresolved item cannot be identified by product at a new ORDEM."""
    if not evidence.get("unknown_items") or not expected:
        return False
    retained = {tuple(key) for key in expected.get("item_keys", [])}
    current = {tuple(key) for key in evidence["source_context"].get("item_keys", [])}
    missing = retained - current
    new_products = {product for product, _ in current - retained}
    return any(item["status"] == "UNKNOWN" and tuple(item["key"][-2:]) in missing
               and item["key"][-2] in new_products for item in evidence["ledger"])


def _whole_presale(snapshot, status, concluded):
    items = snapshot.get("items") or []
    ledger = snapshot.get("ledger") or []
    return (snapshot.get("accepted") and snapshot.get("snapshot_complete") and bool(items)
            and len(items) == len(ledger) and all(entry["status"] == status for entry in ledger)
            and all(item.get("status") == status and item.get("concluded") == concluded
                    and item.get("sale_type") == "V" and item.get("delivery_exists") is True
                    and not item.get("delivery_deleted") for item in items))


def retained_presale_void(current, history):
    """The cashier's Del can leave ENTREGAS intact. I/S alone is ambiguous.

    History is newest first, bounded to the two preceding changed snapshots.
    RC7–9 can already have recorded the final I/S as unresolved. Only cross
    that one identical state, never search backwards for a convenient E.
    """
    if not _whole_presale(current, "I", "S") or not all(
            item.get("pending_delivery") is True for item in current["items"]):
        return False
    if not history or history[0].get("source_context") != current["source_context"]:
        return False
    prior = history[0]
    if prior.get("decision") == "UNRESOLVED":
        if (len(history) < 2 or not _whole_presale(prior, "I", "S")
                or prior["ledger"] != current["ledger"]
                or any("pending_delivery" in item for item in prior["items"])):
            return False
        prior = history[1]
    return (prior.get("decision") == "ACTIVE" and _whole_presale(prior, "E", "N")
            and prior.get("source_context") == current["source_context"]
            and [entry["key"] for entry in prior["ledger"]] == [entry["key"] for entry in current["ledger"]]
            and all(item.get("pending_delivery", True) is True for item in prior["items"]))


def correlate_progress(internal, expected, previous, progress, adopted=False):
    previous = previous or {}
    result = dict(progress, accepted=False)
    contexts = [item.get("source_context") for item in progress.get("items", [])]
    if not progress.get("snapshot_complete") or not contexts or not contexts[0] or any(value != contexts[0] for value in contexts):
        reason = {
            "CLOCKS": "Horários diferentes entre itens. Conferência do cancelamento pendente.",
            "DETAILS": "Confira endereço e referência dos itens. Conferência do cancelamento pendente.",
        }.get(progress.get("read_issue"), "A leitura dos itens está incompleta. Uma nova consulta será feita.")
        return dict(result, mismatch="incomplete", reason=reason)
    context = contexts[0]
    if normalize_farmax_id(context.get("sale_id", internal)) != internal:
        return _mismatch(result, "sale_id")
    original = previous.get("source_context") or expected
    if not original and not adopted:
        return dict(result, mismatch="unlinked", reason="Não foi possível relacionar a venda ao pedido original. Confira o pedido no Farmax.")
    if original:
        for field in _FIELDS:
            # Deletion removes the delivery date, not the retained sale identity.
            if field == "delivery_date" and context.get(field) is None:
                continue
            baseline = original
            if (field == "delivery_date" and original.get(field) is None
                    and expected and expected.get(field)):
                # An absent ENTREGAS row left no date in the last item snapshot.
                # A restored header must match the retained, dated receipt.
                baseline = expected
            if field in baseline and baseline[field] != context.get(field):
                return _mismatch(result, field)
    ledger = {tuple(item["key"]): item["status"] for item in previous.get("ledger", [])}
    if not ledger and original:
        for item in original.get("item_keys", []):
            ledger[(context["branch_id"], internal) + tuple(item)] = "UNKNOWN"
    current = {}
    for item in progress["items"]:
        key = tuple(normalize_farmax_id(item[field]) for field in ("branch_id", "id", "item_id", "item_order"))
        if key[:2] != (context["branch_id"], internal):
            return dict(result, mismatch="items", reason="Os itens pertencem a outra venda ou filial. Confira o pedido no Farmax.")
        current[key] = item_status((item.get("status") or "").strip().upper(),
                                   item.get("concluded"), item.get("sale_type"))
    # A disappeared cancelled row remains evidence. Disappearance of an active
    # or never-observed row is NOT evidence of cancellation.
    for key in ledger:
        if key not in current and ledger[key] != "C":
            ledger[key] = "UNKNOWN"
    ledger.update(current)
    cancelled = sum(status == "C" for status in ledger.values())
    unknown = sum(status not in KNOWN for status in ledger.values())
    result.update(accepted=True, source_context=context,
                  ledger=[{"key": list(key), "status": ledger[key]} for key in sorted(ledger)],
                  total_items=len(ledger), cancelled_items=cancelled, unknown_items=unknown,
                  percentage=100.0 * cancelled / len(ledger) if ledger else None)
    if unknown:
        result.update(decision="UNRESOLVED", reason="Alguns itens ainda não foram confirmados. Uma nova consulta será feita.")
    elif ledger and cancelled == len(ledger):
        result.update(decision="CANCEL", reason="Todos os itens estão cancelados no Farmax.")
    return result
