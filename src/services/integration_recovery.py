"""Durable joint recovery. No Qt, ERP connections, or wall-clock inference.

Publication cursors are opaque. Only (archive installation, transaction frontier)
orders projections. Event/effect deduplication is independent of that ordering.
"""
import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from decimal import Decimal, InvalidOperation

from api.sqlite_manager import DeliveryStatus, SQLiteManager
from utils.velide_status_to_local import map_velide_status_to_local


class RecoveryBlocked(RuntimeError):
    pass


class MappingUnavailable(RecoveryBlocked):
    """Missing evidence specific to one delivery, independent of shared coverage."""


class CorrectionReviewRequired(MappingUnavailable):
    """An older consumer advanced past a correction without recording its disposition."""


class RecoveryDeferred(RecoveryBlocked):
    """No ERP transaction was committed. Retry this sale on a later pass."""

    def __init__(self, reason, kind="WAITING_FOR_SOURCE"):
        super().__init__(reason)
        self.kind = kind


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def internal_identity(value) -> str:
    try:
        number = Decimal(str(value))
        if number.is_finite() and number == number.to_integral_value():
            return str(int(number))
    except InvalidOperation:
        pass
    return str(value)


def sequence(value):
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]*", value):
        raise RecoveryBlocked("Archive sequence must be a canonical decimal string")
    return int(value)


def recorded_time(value):
    if not isinstance(value, str):
        raise RecoveryBlocked("Missing recorded physical time")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() is None:
        raise RecoveryBlocked("Physical time must include merchant timezone offset")
    return result


class RecoveryStore:
    """Uses the existing SQLite file; one file is bound to one source/branch/tenant."""

    def __init__(self, path, merchant_id, source, branch, merchant_timezone=None):
        if not all((merchant_id, source, branch)):
            raise RecoveryBlocked("Explicit merchant/source/branch binding required")
        self.path = path
        self.scope = [merchant_id, source, branch]
        self.merchant_timezone = merchant_timezone
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS IntegrationScope (
                    id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT NOT NULL,
                    installation TEXT, admin_cursor TEXT, frontier TEXT
                );
                CREATE TABLE IF NOT EXISTS IntegrationProjection (
                    delivery_id TEXT PRIMARY KEY, installation TEXT NOT NULL,
                    frontier TEXT NOT NULL, state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationExecution (
                    delivery_id TEXT PRIMARY KEY, cursor TEXT, proof TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationEvent (
                    installation TEXT NOT NULL, source_kind TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    delivery_id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(installation,source_kind,event_id,delivery_id)
                );
                CREATE TABLE IF NOT EXISTS IntegrationEffect (
                    effect_key TEXT PRIMARY KEY, delivery_id TEXT NOT NULL,
                    frontier TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    payload TEXT NOT NULL, state TEXT NOT NULL
                        CHECK(state IN ('pending','inflight','confirmed'))
                );
                CREATE TABLE IF NOT EXISTS IntegrationSuperseded (
                    effect_key TEXT PRIMARY KEY, correction TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationHistoryHold (
                    delivery_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS IntegrationFarmaxSource (
                    delivery_id TEXT PRIMARY KEY, source_context TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationEffectWait (
                    effect_key TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    reason TEXT NOT NULL, since REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationImportIntent (
                    internal_id TEXT PRIMARY KEY, variables TEXT NOT NULL,
                    response TEXT
                );
                CREATE TABLE IF NOT EXISTS IntegrationImportJob (
                    internal_id TEXT PRIMARY KEY, job_id TEXT UNIQUE,
                    status TEXT NOT NULL, error TEXT
                );
                CREATE TABLE IF NOT EXISTS IntegrationUpgrade (
                    migration_id TEXT PRIMARY KEY, manifest_hash TEXT NOT NULL,
                    manifest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationBaseline (
                    delivery_id TEXT PRIMARY KEY, installation TEXT NOT NULL,
                    frontier TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationLegacyEffectEvidence (
                    effect_key TEXT PRIMARY KEY, disposition TEXT NOT NULL,
                    evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS IntegrationLegacyImportOriginal (
                    internal_id TEXT NOT NULL, migration_id TEXT NOT NULL,
                    variables TEXT NOT NULL, response TEXT,
                    PRIMARY KEY(internal_id,migration_id)
                );
            """)
            db.execute(
                "INSERT OR IGNORE INTO IntegrationScope(id,scope) VALUES(1,?)",
                (canonical(self.scope),),
            )
            if db.execute("SELECT scope FROM IntegrationScope").fetchone()[0] != canonical(self.scope):
                raise RecoveryBlocked("SQLite file belongs to another integration scope")

    @contextmanager
    def connection(self):
        with SQLiteManager(self.path) as manager:
            yield manager._get_conn()

    @contextmanager
    def transaction(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def mappings(self):
        with self.transaction() as db:
            return db.execute(
                "SELECT external_delivery_id,internal_delivery_id FROM DeliveryMapping"
            ).fetchall()

    @staticmethod
    def mapped_delivery(db, internal_id):
        # Older SQLite files may retain "1.0". Preserve that stored identity and
        # its effect keys while preventing a normalized "1" from being reimported.
        matches = [row[0] for row in db.execute(
            "SELECT external_delivery_id,internal_delivery_id FROM DeliveryMapping"
        ) if internal_identity(row[1]) == internal_identity(internal_id)]
        if len(matches) > 1:
            raise RecoveryBlocked("Ambiguous legacy internal identity")
        return (matches[0],) if matches else None

    @staticmethod
    def import_identity(db, internal_id):
        """Resolve old numeric spellings without creating another import intent."""
        normalized = internal_identity(internal_id)
        matches = [row[0] for row in db.execute(
            "SELECT internal_id FROM IntegrationImportIntent"
        ) if internal_identity(row[0]) == normalized]
        if len(matches) > 1:
            raise RecoveryBlocked("Ambiguous legacy import identity")
        return matches[0] if matches else normalized

    def import_intent(self, internal_id, variables):
        """Freeze the complete command before its first request, including offset."""
        internal_id = internal_identity(internal_id)
        variables = dict(
            variables, idempotencyKey="import:" + digest(self.scope + [internal_id])
        )
        with self.transaction() as db:
            internal_id = self.import_identity(db, internal_id)
            db.execute(
                "INSERT OR IGNORE INTO IntegrationImportIntent VALUES(?,?,NULL)",
                (internal_id, canonical(variables)),
            )
            row = db.execute(
                "SELECT variables,response FROM IntegrationImportIntent WHERE internal_id=?",
                (internal_id,),
            ).fetchone()
            mapping = self.mapped_delivery(db, internal_id)
            if mapping and row[1] is None:
                raise RecoveryBlocked("Existing mapping forbids another import")
            return json.loads(row[0]), json.loads(row[1]) if row[1] else None

    def save_import_response(self, internal_id, response):
        with self.transaction() as db:
            internal_id = self.import_identity(db, internal_id)
            db.execute(
                "UPDATE IntegrationImportIntent SET response=? WHERE internal_id=?",
                (canonical(response), internal_id),
            )

    def modern_import_intent(self, internal_id, request, *, journal_claim=None):
        """A modern job is never substituted for an uncertain legacy command."""
        internal_id = internal_identity(internal_id)
        with self.transaction() as db:
            if journal_claim:
                scope, attempt = journal_claim
                # Hand off the claim in the same transaction as freezing the input.
                # A request frozen by the legacy API cannot acquire a new key.
                claimed = db.execute(
                    "UPDATE SyncOrders SET submission='ACCEPTED',last_error=NULL "
                    "WHERE scope=? AND internal_id=? AND attempts=? AND submission='SUBMITTING' "
                    "AND request IS NULL AND external_id IS NULL AND job_id IS NULL "
                    "AND source_review IS NULL AND cancellation='NONE'",
                    (scope, internal_id, attempt),
                )
                if not claimed.rowcount:
                    raise RecoveryBlocked("Stale claim or legacy import requires review")
            internal_id = self.import_identity(db, internal_id)
            mapping = self.mapped_delivery(db, internal_id)
            row = db.execute(
                "SELECT variables,response FROM IntegrationImportIntent WHERE internal_id=?",
                (internal_id,),
            ).fetchone()
            expected = dict(request, merchantId=self.scope[0],
                            idempotencyKey="import:" + digest(self.scope + [internal_id]))
            if row:
                frozen, response = json.loads(row[0]), json.loads(row[1]) if row[1] else None
                if response:
                    if journal_claim:
                        raise RecoveryBlocked("Journal claim conflicts with an existing import receipt")
                    if frozen.get("protocol") not in ("import-delivery-v1", "legacy-linked"):
                        raise RecoveryBlocked("Legacy import receipt requires evidence-based upgrade")
                    if not mapping:
                        raise RecoveryBlocked("Import receipt has no reviewed durable mapping")
                    if mapping and mapping[0] != response["id"]:
                        raise RecoveryBlocked("Import receipt contradicts durable mapping")
                    return frozen, response
                if frozen.get("protocol") != "import-delivery-v1":
                    raise RecoveryBlocked("Legacy import requires evidence-based upgrade")
                if journal_claim and getattr(self, "farmax_dispatch", None):
                    # An older scoped intent can resume only as the same command.
                    # It may already have reached the server before this handoff.
                    if frozen["input"] != expected:
                        raise RecoveryBlocked("A different Farmax import requires reconciliation")
            else:
                if mapping:
                    raise RecoveryBlocked("Existing mapping forbids another import")
                frozen = dict(protocol="import-delivery-v1", input=expected)
                db.execute("INSERT INTO IntegrationImportIntent VALUES(?,?,NULL)",
                           (internal_id, canonical(frozen)))
                db.execute("INSERT INTO IntegrationImportJob VALUES(?,NULL,'UNSENT',NULL)",
                           (internal_id,))
            if journal_claim:
                db.execute("""UPDATE SyncOrders SET request=?,
                    dispatch_state=CASE WHEN dispatch_state='RESERVED' THEN ? ELSE dispatch_state END
                    WHERE scope=? AND internal_id=?""",
                           (canonical(frozen), "REPLAY" if row else "STAGED", scope, internal_identity(internal_id)))
            return frozen, None

    @staticmethod
    def _finish_journal_import(db, internal_id, external_id=None, error=None):
        # Only advance the intake row that handed this exact command to recovery.
        db.execute("""
            UPDATE SyncOrders SET submission=?, external_id=?, last_error=?, retry_at=0,
                dispatch_state=CASE WHEN dispatch_state IS NOT NULL THEN 'CONFIRMED' END,dispatch_reason=NULL
            WHERE scope=(SELECT scope FROM SyncScope WHERE id=1) AND internal_id=?
            AND submission='ACCEPTED' AND external_id IS NULL
            AND request=(SELECT variables FROM IntegrationImportIntent WHERE internal_id=?)
        """, ("IMPORTED" if external_id else "NEEDS_REVIEW", external_id, error,
              internal_identity(internal_id), internal_id))

    def import_job(self, internal_id):
        with self.transaction() as db:
            internal_id = self.import_identity(db, internal_id)
            return db.execute(
                "SELECT job_id,status,error FROM IntegrationImportJob WHERE internal_id=?",
                (internal_id,),
            ).fetchone()

    def accept_import_job(self, internal_id, job_id):
        if not isinstance(job_id, str) or not job_id:
            raise RecoveryBlocked("Missing durable import job identity")
        with self.transaction() as db:
            internal_id = self.import_identity(db, internal_id)
            row = db.execute(
                "SELECT job_id FROM IntegrationImportJob WHERE internal_id=?",
                (internal_id,),
            ).fetchone()
            if not row or (row[0] and row[0] != job_id):
                raise RecoveryBlocked("Idempotent import changed job identity")
            db.execute(
                "UPDATE IntegrationImportJob SET job_id=?,status='PENDING' "
                "WHERE internal_id=? AND status <> 'COMPLETED'",
                (job_id, internal_id),
            )
            if getattr(self, "farmax_dispatch", None):
                db.execute("""UPDATE SyncOrders SET dispatch_state='CONFIRMED', job_id=?
                    WHERE scope=(SELECT scope FROM SyncScope WHERE id=1) AND internal_id=?
                    AND submission='ACCEPTED' AND dispatch_state='TRANSMITTING'
                    AND request=(SELECT variables FROM IntegrationImportIntent WHERE internal_id=?)""",
                    (job_id, internal_identity(internal_id), internal_id))

    def update_import_job(self, internal_id, status, error=None):
        if status not in ("PENDING", "PROCESSING", "FAILED"):
            raise RecoveryBlocked("Unknown import job status")
        with self.transaction() as db:
            internal_id = self.import_identity(db, internal_id)
            db.execute(
                "UPDATE IntegrationImportJob SET status=?,error=? "
                "WHERE internal_id=? AND status <> 'COMPLETED'",
                (status, error, internal_id),
            )
            if status == "FAILED":
                self._finish_journal_import(db, internal_id, error=error)

    def complete_import(self, internal_id, job_id, response):
        internal_id = internal_identity(internal_id)
        with self.transaction() as db:
            internal_id = self.import_identity(db, internal_id)
            row = db.execute(
                "SELECT job_id FROM IntegrationImportJob WHERE internal_id=?",
                (internal_id,),
            ).fetchone()
            if not row or row[0] != job_id:
                raise RecoveryBlocked("Import completion does not match accepted job")
            existing = self.mapped_delivery(db, internal_id)
            if existing and existing[0] != response["id"]:
                raise RecoveryBlocked("Import cannot replace stable delivery identity")
            if not existing:
                db.execute(
                    "INSERT INTO DeliveryMapping "
                    "(external_delivery_id,internal_delivery_id,status) VALUES(?,?,?)",
                    (response["id"], internal_id, DeliveryStatus.ADDED.value),
                )
                db.execute("INSERT INTO IntegrationExecution VALUES(?,NULL,?)",
                           (response["id"], "new-import:no-commercial-effects-sent"))
            db.execute("UPDATE IntegrationImportIntent SET response=? WHERE internal_id=?",
                       (canonical(response), internal_id))
            self._finish_journal_import(db, internal_id, external_id=response["id"])
            db.execute(
                "UPDATE IntegrationImportJob SET status='COMPLETED',error=NULL "
                "WHERE internal_id=?", (internal_id,),
            )

    def pending_imports(self):
        with self.transaction() as db:
            return [(row[0], json.loads(row[1])) for row in db.execute(
                "SELECT i.internal_id,i.variables FROM IntegrationImportIntent i "
                "LEFT JOIN IntegrationImportJob j ON j.internal_id=i.internal_id "
                "WHERE i.response IS NULL AND (j.status IS NULL OR j.status<>'FAILED') "
                "ORDER BY i.internal_id"
            ).fetchall()]

    def establish_execution_checkpoint(self, delivery_id, cursor, proof):
        """Provisioning only: proof identifies reviewed migration/receipt coverage.

        Never infer this checkpoint from a terminal snapshot. New imports may
        establish an empty checkpoint because this consumer has sent no effects.
        Existing mappings require reviewed evidence of the last processed cursor.
        """
        if not isinstance(proof, str) or not proof.strip():
            raise RecoveryBlocked("Execution baseline requires evidence")
        with self.transaction() as db:
            db.execute(
                "INSERT INTO IntegrationExecution VALUES(?,?,?)",
                (delivery_id, cursor, proof),
            )

    def execution_cursor(self, delivery_id):
        with self.transaction() as db:
            row = db.execute(
                "SELECT cursor FROM IntegrationExecution WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise RecoveryBlocked("Unproven execution baseline: " + delivery_id)
            return row[0]

    def recovery_mappings(self):
        """Read every archived mapping and its independent proof in one snapshot."""
        with self.transaction() as db:
            rows = db.execute("""SELECT m.external_delivery_id,m.internal_delivery_id,e.cursor,e.proof
                FROM DeliveryMapping m LEFT JOIN IntegrationExecution e
                ON e.delivery_id=m.external_delivery_id ORDER BY m.rowid""").fetchall()
        return rows

    def head(self):
        with self.transaction() as db:
            return db.execute(
                "SELECT installation,admin_cursor,frontier FROM IntegrationScope"
            ).fetchone()

    def baselines(self):
        with self.transaction() as db:
            return {row[0]: row[2] for row in db.execute(
                "SELECT delivery_id,installation,frontier FROM IntegrationBaseline"
            ).fetchall()}

    @staticmethod
    def bind_installation(db, installation):
        if not isinstance(installation, str) or not installation:
            raise RecoveryBlocked("Missing archive installation")
        previous = db.execute("SELECT installation FROM IntegrationScope").fetchone()[0]
        if previous and previous != installation:
            raise RecoveryBlocked("Archive installation changed; explicit migration required")
        db.execute("UPDATE IntegrationScope SET installation=?", (installation,))

    @staticmethod
    def save_event(db, installation, event):
        data = canonical(event)
        identity = (
            installation, event["sourceKind"], event["eventId"], event["deliveryId"]
        )
        previous = db.execute(
            "SELECT payload FROM IntegrationEvent WHERE installation=? AND source_kind=? "
            "AND event_id=? AND delivery_id=?", identity,
        ).fetchone()
        if previous and previous[0] != data:
            raise RecoveryBlocked("Immutable event identity changed")
        db.execute("INSERT OR IGNORE INTO IntegrationEvent VALUES(?,?,?,?,?)", identity + (data,))

    @staticmethod
    def hold_outstanding_history(db):
        db.execute("INSERT OR IGNORE INTO IntegrationHistoryHold SELECT DISTINCT delivery_id "
                   "FROM IntegrationEffect WHERE state='inflight' OR (state='pending' AND "
                   "effect_key NOT IN (SELECT effect_key FROM IntegrationSuperseded))")

    def reconcile_attempts(self, db, installation, frontier, state, internal_id, events):
        """Reconcile the complete pinned set, even on an empty delta or a known correction."""
        delivery = state["deliveryId"]
        attempts = state.get("requeuedAttempts", [])
        if not isinstance(attempts, list):
            raise RecoveryBlocked("Invalid stop requeue list")
        cuts = {}
        end = sequence(frontier)
        for item in attempts:
            if not isinstance(item, dict):
                raise RecoveryBlocked("Invalid stop requeue")
            route = item.get("routeId")
            cut = sequence(item.get("sequence"))
            if (not isinstance(route, str) or not route.strip() or not 0 < cut <= end
                    or route in cuts or route == (state.get("execution") or {}).get("routeId")):
                raise RecoveryBlocked("Inconsistent stop requeue")
            cuts[route] = item
            end = cut - 1

        # An original departure may predate the previous cursor. Only the
        # authoritative event stream can restore it, never a missing list entry.
        visible = {(e["sourceKind"], e["eventId"], effect["type"])
                   for e in events if e["origin"] == "CONVENTIONAL"
                   for effect in e["effects"]}
        correction = state.get("logisticsCorrection")
        if not cuts and not visible and not correction:
            return set()
        rows = db.execute(
            "SELECT e.effect_key,e.payload,e.state,s.correction FROM IntegrationEffect e "
            "LEFT JOIN IntegrationSuperseded s USING(effect_key) WHERE e.delivery_id=?", (delivery,)
        ).fetchall()
        restored = set()
        resets = {}
        for _, payload, disposition, _ in rows:
            effect = json.loads(payload)
            if (effect["type"] == "RESET_DELIVERY" and disposition in ("confirmed", "inflight")
                    and effect["installationId"] == installation
                    and internal_identity(effect["internalId"]) == internal_identity(internal_id)):
                route = effect["routeId"]
                resets[route] = max(resets.get(route, 0), sequence(effect["archiveSequence"]))
        for key, payload, disposition, superseded in rows:
            effect = json.loads(payload)
            attempt = cuts.get(effect.get("routeId"))
            returned = (effect["sourceKind"], effect["sourceEventId"], effect["type"]) in visible
            obsolete = (effect["origin"] == "CORRECTION" and correction and
                        (sequence(effect["sourceEventId"]) < sequence(correction.get("sequence"))
                         or (effect["sourceEventId"] == correction["sequence"] and not correction.get("current"))))
            if not attempt and not returned and not obsolete:
                continue
            if (effect["installationId"] != installation or effect["deliveryId"] != delivery
                    or internal_identity(effect["internalId"]) != internal_identity(internal_id)):
                raise RecoveryBlocked("Stop requeue crossed source identities")
            if attempt or obsolete:
                if returned:
                    raise RecoveryBlocked("Requeued trip still carries a commercial event")
                if not obsolete and sequence(effect["archiveSequence"]) >= sequence(attempt["sequence"]):
                    continue  # A later correction, including the authorized reset.
                if disposition != "confirmed" and not superseded:
                    db.execute("INSERT INTO IntegrationSuperseded VALUES(?,?)", (key, canonical(correction if obsolete else attempt)))
                    db.execute("DELETE FROM IntegrationEffectWait WHERE effect_key=?", (key,))
            elif returned and not state.get("deletedAt"):
                if superseded:
                    db.execute("DELETE FROM IntegrationSuperseded WHERE effect_key=?", (key,))
                    if disposition == "inflight":
                        db.execute("INSERT OR REPLACE INTO IntegrationEffectWait VALUES(?,?,?,?)",
                                   (key, "VERIFY_RECEIPT", "Confirmar recibo antes de continuar", time.time()))
                reset = resets.get(effect["routeId"], 0)
                after_reset = reset > sequence(effect["archiveSequence"])
                if (after_reset and disposition == "pending" and effect["type"] == "START_ROUTE"
                        and correction and correction.get("direction") == "UNDO"
                        and correction.get("routeId") == effect["routeId"]
                        and correction.get("status") == "IN_TRANSIT"
                        and reset < sequence(correction.get("sequence")) <= sequence(frontier)):
                    # The pinned undo orders the restored obligation after its
                    # reset. Only the local outbox sort position changes. The
                    # ERP key, payload, event frontier and physical time stay original.
                    db.execute("UPDATE IntegrationEffect SET frontier=? WHERE effect_key=?",
                               (correction["sequence"], key))
                if disposition == "pending" or not after_reset:
                    restored.add(key)
        return restored

    def correct_execution(self, db, installation, frontier, state, internal_id, baseline=None, review=None,
                          events=()):
        """Fence obsolete work and queue the recorded target in the cursor transaction.

        A correction has its own immutable identity. The original event may
        precede the cursor, be deliberately absent after undo, or already have
        reached the ERP. Keep all three cases distinct from a new trip.
        """
        correction = state.get("logisticsCorrection")
        delivery_id = state["deliveryId"]
        restored = self.reconcile_attempts(db, installation, frontier, state, internal_id, events)
        if review is not None and (not correction or review["sequence"] != correction["sequence"]
                                   or not correction["current"]):
            raise RecoveryBlocked("Reviewed correction is no longer current")
        if not correction:
            if db.execute("SELECT 1 FROM IntegrationEffectWait w JOIN IntegrationEffect e USING(effect_key) "
                          "WHERE e.delivery_id=? AND w.kind='CORRECTION_REVIEW'", (delivery_id,)).fetchone():
                raise CorrectionReviewRequired("Missing previously detected delivery correction: " + delivery_id)
            return
        cut = correction.get("sequence")
        direction = correction.get("direction")
        route = correction.get("routeId")
        target = correction.get("status")
        if (not 0 < sequence(cut) <= sequence(frontier)
                or direction not in ("UNDO", "REDO", "REOPEN", "ABORT")
                or type(correction.get("current")) is not bool
                or (direction != "REOPEN" and not route)
                or (direction in ("REOPEN", "ABORT") and target != "PENDING")
                or target not in ("PENDING", "IN_TRANSIT", "COMPLETED")):
            raise RecoveryBlocked("Invalid delivery correction evidence")
        previous = db.execute("SELECT frontier,state FROM IntegrationProjection WHERE delivery_id=?",
                              (delivery_id,)).fetchone()
        if baseline is None:
            row = db.execute("SELECT frontier FROM IntegrationBaseline WHERE delivery_id=?", (delivery_id,)).fetchone()
            baseline = row[0] if row else None
        advanced = False
        if previous and sequence(previous[0]) >= sequence(cut):
            known = json.loads(previous[1]).get("logisticsCorrection")
            if known and known.get("sequence") == cut:
                if {**known, "current": correction["current"]} != correction:
                    raise RecoveryBlocked("Delivery correction identity changed")
                return
            if sequence(previous[0]) > sequence(frontier):
                return
            # A pre-upgrade checkpoint may have swallowed the correction.
            # Never replay a historical command over later ERP edits blindly.
            advanced = not known and correction["current"]
            if advanced and review is None:
                raise CorrectionReviewRequired("Review pre-upgrade delivery correction at " + cut + ": " + delivery_id)
        if review is not None and not advanced:
            raise RecoveryBlocked("Review requires a pre-upgrade delivery checkpoint")
        if baseline is not None and sequence(cut) <= sequence(baseline) and not advanced:
            return

        sent = baseline is not None or advanced
        original = None
        older = db.execute(
            "SELECT e.effect_key,e.frontier,e.state,e.payload FROM IntegrationEffect e "
            "WHERE e.delivery_id=? AND NOT EXISTS "
            "(SELECT 1 FROM IntegrationSuperseded s WHERE s.effect_key=e.effect_key)", (delivery_id,)
        ).fetchall()
        for key, pos, disposition, body in older:
            effect = json.loads(body)
            # A restored departure may sort at the undo frontier locally.
            # Its immutable archive sequence still predates that correction.
            if sequence(effect["archiveSequence"] if key in restored else pos) >= sequence(cut):
                continue
            if route and effect.get("routeId") != route:
                continue  # Preserve independent executions.
            if (effect["installationId"] != installation or
                    internal_identity(effect["internalId"]) != internal_identity(internal_id)):
                raise RecoveryBlocked("Correction crossed source identities")
            sent |= disposition in ("confirmed", "inflight")
            if (key in restored and direction == "UNDO" and target == "IN_TRANSIT"
                    and effect["type"] == "START_ROUTE"):
                if not correction["current"]:
                    continue
                if not review:
                    original = effect
                    continue
            if disposition != "confirmed":
                db.execute("INSERT INTO IntegrationSuperseded VALUES(?,?)", (key, canonical(correction)))
                db.execute("DELETE FROM IntegrationEffectWait WHERE effect_key=?", (key,))
        db.execute("DELETE FROM IntegrationEffectWait WHERE kind='CORRECTION_REVIEW' AND "
                   "effect_key IN (SELECT effect_key FROM IntegrationEffect WHERE delivery_id=?)", (delivery_id,))
        if not correction["current"] or state.get("deletedAt") or (review and review["disposition"] == "PRESERVE"):
            return
        if state.get("outcomeReconciliationId") or target != state["status"]:
            raise RecoveryBlocked("Correction conflicts with the authoritative delivery state")
        if target == "PENDING" and direction == "UNDO" and not sent:
            return  # Offline dispatch and undo: nothing reached the ERP.
        execution = state.get("execution") or {}
        if target == "PENDING":
            if execution:
                raise RecoveryBlocked("Waiting correction cannot carry physical execution")
            effect = dict(type="RESET_DELIVERY")
        else:
            if (execution.get("routeId") != route or not execution.get("executionId")
                    or not execution.get("courierId") or not execution.get("eventId")
                    or sequence(execution.get("archiveSequence")) >= sequence(cut)):
                raise RecoveryBlocked("Correction requires the original recorded trip")
            started = execution.get("startedAt")
            recorded_time(started)
            if target == "COMPLETED":
                if (execution.get("action") != "ROUTE_COMPLETED"
                        or recorded_time(execution.get("occurredAt")) < recorded_time(started)):
                    raise RecoveryBlocked("Correction requires the recorded return")
                effect = dict(type="COMPLETE_DELIVERY", startedAt=started,
                              occurredAt=execution["occurredAt"], courierId=execution["courierId"])
            else:
                if execution.get("action") != "ROUTE_STARTED":
                    raise RecoveryBlocked("Correction requires the recorded departure")
                if original:
                    if (original["sourceEventId"] != execution["eventId"]
                            or original["executionId"] != execution["executionId"]
                            or original["courierId"] != execution["courierId"]
                            or recorded_time(original["occurredAt"]) != recorded_time(started)):
                        raise RecoveryBlocked("Restored departure conflicts with pinned execution")
                    return  # The original obligation or its receipt already covers this departure.
                effect = dict(type="START_ROUTE", occurredAt=started, courierId=execution["courierId"])
        event = dict(origin="CORRECTION", sourceKind="CORRECTION", eventId=cut, deliveryId=delivery_id,
                     routeId=route, executionId=execution.get("executionId"), archiveSequence=cut,
                     effectOrder=0, action=direction, effects=[effect])
        self.save_event(db, installation, event)
        self.save_effect(db, installation, internal_id, event, effect)

    def apply_projection(self, db, installation, frontier, state):
        delivery_id = state["deliveryId"]
        local = map_velide_status_to_local(
            state["status"], state["outcomeReconciliationId"],
            state["fulfilledByCourierId"],
        )
        previous = db.execute(
            "SELECT installation,frontier,state FROM IntegrationProjection WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if previous:
            if previous[0] != installation:
                raise RecoveryBlocked("Incomparable projection installation")
            if sequence(previous[1]) > sequence(frontier):
                return
            if sequence(previous[1]) == sequence(frontier):
                stored = json.loads(previous[2])
                # New producers include the original departure on a completion.
                # A previously absent optional fact may be enriched at the same H.
                if stored.get("execution") and "startedAt" not in stored["execution"] and (
                        state.get("execution") or {}).get("startedAt"):
                    stored["execution"]["startedAt"] = state["execution"]["startedAt"]
                if "logisticsCorrection" not in stored and state.get("logisticsCorrection"):
                    stored["logisticsCorrection"] = state["logisticsCorrection"]
                if "requeuedAttempts" not in stored and state.get("requeuedAttempts"):
                    stored["requeuedAttempts"] = state["requeuedAttempts"]
                if stored != state:
                    raise RecoveryBlocked("Conflicting state at the same archive frontier")
                if previous[2] != canonical(state):
                    db.execute("UPDATE IntegrationProjection SET state=? WHERE delivery_id=?", (canonical(state), delivery_id))
                return
            if "deletedAt" not in state and json.loads(previous[2]).get("deletedAt") is not None:
                raise RecoveryBlocked("Restoration requires an explicit deletedAt at a newer frontier")
        if state.get("deletedAt") is not None:
            local = DeliveryStatus.REMOVED
        db.execute(
            "INSERT OR REPLACE INTO IntegrationProjection VALUES(?,?,?,?)",
            (delivery_id, installation, frontier, canonical(state)),
        )
        result = db.execute(
            "UPDATE DeliveryMapping SET status=?,deliveryman_id=? WHERE external_delivery_id=?",
            (
                local.value,
                state["fulfilledByCourierId"]
                or (state.get("execution") or {}).get("courierId"),
                delivery_id,
            ),
        )
        if result.rowcount != 1:
            raise RecoveryBlocked("Projection has no stable external mapping")

    def save_effect(self, db, installation, internal_id, event, effect, *, resolve_existing=False):
        correction = event["origin"] == "CORRECTION" and event["sourceKind"] == "CORRECTION"
        if event["origin"] != "CONVENTIONAL" and not correction:
            raise RecoveryBlocked("Administrative event cannot produce commercial effects")
        reset = correction and effect["type"] == "RESET_DELIVERY"
        if not reset and effect["type"] not in ("START_ROUTE", "COMPLETE_DELIVERY"):
            raise RecoveryBlocked("Unsupported commercial effect")
        if not reset:
            recorded_time(effect["occurredAt"])
            if not event.get("routeId") or not event.get("executionId"):
                raise RecoveryBlocked("Conventional effect requires historical execution identity")
        if effect["type"] == "START_ROUTE" and not effect.get("courierId"):
            raise RecoveryBlocked("Dispatch requires recorded courier")
        identity = [
            installation, self.scope, event["sourceKind"], event["eventId"], event["deliveryId"],
            internal_id, effect["type"],
        ]
        key = digest(identity)
        payload = dict(
            effect, effectKey=key, origin=event["origin"], sourceEventId=event["eventId"],
            sourceKind=event["sourceKind"],
            deliveryId=event["deliveryId"], internalId=internal_id,
            installationId=installation, archiveSequence=event["archiveSequence"],
            routeId=event["routeId"], executionId=event["executionId"],
        )
        serialized = canonical(payload)
        previous = db.execute(
            "SELECT payload,state FROM IntegrationEffect WHERE effect_key=?", (key,)
        ).fetchone()
        if resolve_existing and (not previous or previous[1] != "inflight"):
            raise RecoveryBlocked("Legacy obligation exceeds reviewed baseline without an uncertain receipt")
        if previous and previous[0] != serialized:
            raise RecoveryBlocked("Canonical effect identity changed")
        db.execute(
            "INSERT OR IGNORE INTO IntegrationEffect VALUES(?,?,?,?,?,'pending')",
            (key, event["deliveryId"], event["archiveSequence"],
             event["effectOrder"], serialized),
        )
        return key

    def pending(self, connection=None):
        with (self.transaction() if connection is None else nullcontext(connection)) as db:
            rows = db.execute(
                "SELECT effect_key,frontier,ordinal,payload FROM IntegrationEffect "
                "WHERE state='inflight' OR (state='pending' AND effect_key NOT IN (SELECT effect_key FROM IntegrationSuperseded))"
            ).fetchall()
        return [json.loads(row[3]) for row in sorted(
            rows, key=lambda row: (sequence(row[1]), row[2], row[0])
        )]

    def outstanding_sales(self, connection=None):
        """First unacknowledged effect per sale in the same order as dispatch.

        Wait metadata is local; never include it in the immutable receipt payload.
        """
        with (self.transaction() if connection is None else nullcontext(connection)) as db:
            pending = self.pending(db)
            # A partial reversal has a committed receipt. Show the limitation
            # after restart, without scheduling any more writes for that action.
            pending.extend(json.loads(body) for body, in db.execute(
                "SELECT e.payload FROM IntegrationEffectWait w JOIN IntegrationEffect e USING(effect_key) "
                "WHERE w.kind='PARTIAL' AND e.state='confirmed'"))
            waits = {key: dict(kind=kind, reason=reason, since=since, state=state)
                     for key, kind, reason, since, state in db.execute(
                         "SELECT w.effect_key,w.kind,w.reason,w.since,e.state "
                         "FROM IntegrationEffectWait w JOIN IntegrationEffect e USING(effect_key)"
                     )}
        sales = {}
        for effect in pending:
            sale = internal_identity(effect["internalId"])
            if sale not in sales:
                sales[sale] = dict(waits.get(effect["effectKey"], {}),
                                   operation=effect["type"], occurred_at=effect.get("occurredAt"),
                                   delivery_id=effect["deliveryId"])
        return sales

    @staticmethod
    def unsafe_effect_writes(db):
        """Find obligations that may only be verified, never blindly written.

        Farmax effects overwrite shared sale fields across executions. Sorting
        pending rows cannot make an older write safe after a later write committed
        (or may have committed). Include confirmed receipts and inflight attempts,
        grouping by the actual ERP identity, including legacy numeric aliases.
        """
        rows = db.execute(
            "SELECT e.effect_key,e.frontier,e.ordinal,e.payload,e.state,l.disposition "
            "FROM IntegrationEffect e LEFT JOIN IntegrationLegacyEffectEvidence l "
            "ON l.effect_key=e.effect_key WHERE e.state='inflight' OR e.effect_key NOT IN (SELECT effect_key FROM IntegrationSuperseded)"
        ).fetchall()
        records, latest_sent, positions, installations = [], {}, {}, {}
        for key, frontier, ordinal, payload, state, disposition in rows:
            effect = json.loads(payload)
            target = internal_identity(effect["internalId"])
            position = (sequence(frontier), ordinal)
            records.append((key, target, position, state, disposition))
            at = (target, position)
            positions[at] = positions.get(at, 0) + 1
            installations.setdefault(target, set()).add(effect["installationId"])
            if state in ("confirmed", "inflight") or disposition == "UNCERTAIN":
                latest_sent[target] = max(latest_sent.get(target, position), position)
        return {
            key for key, target, position, state, disposition in records
            if state != "confirmed" and disposition != "UNCERTAIN" and (
                len(installations[target]) > 1
                or positions[(target, position)] > 1
                or position < latest_sent.get(target, position)
            )
        }

    def dispatch(self, connector):
        # Connector must atomically record key+payload hash with the ERP writes.
        # A crash after ERP commit retries the SAME identity and verifies its receipt.
        # The recovery/upgrade file lock serializes this snapshot with other senders.
        pending = self.pending()
        if not pending:
            return
        with self.transaction() as db:
            verification_only = self.unsafe_effect_writes(db)
            verification_only.update(key for key, in db.execute(
                "SELECT effect_key FROM IntegrationSuperseded UNION "
                "SELECT effect_key FROM IntegrationEffectWait WHERE kind='VERIFY_RECEIPT'"))
            suspended = {delivery for delivery, in db.execute("SELECT delivery_id FROM IntegrationHistoryHold")}
            held = {key for key, in db.execute(
                "SELECT effect_key FROM IntegrationEffectWait WHERE kind='CORRECTION_REVIEW'")}
        deferred = {internal_identity(e["internalId"]) for e in pending if e["deliveryId"] in suspended}
        blocked = None
        for effect in pending:
            target = internal_identity(effect["internalId"])
            if effect["effectKey"] in held:
                blocked = blocked or CorrectionReviewRequired("Review pre-upgrade delivery correction: " + target)
                deferred.add(target)
                continue
            if target in deferred:
                continue  # do not let a later execution overtake a waiting sale
            with self.transaction() as db:
                legacy = db.execute(
                    "SELECT disposition FROM IntegrationLegacyEffectEvidence WHERE effect_key=?",
                    (effect["effectKey"],),
                ).fetchone()
            outcome = None
            if effect["effectKey"] in verification_only or (legacy and legacy[0] == "UNCERTAIN"):
                # A missing old receipt cannot authorize a second write.
                try:
                    if connector.verify_effect(effect) is not True:
                        if legacy and legacy[0] == "UNCERTAIN":
                            raise RecoveryBlocked("Uncertain legacy ERP effect needs verified evidence")
                        raise RecoveryBlocked(
                            "Unsafe ERP effect order: " + effect["effectKey"]
                            + " requires a matching receipt or reviewed legacy evidence"
                        )
                except RecoveryBlocked as error:
                    blocked = blocked or error
                    deferred.add(target)
                    continue
            else:
                with self.transaction() as db:
                    db.execute(
                        "UPDATE IntegrationEffect SET state='inflight' "
                        "WHERE effect_key=? AND state<>'confirmed'", (effect["effectKey"],)
                    )
                try:
                    outcome = connector.apply_effect(effect)
                except RecoveryDeferred as error:
                    deferred.add(target)
                    with self.transaction() as db:
                        db.execute("UPDATE IntegrationEffect SET state='pending' "
                                   "WHERE effect_key=? AND state='inflight'", (effect["effectKey"],))
                        db.execute(
                            "INSERT INTO IntegrationEffectWait VALUES(?,?,?,?) "
                            "ON CONFLICT(effect_key) DO UPDATE SET kind=excluded.kind,reason=excluded.reason",
                            (effect["effectKey"], error.kind, str(error), time.time()),
                        )
                    continue
                except RecoveryBlocked as error:
                    # A source conflict on one sale must not strand other orders.
                    blocked = blocked or error
                    deferred.add(target)
                    continue
            with self.transaction() as db:
                db.execute(
                    "UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?",
                    (effect["effectKey"],),
                )
                db.execute("DELETE FROM IntegrationEffectWait WHERE effect_key=? OR "
                           "(kind='PARTIAL' AND effect_key IN (SELECT effect_key FROM IntegrationEffect "
                           "WHERE delivery_id=?))", (effect["effectKey"], effect["deliveryId"]))
                if outcome == "PARTIAL":
                    db.execute("INSERT INTO IntegrationEffectWait VALUES(?,?,?,?)", (
                        effect["effectKey"], "PARTIAL",
                        "Entrega atualizada. Itens sem comprovação de alteração pelo Velide foram preservados.",
                        time.time()))
        if blocked:
            raise blocked


class JointRecovery:
    def __init__(self, store, source, limit=200):
        self.store, self.source, self.limit = store, source, limit

    def validate_page(self, page, installation, frontier):
        if page.get("coverageComplete") is not True:
            raise RecoveryBlocked("Journal/index coverage is incomplete")
        if not isinstance(installation, str) or not installation or page.get("archiveInstallationId") != installation:
            raise RecoveryBlocked("Page crossed archive installations")
        if page.get("snapshotSequence") != frontier:
            raise RecoveryBlocked("Page crossed snapshot frontier")
        sequence(frontier)
        if type(page.get("exhausted")) is not bool or not isinstance(page.get("items"), list):
            raise RecoveryBlocked("Invalid publication page")
        for event in page["items"]:
            if not event.get("eventId") or not event.get("deliveryId") or not event.get("publication"):
                raise RecoveryBlocked("Missing canonical event/publication identity")
            if sequence(event["archiveSequence"]) > sequence(frontier):
                raise RecoveryBlocked("Event beyond fixed frontier")

    async def pages(self, fetch, cursor, installation, frontier):
        seen = set()
        items = []
        state = None
        while True:
            page = await fetch(cursor, frontier)
            self.validate_page(page, installation, frontier)
            items.extend(page["items"])
            if "state" in page:
                if state is not None and state != page["state"]:
                    raise RecoveryBlocked("State changed within a fixed snapshot")
                state = page["state"]
            next_cursor = page["nextCursor"]
            if not isinstance(next_cursor, str) or not next_cursor:
                raise RecoveryBlocked("Publication checkpoint cannot be discarded")
            if not page["exhausted"] and (not next_cursor or next_cursor == cursor or next_cursor in seen):
                raise RecoveryBlocked("Publication pagination did not advance")
            if page["exhausted"]:
                return items, next_cursor, state
            seen.add(next_cursor)
            cursor = next_cursor

    async def histories(self, rows, installation, frontier):
        batch_size = getattr(self.source, "batch_size", 1)
        unresolved = []
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + batch_size]
            first_pages = {}
            cursors = {key: after for key, _, after, proof in batch if proof}
            if cursors and hasattr(self.source, "history_batch"):
                first_pages = await self.source.history_batch(cursors, frontier, self.limit)
                if first_pages.keys() != cursors.keys():
                    raise RecoveryBlocked("Incomplete execution batch")

            for delivery_id, internal_id, cursor, proof in batch:
                async def execution_fetch(after, cut):
                    if delivery_id in first_pages:
                        page = first_pages.pop(delivery_id)
                        if isinstance(page, MappingUnavailable):
                            raise page
                        return page
                    return await self.source.history_entity_events(
                        delivery_id, after, cut, self.limit
                    )

                try:
                    if not proof:
                        raise MappingUnavailable("Unproven execution baseline")
                    events, end, state = await self.pages(execution_fetch, cursor, installation, frontier)
                except MappingUnavailable as error:
                    sale = internal_identity(internal_id)
                    unresolved.append(f"{sale} ({delivery_id}): {error}")
                    logging.getLogger(__name__).warning(
                        "Incomplete history for %s", unresolved[-1],
                        extra={"user_message": f"Pedido {sale}: histórico incompleto. Confira a entrega no Velide."},
                    )
                    continue
                if not state or state.get("deliveryId") != delivery_id:
                    raise RecoveryBlocked("Missing authoritative identity at H")
                yield delivery_id, internal_id, cursor, events, end, state
        if unresolved:
            raise RecoveryBlocked("Unresolved mappings: " + "; ".join(unresolved))

    async def run(self):
        installation, admin_cursor, old_frontier = self.store.head()
        first = await self.source.reconciliation_changes(admin_cursor, None, self.limit)
        current_installation = first["archiveInstallationId"]
        frontier = first["snapshotSequence"]
        self.validate_page(first, current_installation, frontier)
        if installation and installation != current_installation:
            raise RecoveryBlocked("Archive installation changed")
        if old_frontier and sequence(frontier) < sequence(old_frontier):
            raise RecoveryBlocked("Server returned an older recovery frontier")

        # Replay first page through the same pagination validator.
        first_page = [first]

        async def admin_fetch(cursor, cut):
            if first_page:
                return first_page.pop()
            return await self.source.reconciliation_changes(cursor, cut, self.limit)

        admin_events, admin_end, _ = await self.pages(
            admin_fetch, admin_cursor, current_installation, frontier
        )
        if any(event.get("origin") != "ADMINISTRATIVE" or event.get("effects")
               for event in admin_events):
            raise RecoveryBlocked("Invalid administrative feed")
        rows = self.store.recovery_mappings()
        mappings = [(delivery, internal) for delivery, internal, _, _ in rows]
        # A newer snapshot can revoke an unsent departure. Suspend outstanding
        # sales before the first history read, including across a crash or a
        # failure in a batched field. Each successful delivery clears its own hold.
        with self.store.transaction() as db:
            self.store.hold_outstanding_history(db)
        reviews = []
        # Reuse one open database, never a transaction across an HTTP await.
        # SQLiteManager rolls back the current delivery if a write fails.
        with self.store.connection() as db:
            async for delivery_id, internal_id, cursor, events, execution_end, state in self.histories(
                    rows, current_installation, frontier):
                db.execute("BEGIN IMMEDIATE")
                self.store.bind_installation(db, current_installation)
                for event in events:
                    if event["deliveryId"] != delivery_id:
                        raise RecoveryBlocked("History returned a different delivery")
                    self.store.save_event(db, current_installation, event)
                    if event["origin"] != "CONVENTIONAL" and event.get("effects"):
                        raise RecoveryBlocked("Administrative commercial effect rejected")
                    for effect in event["effects"]:
                        self.store.save_effect(db, current_installation, internal_id, event, effect)
                try:
                    self.store.correct_execution(db, current_installation, frontier, state, internal_id, events=events)
                except CorrectionReviewRequired as error:
                    # RecoveryWorker dispatches previously committed work even
                    # after a failed read. Fence this sale durably before that
                    # retry, without claiming any new event or cursor coverage.
                    db.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "INSERT INTO IntegrationEffectWait SELECT effect_key,'CORRECTION_REVIEW',?,? "
                        "FROM IntegrationEffect WHERE delivery_id=? AND state<>'confirmed' "
                        "AND effect_key NOT IN (SELECT effect_key FROM IntegrationSuperseded) "
                        "ON CONFLICT(effect_key) DO UPDATE SET kind=excluded.kind,reason=excluded.reason",
                        (str(error), time.time(), delivery_id))
                    db.commit()
                    reviews.append(str(error))
                    continue
                self.store.apply_projection(db, current_installation, frontier, state)
                saved = db.execute(
                    """UPDATE IntegrationExecution SET cursor=? WHERE delivery_id=? AND cursor IS ?
                    AND EXISTS(SELECT 1 FROM DeliveryMapping
                        WHERE external_delivery_id=? AND internal_delivery_id=?)""",
                    (execution_end, delivery_id, cursor, delivery_id, internal_id),
                )
                if saved.rowcount != 1:
                    raise RecoveryBlocked("Execution checkpoint or mapping changed during recovery")
                db.execute("DELETE FROM IntegrationHistoryHold WHERE delivery_id=?", (delivery_id,))
                db.commit()
        if reviews:
            raise CorrectionReviewRequired("; ".join(reviews))
        # Admin cursor never claims conventional coverage. Each delivery has its own
        # execution checkpoint committed with events, consolidated state and outbox.
        with self.store.transaction() as db:
            self.store.bind_installation(db, current_installation)
            current_mappings = db.execute(
                "SELECT external_delivery_id,internal_delivery_id FROM DeliveryMapping"
            ).fetchall()
            if set(current_mappings) != set(mappings):
                raise RecoveryBlocked("Mapping set changed during recovery; retry at a new H")
            for event in admin_events:
                self.store.save_event(db, current_installation, event)
            db.execute(
                "UPDATE IntegrationScope SET admin_cursor=?,frontier=?",
                (admin_end, frontier),
            )
        return len(mappings)
