"""Farmax ADD boundary. ERP read, local commit and HTTP are distinct operations."""
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from sqlalchemy.exc import SQLAlchemyError

from api import address_cases, farmax_reviews
from connectors.farmax.errors import FarmaxEvidenceError
from connectors.farmax.identity import normalize_farmax_id
from utils.sync_timing import correlation, timing, trace_scope


RECONCILE = "Envio anterior sem confirmação. Confira o histórico na conexão de origem. Não reenvie."
HISTORY = "Saída ou retorno já registrado no Farmax. Sem novo envio."
_staged = ContextVar("dispatch_decisions", default=None)


@contextmanager
def committed_decisions():
    """Only publish on a successful SQLite commit, including batched savepoints."""
    pending = []
    token = _staged.set(pending)
    try:
        yield pending
    finally:
        _staged.reset(token)
    for sequence, scope, internal, state, evidence, stamp in pending:
        details = json.loads(evidence)
        profile = "native" if len(scope.split("|")) == 4 else "legacy"
        refs = correlation(scope, internal)
        logging.getLogger(__name__).info(
            "Farmax committed profile=%s connection=%s ref=%s seq=%s decision=%s outcome=%s "
            "attempt=%s generation=%s operation=%s revision=%s age_ms=%s utc=%s",
            profile, refs["connection"], refs["ref"], sequence, state, details.get("outcome", state),
            details.get("attempt"), details.get("generation"), details.get("operation"),
            details.get("revision"), details.get("age_ms"), stamp,
            extra={"diagnostic_only": True})


def collect_decisions(conn, pending):
    if pending:
        # A rejected savepoint may have rolled back a staged event or reused
        # its rowid. Read the actual surviving rows under the same write lock.
        pending[:] = conn.execute("""SELECT sequence,scope,internal_id,decision,evidence,observed_at
            FROM SyncFarmaxDecisions WHERE sequence>=? ORDER BY sequence""", (pending[0],)).fetchall()


def decision(conn, scope, internal, state, **details):
    cursor = conn.execute("""INSERT INTO SyncFarmaxDecisions(scope,internal_id,decision,evidence)
        VALUES(?,?,?,?)""", (scope, internal, state, json.dumps(details, ensure_ascii=False, default=str)))
    pending = _staged.get()
    if pending is not None and not pending:
        pending.append(cursor.lastrowid)


def never_sent(row):
    if row["external_id"] or row["job_id"]:
        return False
    if row["dispatch_state"] in ("RESERVED", "STAGED", "WAIT_READ", "HISTORY", "NOT_SENT"):
        return not row["dispatch_started_at"]
    return (not row["dispatch_state"] and row["submission"] == "QUEUED"
            and not row["attempts"] and not row["add_attempts"] and not row["request"])


def recovery_matches(row, state, *, verify_link=False):
    """Reject contradictory identities, not optional or normalized remote fields."""
    if not row["payload"] or (not verify_link and (row["external_id"] or row["job_id"])):
        return True
    source = state.get("source") or {}
    if not isinstance(source, dict):
        return False
    if (source.get("connectionId") not in (None, row["scope"].split("|")[-1])
            or source.get("externalOrderId") not in (None, row["internal_id"])):
        return False
    local = json.loads(row["payload"]).get("source_context") or {}
    remote = source.get("sourceContext") or {}
    if not isinstance(local, dict) or not isinstance(remote, dict):
        return False

    def identity(context, key):
        value = context[key]
        if key == "item_keys":
            return sorted((normalize_farmax_id(product), normalize_farmax_id(position))
                          for product, position in value)
        if key in ("branch_id", "sale_id", "customer_id"):
            return normalize_farmax_id(value)
        return value

    fields = ("branch_id", "sale_id", "customer_id", "sale_date", "delivery_date", "item_keys")
    try:
        return all(identity(remote, key) == identity(local, key) for key in fields
                   if local.get(key) is not None and remote.get(key) is not None)
    except (TypeError, ValueError):
        return False


def park(conn, row, state, reason, **details):
    """No new cancellation, synthetic remote completion or retry authorization."""
    conn.execute("""UPDATE SyncOrders SET dispatch_state=?,dispatch_reason=?,last_error=?,
        submission=CASE WHEN ?='HISTORY' THEN 'TERMINAL' ELSE 'NEEDS_REVIEW' END,
        cancellation=CASE WHEN cancellation='REQUESTED' THEN 'CONFLICT' ELSE cancellation END
        WHERE scope=? AND internal_id=?""",
        (state, reason, reason, state, row["scope"], row["internal_id"]))
    if state == "HISTORY":
        farmax_reviews.history(conn, row["scope"], row["internal_id"], episode=row.get("farmax_episode"), **details)
    decision(conn, row["scope"], row["internal_id"], state, attempt=row["attempts"], reason=reason, **details)


class FarmaxDispatch:
    def __init__(self, journal, repository):
        self.journal = journal
        self.repository = repository

    def reserve(self, conn, row):
        """A reservation alone is resumable; retain possible prior transmission separately."""
        if row["cancellation"] != "NONE":
            park(conn, row, "RECONCILE", RECONCILE)
            return False
        if row["external_id"] or row["job_id"]:
            conn.execute("""UPDATE SyncOrders SET submission=CASE WHEN external_id IS NULL
                THEN 'ACCEPTED' ELSE 'IMPORTED' END WHERE scope=? AND internal_id=?""",
                (row["scope"], row["internal_id"]))
            return False
        # A legacy crash during HTTP is different from a reservation interrupted
        # before HTTP or a retry explicitly scheduled by the transport.
        if (self.journal.profile == "legacy" and row["submission"] == "SUBMITTING"
                and row["request"] and row["dispatch_state"] in (None, "TRANSMITTING")):
            park(conn, row, "RECONCILE", RECONCILE)
            return False
        # Older frozen retries have no timestamp. Keep their uncertain status
        # across another reservation, without inventing a transmission time.
        replay = row["request"] and not never_sent(row) and row["dispatch_state"] != "CORRECTION"
        state = "REPLAY" if replay else "RESERVED"
        conn.execute("""UPDATE SyncOrders SET dispatch_state=?,dispatch_reason=NULL,
            submission='SUBMITTING',attempts=attempts+1 WHERE scope=? AND internal_id=?""",
            (state, row["scope"], row["internal_id"]))
        row.update(dispatch_state=state, attempts=row["attempts"] + 1, submission="SUBMITTING")
        return True

    def evaluate(self, row):
        internal = row["internal_id"]
        try:
            source, status = self.repository.dispatch_snapshot(internal)
            original = json.loads(row["payload"])
            expected = original.get("source_context")
            self.repository.check_dispatch_identity(internal, source, expected, row["farmax_episode"])
            if status in ("R", "V"):
                return "HISTORY", HISTORY, {"status": status, "departure": source.route_start_time,
                                           "arrival": source.route_return_time}
            if source.address.strip() != original["address"].strip():
                return "WAIT_READ", "O destino mudou após a captura. Confira a entrega no Farmax.", {}
        except FarmaxEvidenceError as error:
            return "WAIT_READ", str(error), {}
        except (KeyError, TypeError, ValueError):
            return "WAIT_READ", "Dados incompletos na releitura. Aguardando nova consulta ao Farmax.", {}
        except SQLAlchemyError:
            return "WAIT_READ", "Não foi possível reler o Farmax. Aguardando nova consulta.", {}
        return "ELIGIBLE", None, {}

    def preflight(self, row, ready, *, staged=False):
        """Runs inside the sending worker, after any pool wait and immediately before ADD."""
        if not row["request"] or not ready():
            return False
        journal, internal = self.journal, row["internal_id"]
        started = time.monotonic()
        with trace_scope(dict(profile=journal.profile, sale=internal, attempt=row["attempts"])):
            state, reason, facts = self.evaluate(row)
            if journal.diagnostics:
                timing("farmax.preflight", started, proposed=state)
        authorized = False
        with journal._db() as db:
            conn = db._get_conn()
            rows = journal._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal,))
            if not rows:
                return False
            current = address_cases.for_dispatch(conn, rows[0])
            if (current["attempts"] != row["attempts"] or current["cancellation"] != "NONE"
                    or current["submission"] != ("ACCEPTED" if staged else "SUBMITTING")
                    or current["dispatch_state"] != row["dispatch_state"]
                    or (not staged and current["dispatch_state"] not in ("RESERVED", "REPLAY"))
                    or current["source_review"] or current["external_id"] or current["job_id"]
                    or current["payload"] != row["payload"] or current["request"] != row["request"]
                    or current["farmax_episode"] != row["farmax_episode"]
                    or not journal._executable(internal) or not ready()):
                return False
            if db.get_delivery_by_internal_id(internal) or (state == "HISTORY" and not never_sent(current)):
                state, reason, facts = "RECONCILE", RECONCILE, {}
            elif conn.execute("SELECT 1 FROM SyncDirtyOrders WHERE scope=? AND internal_id=?",
                              (journal.scope, internal)).fetchone():
                state, reason = "WAIT_READ", "Aguardando a consulta do pedido no Velide."
            if state == "WAIT_READ":
                retry = time.time() + min(900, 30 * 2 ** min(max(0, row["attempts"] - 1), 5))
                waiting = current["dispatch_state"] if staged or current["dispatch_state"] == "REPLAY" else state
                conn.execute("""UPDATE SyncOrders SET submission=?,dispatch_state=?,dispatch_reason=?,retry_at=?
                    WHERE scope=? AND internal_id=?""", ("ACCEPTED" if staged else "QUEUED",
                    waiting, reason, retry, journal.scope, internal))
            elif state != "ELIGIBLE":
                park(conn, row, state, reason, **facts)
            else:
                if not ready():
                    return False
                conn.execute("""UPDATE SyncOrders SET dispatch_state='TRANSMITTING',dispatch_reason=NULL,
                    dispatch_started_at=?,add_attempts=add_attempts+1 WHERE scope=? AND internal_id=?""",
                    (datetime.now(timezone.utc).isoformat(), journal.scope, internal))
                decision(conn, journal.scope, internal, "TRANSMITTING", attempt=row["attempts"])
                authorized = True
        if not authorized or ready():
            return authorized
        # Session changed while committing, before the caller could use the
        # permission. Undo only this reservation, never a concurrent result.
        with journal._db() as db:
            db._get_conn().execute("""UPDATE SyncOrders SET dispatch_state=?,dispatch_started_at=?,
                add_attempts=MAX(0,add_attempts-1) WHERE scope=? AND internal_id=? AND attempts=?
                AND dispatch_state='TRANSMITTING' AND external_id IS NULL AND job_id IS NULL""",
                (row["dispatch_state"], row["dispatch_started_at"], journal.scope, internal, row["attempts"]))
        return False

    def staged_preflight(self, internal, frozen, ready):
        """The optional scoped history worker owns the POST after the durable handoff."""
        row = self.journal.get_order(internal)
        if (not row or row["submission"] != "ACCEPTED" or row["cancellation"] != "NONE"
                or json.loads(row["request"] or "{}") != frozen or row["retry_at"] > time.time()):
            return False
        return self.preflight(row, ready, staged=True)
