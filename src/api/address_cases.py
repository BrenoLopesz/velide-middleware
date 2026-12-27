"""Address exceptions are a separate journal, not new source receipts."""
import json
from urllib.parse import urlencode

from connectors.farmax.identity import normalize_farmax_id


COVERAGE = "OUT_OF_DELIVERY_AREA"
ADDRESS_CODES = {
    "INVALID_ADDRESS": "O Velide não localizou o endereço.",
    "AMBIGUOUS_ADDRESS": "Há mais de um endereço possível.",
    "ADDRESS_INVALID_FORMAT": "O formato do endereço é inválido.",
    "ADDRESS_NUMBER_REQUIRED": "Falta o número do endereço.",
    "ADDRESS_MULTIPLE_DESTINATIONS": "Há mais de um destino no endereço.",
    "ADDRESS_NOT_IDENTIFIED": "O Velide não localizou o endereço.",
    "ADDRESS_AMBIGUOUS": "Há mais de um endereço possível.",
    "ADDRESS_TOO_BROAD": "O endereço precisa de mais detalhes.",
}


def rejection(row):
    if row.get("submission") != "NEEDS_REVIEW" or row.get("external_id"):
        return None
    remote = json.loads(row.get("remote_state") or "{}")
    if row.get("job_id"):
        code = remote.get("code") if remote.get("importStatus") == "FAILED" else None
        if (code == COVERAGE and remote.get("found") is True and not remote.get("deliveryId")
                and remote.get("jobId") == row["job_id"] and "|Farmax|" in row.get("scope", "")):
            return COVERAGE
    else:
        try:
            error = json.loads(row.get("last_error") or "{}")
        except ValueError:
            return None
        code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code in ADDRESS_CODES else None


def event(conn, row, action, evidence=None):
    conn.execute("""INSERT INTO SyncAddressEvents(scope,internal_id,action,attempts,job_id,evidence)
        VALUES(?,?,?,?,?,?)""", (row["scope"], row["internal_id"], action, row["attempts"],
                                  row["job_id"], evidence))


def observe(conn, row):
    """Called inside the same transaction as the refusal, including offline recovery."""
    code = rejection(row)
    if not code or not row["payload"] or "|Farmax" not in row["scope"]:
        return
    created = conn.execute("""INSERT OR IGNORE INTO SyncAddressCases
        (scope,internal_id,original_payload,original_request,original_job,reason,failed_attempt,failed_job)
        VALUES(?,?,?,?,?,?,?,?)""", (row["scope"], row["internal_id"], row["payload"], row["request"],
                                     row["job_id"], code, row["attempts"], row["job_id"]))
    if created.rowcount:
        event(conn, row, "REJECTED", code)
    else:
        changed = conn.execute("""UPDATE SyncAddressCases SET reason=?,reviewed=0,version=version+1,
            failed_attempt=?,failed_job=? WHERE scope=? AND internal_id=?
            AND (failed_attempt<>? OR failed_job IS NOT ? OR reason<>?)""",
            (code, row["attempts"], row["job_id"], row["scope"], row["internal_id"],
             row["attempts"], row["job_id"], code))
        if changed.rowcount:
            event(conn, row, "REJECTED", code)


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS SyncAddressCases (
        scope TEXT NOT NULL, internal_id TEXT NOT NULL, original_payload TEXT NOT NULL,
        original_request TEXT, original_job TEXT, reason TEXT NOT NULL, failed_attempt INTEGER NOT NULL,
        failed_job TEXT, reviewed INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1,
        corrected_payload TEXT, corrected_request TEXT, PRIMARY KEY(scope,internal_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS SyncAddressEvents (
        sequence INTEGER PRIMARY KEY, scope TEXT NOT NULL, internal_id TEXT NOT NULL, action TEXT NOT NULL,
        attempts INTEGER NOT NULL, job_id TEXT, evidence TEXT, occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS address_case_linked AFTER UPDATE OF external_id ON SyncOrders
        WHEN OLD.external_id IS NULL AND NEW.external_id IS NOT NULL AND EXISTS (
          SELECT 1 FROM SyncAddressCases WHERE scope=NEW.scope AND internal_id=NEW.internal_id)
        BEGIN
          INSERT INTO SyncAddressEvents(scope,internal_id,action,attempts,job_id,evidence)
            VALUES(NEW.scope,NEW.internal_id,'LINKED',NEW.attempts,NEW.job_id,NEW.external_id);
        END""")
    # Older installations can already have a definitively rejected, hidden receipt.
    cursor = conn.execute("SELECT * FROM SyncOrders WHERE submission='NEEDS_REVIEW'")
    names = [column[0] for column in cursor.description]
    for values in cursor:
        observe(conn, dict(zip(names, values)))


def classify(row):
    if (row["source_review"] or row["cancellation"] == "CONFLICT" or row["authority_conflict_revision"]
            or (row["mapped_delivery"] and row["mapped_delivery"] != row["external_id"])):
        return "CONFLICT"
    if row["external_id"]:
        return "LINKED"
    if row["cancellation"] != "NONE":
        return "CONFLICT"
    if rejection(row):
        return "REVIEWED" if row["reviewed"] else "PENDING"
    if row["submission"] in ("QUEUED", "SUBMITTING", "ACCEPTED", "RETRY"):
        return "PROCESSING"
    return "UNCERTAIN"


def cases(journal, conn, internal=None, *, include_history=True):
    sql = """SELECT o.*, c.version, c.reviewed, c.original_payload, c.original_job,
        c.corrected_payload, c.reason AS address_reason, m.external_delivery_id AS mapped_delivery
        FROM SyncAddressCases c JOIN SyncOrders o USING(scope,internal_id)
        LEFT JOIN DeliveryMapping m ON m.internal_delivery_id=c.internal_id WHERE c.scope=?"""
    if internal is not None:
        sql += " AND c.internal_id=?"
    if not include_history and not journal._farmax_holds:
        # Skip archived links on background refresh. Conflicts still need the
        # full classification, including the current local mapping.
        sql += """ AND (o.external_id IS NULL OR o.source_review IS NOT NULL
            OR o.cancellation='CONFLICT' OR o.authority_conflict_revision IS NOT NULL
            OR m.external_delivery_id<>o.external_id)"""
    rows = journal._rows(conn, sql + " ORDER BY c.rowid DESC", () if internal is None else (internal,))
    rows = journal._owned_rows(rows)
    for row in rows:
        row["case_state"] = classify(row)
        if row["internal_id"] in journal._farmax_holds:
            row["case_state"] = "CONFLICT"
    return rows


def checked(journal, conn, internal, version, expected):
    rows = cases(journal, conn, internal)
    if (not rows or rows[0]["version"] != version or rows[0]["case_state"] != expected
            or not journal._executable(internal)):
        raise ValueError("A situação do pedido mudou. Confira as pendências novamente.")
    return rows[0]


def active_sale(row, repository):
    """Both correction paths must still refer to the original active Farmax sale."""
    from connectors.farmax.farmax_mapper import FarmaxMapper
    internal = row["internal_id"]
    if row.get("farmax_episode"):
        delivery, status = repository.dispatch_snapshot(internal)
        if status != "S":
            raise ValueError("O histórico da entrega mudou. Confira a venda no Farmax.")
        repository.compare_episode(row["farmax_episode"], delivery.episode)
    else:
        deliveries = repository.fetch_deliveries_by_id((int(internal),), pending_only=True)
        if len(deliveries) != 1:
            raise ValueError("Não foi possível confirmar a venda ativa no Farmax.")
        delivery = deliveries[0]
    order = FarmaxMapper.to_order(delivery)
    original = json.loads(row["original_payload"])
    before = original.get("source_context") or {}
    after = order.source_context or {}
    fields = ("branch_id", "customer_id", "sale_date", "sale_time", "delivery_date", "item_keys")
    if (normalize_farmax_id(order.internal_id) != internal or after.get("sale_id") != internal
            or before.get("sale_id", internal) != internal
            or any(not before.get(field) or before[field] != after.get(field) for field in fields)):
        raise ValueError("A venda, os itens ou a filial mudaram. Confira com o suporte.")
    return original, order


def edited_payload(row, repository):
    """Never qualify a changed sale as an address edit."""
    if (not row["scope"].endswith("|Farmax") or len(row["scope"].split("|")) != 2
            or row["job_id"] or not rejection(row)):
        raise ValueError("Confira o pedido na conexão de origem.")
    original, order = active_sale(row, repository)
    previous = json.loads(row["corrected_payload"] or row["original_payload"])
    if previous["address"].strip() == order.address.strip():
        raise ValueError("Corrija o endereço no Farmax antes de fazer outra leitura.")
    after = order.source_context
    if original["source_context"].get("presale_observed"):
        after = dict(after, presale_observed=True)
    return dict(original, address=order.address, reference=order.reference,
                neighbourhood=order.neighbourhood, source_context=after)


def queue_correction(journal, conn, internal, version, payload):
    from models.velide_delivery_models import AddDeliveryVariables
    row = checked(journal, conn, internal, version, "PENDING")
    request = json.loads(row["request"] or "{}")
    if request.get("idempotencyKey") != internal or request.get("timestamp") is None:
        raise ValueError("Não foi possível confirmar o envio original. Peça ajuda ao suporte.")
    # Use the original server key even after a lost reply. Only address fields
    # change; timestamp, source, customer and the first request remain intact.
    request.update(address=payload["address"], reference=payload.get("reference"))
    if request.get("neighbourhood") is not None:
        request["neighbourhood"] = payload.get("neighbourhood")
    frozen = AddDeliveryVariables.model_validate(request).model_dump_json(by_alias=True)
    conn.execute("""UPDATE SyncAddressCases SET corrected_payload=?,corrected_request=?,version=version+1
        WHERE scope=? AND internal_id=?""", (json.dumps(payload), frozen, journal.scope, internal))
    progress = json.loads(row["farmax_progress"] or "{}")
    if progress:
        progress["source_context"] = payload["source_context"]
    conn.execute("""UPDATE SyncOrders SET submission='QUEUED',retry_at=0,add_attempts=0,last_error=NULL,
        dispatch_state='CORRECTION',dispatch_reason=NULL,
        source_context=?,farmax_progress=? WHERE scope=? AND internal_id=?""",
        (json.dumps(payload["source_context"]), json.dumps(progress) if progress else None, journal.scope, internal))
    event(conn, row, "REREAD", frozen)


def for_dispatch(conn, row):
    correction = conn.execute("""SELECT corrected_payload,corrected_request FROM SyncAddressCases
        WHERE scope=? AND internal_id=? AND corrected_request IS NOT NULL""",
        (row["scope"], row["internal_id"])).fetchone()
    if correction:
        row["payload"], row["request"] = correction
    return row


def correction_link(native, row):
    if (not native or row.get("address_reason") == COVERAGE or not row["original_job"] or row["case_state"] != "PENDING"
            or row["scope"].split("|")[2:] != [native.merchant_id, native.connection_id]):
        return None
    # The web failure list deliberately excludes replacement jobs.
    return native.correction_web_url + "/?" + urlencode({
        "merchant": native.merchant_id, "correctImport": row["original_job"]})
