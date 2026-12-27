"""Local review records. A review never grants permission to dispatch or write."""
import json
import time

GAP_SECONDS = 120
READ_WAIT = ("HEADER", "ITEMS", "CLOCKS", "DETAILS")
BLOCKERS = """source_review IS NOT NULL OR cancellation='CONFLICT'
    OR projection_blocker IS NOT NULL OR projection_outcome='PARTIAL' OR dispatch_state='RECONCILE'
    OR (dispatch_state='WAIT_READ' AND dispatch_reason IS NOT NULL)"""


def recoverable_writer_hold(review):
    """Only the three errors from the old writer, never an intake/ownership hold."""
    message = review.get("message") or ""
    prefix = "Falha ao executar 'observe' no Farmax: "
    if message.startswith(prefix):
        message = message[len(prefix):]
    return (review.get("kind") == "SOURCE_CONFLICT" and review.get("effect_sequence")
            and message in ("Conflicting item address/reference/time values",
                            "Source identity changed since intake: address",
                            "Nenhuma entrega encontrada para esta venda no Farmax."))


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS SyncFarmaxReviews(
        scope TEXT NOT NULL, internal_id TEXT NOT NULL, reason TEXT NOT NULL,
        evidence TEXT NOT NULL, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, observations INTEGER NOT NULL DEFAULT 1,
        reviewed INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(scope,internal_id,reason))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS SyncFarmaxScans(
        scope TEXT PRIMARY KEY, last_success REAL, gap_start REAL, gap_end REAL,
        notices TEXT NOT NULL DEFAULT '[]')""")
    conn.execute("""CREATE INDEX IF NOT EXISTS farmax_open_reviews
        ON SyncFarmaxReviews(scope) WHERE reviewed=0""")
    # Keep dashboard refreshes independent of the completed-order archive.
    fields = {row[1] for row in conn.execute("PRAGMA table_info(SyncOrders)")}
    if "farmax_reverify" not in fields:
        conn.execute("ALTER TABLE SyncOrders ADD COLUMN farmax_reverify INTEGER NOT NULL DEFAULT 0")
    if {"source_review", "projection_outcome"} <= fields:
        conn.execute("CREATE INDEX IF NOT EXISTS farmax_review_orders ON SyncOrders(scope,internal_id) WHERE "
                     + BLOCKERS)
        conn.execute("""CREATE INDEX IF NOT EXISTS farmax_linked_holds ON SyncOrders(scope,internal_id)
            WHERE source_review IS NOT NULL AND external_id IS NOT NULL""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='SyncSource'").fetchone():
        conn.execute("""CREATE INDEX IF NOT EXISTS farmax_read_problems ON SyncSource(scope,source_id)
            WHERE resolved=0 AND last_error IS NOT NULL""")
    # Older late discoveries may have only a decision and a resolved source.
    for scope, internal, evidence, stamp in conn.execute("""SELECT scope,internal_id,evidence,observed_at
            FROM SyncFarmaxDecisions WHERE decision='HISTORY' ORDER BY sequence"""):
        status = json.loads(evidence).get("status")
        if status not in ("R", "V"):
            continue
        conn.execute("""INSERT OR IGNORE INTO SyncFarmaxReviews
            (scope,internal_id,reason,evidence,first_seen,last_seen) VALUES(?,?,'HISTORY',?,?,?)""",
            (scope, internal, json.dumps({"status": status}), stamp, stamp))


def record(conn, scope, internal, reason, **evidence):
    value = json.dumps(evidence, sort_keys=True, default=str)
    old = conn.execute("""SELECT evidence FROM SyncFarmaxReviews
        WHERE scope=? AND internal_id=? AND reason=?""", (scope, internal, reason)).fetchone()
    if old and old[0] == value:
        conn.execute("""UPDATE SyncFarmaxReviews SET observations=observations+1,last_seen=CURRENT_TIMESTAMP
            WHERE scope=? AND internal_id=? AND reason=?""", (scope, internal, reason))
        return False
    conn.execute("""INSERT INTO SyncFarmaxReviews(scope,internal_id,reason,evidence) VALUES(?,?,?,?)
        ON CONFLICT(scope,internal_id,reason) DO UPDATE SET evidence=excluded.evidence,
        last_seen=CURRENT_TIMESTAMP,observations=observations+1,version=version+1,reviewed=0""",
        (scope, internal, reason, value))
    return True


def scanned(conn, scope):
    now = time.time()
    conn.execute("""INSERT INTO SyncFarmaxScans(scope,last_success) VALUES(?,?)
        ON CONFLICT(scope) DO UPDATE SET
        gap_start=CASE WHEN excluded.last_success-last_success>? THEN last_success ELSE gap_start END,
        gap_end=CASE WHEN excluded.last_success-last_success>? THEN excluded.last_success ELSE gap_end END,
        last_success=excluded.last_success""", (scope, now, GAP_SECONDS, GAP_SECONDS))


def destination(conn, scope, internal, payload):
    target = payload["_destination_change"]
    structured = bool(payload.get("_current_destination"))
    if target:
        return record(conn, scope, internal, "DESTINATION",
                      episode=payload.get("farmax_episode"), target=target, structured=structured)
    # A server without street and number cannot confirm that a previously
    # observed remote discrepancy was corrected.
    prior = conn.execute("""SELECT evidence FROM SyncFarmaxReviews
        WHERE scope=? AND internal_id=? AND reason='DESTINATION'""", (scope, internal)).fetchone()
    if prior:
        evidence = json.loads(prior[0])
        if not evidence.get("matched") and (structured or not evidence.get("structured")):
            evidence["matched"] = True
            conn.execute("""UPDATE SyncFarmaxReviews SET reviewed=1,version=version+1,
                evidence=?,last_seen=CURRENT_TIMESTAMP WHERE scope=? AND internal_id=? AND reason='DESTINATION'""",
                (json.dumps(evidence), scope, internal))
    return False


def history(conn, scope, internal, status, **details):
    scan = conn.execute("SELECT last_success FROM SyncFarmaxScans WHERE scope=?", (scope,)).fetchone()
    if scan and scan[0] and time.time() - scan[0] > GAP_SECONDS:
        details["previous_scan"] = scan[0]
    # Keep the first observation intact across overlapping log and scan windows.
    prior = conn.execute("""SELECT evidence FROM SyncFarmaxReviews WHERE scope=? AND internal_id=?
            AND reason='HISTORY'""", (scope, internal)).fetchone()
    if prior:
        previous = json.loads(prior[0])
        if not details.get("episode") or details["episode"] == previous.get("episode"):
            # Preserve discovery clocks and any review action. A later read
            # can supply evidence of return without creating a second task.
            if previous.get("status") == "R" and status == "V" and not previous.get("returned"):
                previous.update(returned=True, return_time=details.get("arrival"))
                conn.execute("""UPDATE SyncFarmaxReviews SET evidence=?,last_seen=CURRENT_TIMESTAMP,
                    observations=observations+1 WHERE scope=? AND internal_id=? AND reason='HISTORY'""",
                    (json.dumps(previous, default=str), scope, internal))
            return False
    return record(conn, scope, internal, "HISTORY", status=status, **details)


def source_reason(review):
    key = review.get("mismatch")
    message = review.get("message") or ""
    changes = {field.split(".")[-1] for field in review.get("changes", [])}
    if "histórico de criação" in message or "episode" in changes:
        return "EPISODE"
    for field, reason in (("branch_id", "BRANCH"), ("customer_id", "CUSTOMER"),
                          ("sale_date", "DATE"), ("delivery_date", "DATE"), ("item_keys", "ITEMS")):
        if field in changes:
            return reason
    if key in ("sale_date", "delivery_date") or "sale date" in message or "_date" in message:
        return "DATE"
    if "branch" in message or "filiais" in message or key == "branch_id":
        return "BRANCH"
    if "customer" in message or key == "customer_id":
        return "CUSTOMER"
    if "Nenhuma entrega encontrada" in message:
        return "HEADER"
    if "Horários diferentes" in message:
        return "CLOCKS"
    if "address/reference/time" in message or "referência diferente" in message:
        return "DETAILS"
    if "address" in message or "destino mudou" in message or "address" in changes:
        return "ADDRESS"
    return "IDENTITY"


def read_problem(evidence):
    if evidence.get("mismatch") in ("customer_id", "branch_id", "sale_date", "delivery_date", "sale_id"):
        return source_reason(evidence)
    items = evidence.get("items", [])
    if items and all(item.get("delivery_exists") is False for item in items):
        return "REMOVED" if all(item.get("delivery_deleted") for item in items) else "HEADER"
    if evidence.get("read_issue") in READ_WAIT:
        return evidence["read_issue"]
    if evidence.get("unknown_items") or evidence.get("mismatch") == "incomplete":
        return "ITEMS"
    return None


def require_proof(conn, scope, internal):
    # A new remote generation supersedes queued work, never observed absence.
    conn.execute("""UPDATE SyncOrders SET farmax_reverify=1
        WHERE scope=? AND internal_id=? AND farmax_reverify=0""", (scope, internal))


def visible_owner(journal, internal):
    if not journal.ownership:
        return journal.profile
    registry = journal.ownership.registry
    owner = registry.owner(internal)
    if (owner or registry.selected()) != journal.ownership.name:
        return None
    return owner or "unknown"


def cases(journal, conn, include_history=True):
    rows = []
    pending_reads = {}
    query = """SELECT r.*,o.source_receipt_raw,o.external_id,o.job_id,o.dispatch_state,
            o.cancellation,o.source_review,o.submission,o.projection_blocker,o.remote_state FROM SyncFarmaxReviews r
            LEFT JOIN SyncOrders o USING(scope,internal_id) WHERE r.scope=?"""
    if not include_history:
        query += " AND r.reviewed=0"
    saved = journal._rows(conn, query + " ORDER BY r.rowid DESC")
    intake = journal._rows(conn, """SELECT scope,substr(source_id,8) AS internal_id,last_error,attempts
        FROM SyncSource WHERE scope=? AND source_id LIKE 'farmax:%' AND resolved=0 AND last_error IS NOT NULL
        AND last_error<>'Os detalhes do pedido ainda não foram confirmados.'""")
    for row in intake:
        row.update(reason=source_reason({"message": row["last_error"]}), case_state="BLOCKED",
                   action="INTAKE", observations=row["attempts"])
    if journal.ownership and (saved or intake):
        selected, owners = journal.ownership.registry.review_owners([r["internal_id"] for r in saved + intake])
        for row in saved + intake:
            owner = owners.get(row["internal_id"])
            row["owner"] = (owner or "unknown") if (owner or selected) == journal.profile else None
    else:
        for row in saved + intake:
            row["owner"] = journal.profile
    for row in saved:
        if not row["owner"]:
            continue
        row["case_state"] = "REVIEWED" if row["reviewed"] else "PENDING"
        if row["reason"] == "DESTINATION" and json.loads(row["evidence"]).get("matched"):
            row["case_state"] = "MATCHED"
        if row["reason"] == "READ":
            if row["cancellation"] != "NONE" or row["source_review"]:
                continue
            row.update(reason=json.loads(row["evidence"])["issue"], case_state="BLOCKED", action="READ")
            if row["projection_blocker"] in READ_WAIT:
                pending_reads[row["internal_id"]] = row
                continue
        if row["reason"] == "HISTORY" and row["submission"] and row["dispatch_state"] != "HISTORY":
            row["case_state"] = "LINKED" if row["external_id"] else "REDISCOVERED"
        row["operation"] = json.loads(row["remote_state"] or "{}").get("deliveryStatus")
        rows.append(row)
    rows.extend(row for row in intake if row["owner"])
    # These are live blockers backed by existing receipts. They disappear only
    # when their own authority or source checks succeed.
    blocked = journal._rows(conn, """SELECT internal_id,scope,source_review,cancellation,source_receipt_raw,
        projection_blocker,projection_outcome,projection_since,remote_state,dispatch_state,dispatch_reason,
        external_id,job_id,effect_authority,farmax_episode
        FROM SyncOrders WHERE scope=? AND (""" + BLOCKERS + ")")
    for row in journal._owned_rows(blocked):
        if row["cancellation"] == "CONFLICT":
            reason = "CANCELLATION"
        elif row["source_review"]:
            reason = source_reason(json.loads(row["source_review"]))
            row["first_seen"], row["last_seen"], row["observations"] = conn.execute("""
                SELECT MIN(observed_at),MAX(observed_at),COUNT(*) FROM SyncFarmaxDecisions
                WHERE scope=? AND internal_id=? AND decision='SOURCE_REVIEW'""",
                (journal.scope, row["internal_id"])).fetchone()
        elif row["dispatch_state"] == "RECONCILE":
            reason = "UNCERTAIN"
        elif row["dispatch_state"] == "WAIT_READ":
            reason = source_reason({"message": row["dispatch_reason"]})
            row["action"] = "INTAKE"
        elif row["projection_outcome"] == "PARTIAL":
            reason = "PARTIAL"
        else:
            reason = row["projection_blocker"]
            if reason not in ("MAPPING_MISSING", "CHECKOUT_PENDING") + READ_WAIT:
                continue
            prior = pending_reads.pop(row["internal_id"], None)
            if prior and (reason == prior["reason"] or (reason == "HEADER" and prior["reason"] == "REMOVED")):
                # A failed projection can confirm absence without being able
                # to tell whether a deletion event was also observed.
                reason = prior["reason"]
                for key in ("first_seen", "last_seen", "observations"):
                    row[key] = prior[key]
            if reason == "CHECKOUT_PENDING" and time.time() - (row["projection_since"] or time.time()) < (
                    journal.checkout_warning_minutes * 60):
                continue
        remote = json.loads(row["remote_state"] or "{}") or json.loads(row["effect_authority"] or "{}").get("facts", {})
        row.update(reason=reason, case_state="BLOCKED", owner=journal.profile,
                   operation=remote.get("deliveryStatus"))
        rows.append(row)
    rows.extend(pending_reads.values())
    return rows


def mark(journal, conn, internal, reason, version, reviewed):
    if reason not in ("HISTORY", "DESTINATION") or not visible_owner(journal, internal):
        raise ValueError("Confira a conexão de origem.")
    if reason == "DESTINATION":
        prior = conn.execute("""SELECT evidence FROM SyncFarmaxReviews
            WHERE scope=? AND internal_id=? AND reason=?""", (journal.scope, internal, reason)).fetchone()
        if prior and json.loads(prior[0]).get("matched"):
            raise ValueError("Os destinos já conferem.")
    result = conn.execute("""UPDATE SyncFarmaxReviews SET reviewed=?,version=version+1
        WHERE scope=? AND internal_id=? AND reason=? AND version=? AND reviewed<>?
        AND (reason<>'HISTORY' OR NOT EXISTS (SELECT 1 FROM SyncOrders o
            WHERE o.scope=SyncFarmaxReviews.scope AND o.internal_id=SyncFarmaxReviews.internal_id
            AND o.dispatch_state IS NOT 'HISTORY'))""",
        (reviewed, journal.scope, internal, reason, version, reviewed))
    if not result.rowcount:
        raise ValueError("A pendência mudou. Confira a lista novamente.")
