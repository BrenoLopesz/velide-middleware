"""Farmax ADD boundary. ERP read, local commit and HTTP are distinct operations."""
import json
import logging
import time
from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from api import address_cases
from api.source_payload import comparable_payload, receipt_changes
from connectors.farmax.errors import FarmaxEvidenceError
from connectors.farmax.farmax_mapper import FarmaxMapper
from connectors.farmax.identity import normalize_farmax_id
from utils.sync_timing import timing, trace_scope


RECONCILE = "Envio anterior sem confirmação. Confira o histórico na conexão de origem. Não reenvie."
HISTORY = "Saída ou retorno já registrado no Farmax. Sem novo envio."
WAITING = ("WAIT_CHECKOUT", "WAIT_CLOCK", "WAIT_READ")
UNSENT = (*WAITING, "RESERVED", "STAGED", "OBSERVED", "HISTORY", "REVIEW")
MAX_READ_AGE_SECONDS = 5


def decision(conn, scope, internal, state, **details):
    conn.execute("""INSERT INTO SyncFarmaxDecisions(scope,internal_id,decision,evidence)
        VALUES(?,?,?,?)""", (scope, internal, state, json.dumps(details, ensure_ascii=False, default=str)))
    logging.getLogger(__name__).info("Farmax dispatch sale=%s decision=%s attempt=%s utc=%s",
        internal, state, details.get("attempt"), datetime.now(timezone.utc).isoformat(),
        extra={"diagnostic_only": True})


def never_sent(row):
    if row["external_id"] or row["job_id"]:
        return False
    if row["dispatch_state"] in UNSENT:
        return True
    return (not row["dispatch_state"] and row["submission"] == "QUEUED"
            and not row["attempts"] and not row["add_attempts"] and not row["request"])


def recovery_matches(row, state):
    """A scoped number alone must not attach a different sale after a lost reply."""
    if row["external_id"] or row["job_id"] or not row["payload"]:
        return True  # Existing mappings/jobs have their own lifecycle, including address replacement.
    if not row["farmax_episode"] or row["source_review"]:
        return False
    source, request = state.get("source"), state.get("request")
    if not isinstance(source, dict) or not isinstance(request, dict):
        return False
    original = json.loads(row["payload"])
    frozen = json.loads(row["request"] or "{}").get("input", {})
    if (any(request.get(key) != frozen[key] for key in ("rawReference", "rawNeighbourhood", "rawComplemento")
            if key in frozen) or any(source.get(key) != frozen["integration"][key]
            for key in ("customerName", "customerContact") if key in frozen.get("integration", {}))):
        return False
    try:
        timestamp = datetime.fromisoformat(request["createdAtIntent"].replace("Z", "+00:00"))
        created = datetime.fromisoformat(original["createdAt"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return False
    return (source.get("connectionId") == row["scope"].split("|")[-1]
            and source.get("externalOrderId") == row["internal_id"]
            and source.get("sourceContext") == original.get("source_context")
            and request.get("rawAddress") == original.get("address")
            and created == timestamp and timestamp.tzinfo is not None)


def park(conn, row, state, reason, **details):
    """No new cancellation, synthetic remote completion or retry authorization."""
    conn.execute("""UPDATE SyncOrders SET dispatch_state=?,dispatch_reason=?,last_error=?,
        submission=CASE WHEN ?='HISTORY' THEN 'TERMINAL' ELSE 'NEEDS_REVIEW' END,
        cancellation=CASE WHEN cancellation='REQUESTED' THEN 'CONFLICT' ELSE cancellation END
        WHERE scope=? AND internal_id=?""",
        (state, reason, reason, state, row["scope"], row["internal_id"]))
    decision(conn, row["scope"], row["internal_id"], state, attempt=row["attempts"], reason=reason, **details)


class FarmaxDispatch:
    def __init__(self, journal, repository, config):
        self.journal = journal
        self.repository = repository
        self.config = config

    def reserve(self, conn, row):
        """An old reservation/frozen request has no reliable 'not sent' proof."""
        if row["cancellation"] != "NONE":
            park(conn, row, "RECONCILE", RECONCILE)
            return False
        if row["external_id"] or row["job_id"]:
            conn.execute("""UPDATE SyncOrders SET submission=CASE WHEN external_id IS NULL
                THEN 'ACCEPTED' ELSE 'IMPORTED' END WHERE scope=? AND internal_id=?""",
                (row["scope"], row["internal_id"]))
            return False
        if (row["dispatch_state"] not in (None, "CORRECTION", *WAITING)
                or not (never_sent(row) or row["dispatch_state"] == "CORRECTION")):
            park(conn, row, "RECONCILE", RECONCILE)
            return False
        if self.historical(conn, row["internal_id"]):
            park(conn, row, "HISTORY", HISTORY)
            return False
        conn.execute("""UPDATE SyncOrders SET dispatch_state='RESERVED',dispatch_reason=NULL,
            submission='SUBMITTING',attempts=attempts+1 WHERE scope=? AND internal_id=?""",
            (row["scope"], row["internal_id"]))
        row.update(dispatch_state="RESERVED", attempts=row["attempts"] + 1, submission="SUBMITTING")
        decision(conn, row["scope"], row["internal_id"], "RESERVED", attempt=row["attempts"])
        return True

    def historical(self, conn, internal):
        ownership = self.journal.ownership
        return bool((ownership and ownership.registry.historical(internal)) or conn.execute(
            "SELECT 1 FROM SyncFarmaxDecisions WHERE scope=? AND internal_id=? AND decision='HISTORY' LIMIT 1",
            (self.journal.scope, internal)).fetchone())

    def evaluate(self, row):
        internal = row["internal_id"]
        if not row["farmax_episode"]:
            return "REVIEW", "Criação da entrega não comprovada no histórico do Farmax.", {}
        try:
            source, status, unfinished = self.repository.dispatch_snapshot(internal)
            order = FarmaxMapper.to_order(source)
            observed = order.model_dump(mode="json", by_alias=True)
            observed["internal_id"] = normalize_farmax_id(order.internal_id)
            zone = self.journal.source_timezone
            before = comparable_payload(json.loads(row["payload"]), zone)
            after = comparable_payload(observed, zone)
            changes = receipt_changes(before, after, internal, row["farmax_episode"], source.episode)
        except FarmaxEvidenceError as error:
            return "REVIEW", str(error), {}
        except (ValidationError, KeyError, TypeError, ValueError):
            return "REVIEW", "Dados incompletos ou inválidos na releitura do Farmax.", {}
        except SQLAlchemyError:
            return "WAIT_READ", "Não foi possível reler o Farmax. Aguardando nova consulta.", {}
        if changes:
            return "REVIEW", "A venda mudou no Farmax. Confira os dados antes de continuar.", {
                "changes": changes, "observed_payload": after, "episode": source.episode}
        if status in ("R", "V"):
            return "HISTORY", HISTORY, {"status": status}
        if status != "S":
            return "REVIEW", "Situação da entrega não confirmada no Farmax.", {}
        if unfinished and not self.config.allow_presale_dispatch:
            return "WAIT_CHECKOUT", "Aguardando a finalização da venda no caixa antes do envio.", {}
        created = datetime.fromisoformat(before["createdAt"]).timestamp()
        ahead = created - time.time()
        if ahead > self.config.future_wait_seconds:
            return "REVIEW", "Horário futuro fora do limite. Confira o relógio e a data da venda.", {"ahead": ahead}
        if ahead > 0:
            return "WAIT_CLOCK", "Aguardando o horário de criação informado pelo Farmax.", {"until": created}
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
                    or current["dispatch_state"] != ("STAGED" if staged else "RESERVED")
                    or current["source_review"] or current["external_id"] or current["job_id"]
                    or current["payload"] != row["payload"] or current["request"] != row["request"]
                    or current["farmax_episode"] != row["farmax_episode"]
                    or not journal._executable(internal) or not ready()):
                return False
            if self.historical(conn, internal):
                state, reason, facts = "HISTORY", HISTORY, {}
            elif db.get_delivery_by_internal_id(internal) or conn.execute(
                    "SELECT 1 FROM SyncDirtyOrders WHERE scope=? AND internal_id=?", (journal.scope, internal)).fetchone():
                state, reason, facts = "RECONCILE", RECONCILE, {}
            elif state == "ELIGIBLE" and time.monotonic() - started > MAX_READ_AGE_SECONDS:
                state, reason = "WAIT_READ", "Leitura desatualizada. Aguardando nova consulta ao Farmax."
            if self.config.dispatch_mode == "observe":
                park(conn, row, "OBSERVED", "Modo de observação. Sem envio ao Velide.",
                     proposed=state, proposed_reason=reason, **facts)
            elif state in WAITING:
                retry = facts.get("until", time.time() + min(900, 30 * 2 ** min(row["attempts"] - 1, 5)))
                conn.execute("""UPDATE SyncOrders SET submission=?,dispatch_state=?,dispatch_reason=?,retry_at=?
                    WHERE scope=? AND internal_id=?""", ("ACCEPTED" if staged else "QUEUED",
                    "STAGED" if staged else state, reason, retry, journal.scope, internal))
                decision(conn, journal.scope, internal, state, attempt=row["attempts"], **facts)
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
        # A stalled FULL commit or an invalidated session must not turn a
        # stale snapshot into permission. Its intent remains uncertain.
        return authorized and ready() and time.monotonic() - started <= MAX_READ_AGE_SECONDS

    def staged_preflight(self, internal, frozen, ready):
        """The optional scoped history worker owns the POST after the durable handoff."""
        row = self.journal.get_order(internal)
        if not row or json.loads(row["request"] or "{}") != frozen or row["retry_at"] > time.time():
            return False
        if row["dispatch_state"] != "STAGED":
            if row["submission"] == "ACCEPTED" and not row["external_id"] and not row["job_id"]:
                with self.journal._db() as db:
                    conn = db._get_conn()
                    current = self.journal._rows(conn, """SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?
                        AND submission='ACCEPTED' AND external_id IS NULL AND job_id IS NULL
                        AND dispatch_state IS ? AND request=?""", (internal, row["dispatch_state"], row["request"]))
                    if current:
                        park(conn, current[0], "RECONCILE", RECONCILE)
            return False
        return self.preflight(row, ready, staged=True)
