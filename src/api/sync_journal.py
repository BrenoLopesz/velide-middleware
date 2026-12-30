"""Transactional obligations shared by source ingestion, dispatch and ERP effects."""
import json
import time
import logging
import os
import uuid
from datetime import datetime
from typing import Dict, NamedTuple, Optional
from hashlib import sha256
from threading import RLock, Lock
from time import perf_counter
from contextlib import contextmanager, nullcontext

from api.sqlite_manager import SQLiteManager, DeliveryStatus
from api.native_lifecycle import DeliveryEvidence, delivery_evidence
from connectors.farmax.identity import normalize_farmax_id
from connectors.farmax.intake_window import local_cutoff
from api.source_payload import canonical_payload, comparable_payload, presale_seen, qualified_farmax, receipt_changes
from api import address_cases, farmax_reviews
from api.farmax_dispatch import decision, never_sent, park, recovery_matches, RECONCILE
from api.farmax_dispatch import collect_decisions, committed_decisions
from utils.sync_timing import timing
from connectors.farmax.errors import (FarmaxCheckoutPending, FarmaxDeliveryMissing, FarmaxEvidenceError,
                                      FarmaxMappingMissing)


_journal_locks: Dict[str, RLock] = {}
_journal_locks_guard = Lock()
_session = str(uuid.uuid4())


class AuditPage(NamedTuple):
    ids: frozenset
    after: str
    through: Optional[str]


class NativeReadPlan(NamedTuple):
    ids: list
    audit: Optional[AuditPage] = None


def _source_lock(path):
    with _journal_locks_guard:
        return _journal_locks.setdefault(os.path.normcase(os.path.abspath(path)), RLock())


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def projection_facts(state):
    facts = {key: state.get(key) for key in ("deliveryId", "deliveryStatus", "deleted", "heldAt", "retainedOutcome")}
    execution = state.get("execution")
    facts["execution"] = ({key: execution.get(key) for key in
                          ("id", "courierId", "startedAt", "completedAt")} if execution else None)
    return facts


def _route_target(effect):
    """Compare actual trip facts, not timestamp spelling or local courier links."""
    try:
        clocks = tuple(datetime.fromisoformat(effect[key].replace("Z", "+00:00")) if effect.get(key) else None
                       for key in ("started_at", "completed_at"))
    except (TypeError, ValueError, AttributeError):
        return None  # An invalid clock is never evidence of a correction.
    return effect["operation"], effect.get("execution_id"), effect.get("courier"), clocks


class SyncJournal:
    def __init__(self, path, scope, source_identity=None, source_timezone=None, ownership=None):
        self.path, self.scope = path, scope
        self.source_identity = source_identity
        self.source_timezone = source_timezone
        self.ownership = ownership
        self._effect_lock = _source_lock(path)
        self._live_turns = 0
        self._review_cursor = ""
        self._review_retry = {}
        self.farmax_since = None
        self.checkout_warning_minutes = 30
        self._farmax_holds = set()
        self.farmax_dispatch = None
        self.diagnostics = False
        self.profile = "native" if len(scope.split("|")) == 4 else "legacy"

    def prepare_farmax_intake(self):
        """Before starting any worker, fence discovery and pre-fix legacy receipts.

        The installed database records adoption in UTC. Use the Farmax local
        time of that first start, never the time of a subsequent restart: orders
        received during downtime must remain recoverable.
        """
        import pytz
        zone = pytz.timezone(self.source_timezone)
        with self._db() as db:
            row = db._get_conn().execute(
                "SELECT adopted_at FROM UpgradeInstallation WHERE id=1 AND scope=?", (self.scope,)
            ).fetchone()
            if not row or not row[0]:
                raise ValueError("Não foi possível determinar a data de início da integração Farmax.")
            self.farmax_since = local_cutoff(row[0], zone)
        if len(self.scope.split("|")) != 2:
            return  # Native history is recovered by its authoritative feed.

        # Include a crash between the ownership and journal commits. Never
        # erase a request, infer that it failed or cancel a remote delivery.
        self._drain_intake()
        with self._db() as db:
            # RC2 could queue a deletion while polling a mapping already
            # retired by 4.3.1. Do not resume that mutation on upgrade.
            dormant = self._rows(db._get_conn(), """SELECT o.internal_id FROM SyncOrders o
                JOIN DeliveryMapping m ON m.internal_delivery_id=o.internal_id
                    AND m.external_delivery_id=o.external_id
                WHERE o.scope=? AND o.payload IS NULL AND o.submission='IMPORTED'
                AND o.cancellation IN ('REQUESTED','CONFLICT') AND o.effect_authority IS NULL
                AND m.status IN (?,?)""", (DeliveryStatus.MISSING.value, DeliveryStatus.FAILED.value))
            self._farmax_holds.update(row["internal_id"] for row in dormant)
            rows = self._rows(db._get_conn(), """SELECT internal_id,payload,external_id,add_attempts
                FROM SyncOrders WHERE scope=? AND payload IS NOT NULL AND submission<>'TERMINAL'""")
        linked, attempted = len(dormant), 0
        for row in rows:
            payload = json.loads(row["payload"])
            context = payload.get("source_context") or {}
            # Original 4.3.1 mappings have no payload. Only examine Farmax
            # receipts, including RC2/RC3 queue entries that have no mapping.
            if not context and row["external_id"]:
                continue
            try:
                instant = datetime.fromisoformat(payload["createdAt"].replace("Z", "+00:00"))
                local = instant.astimezone(zone).replace(tzinfo=None) if instant.tzinfo else instant
                if local >= self.farmax_since and all(
                    datetime.fromisoformat(context[field]).date() >= self.farmax_since.date()
                    for field in ("delivery_date", "sale_date") if context.get(field)
                ):
                    continue
            except (KeyError, TypeError, ValueError, AttributeError):
                pass  # Unverifiable queued receipt: hold for review.
            self._farmax_holds.add(row["internal_id"])
            linked += int(bool(row["external_id"]))
            attempted += int(not row["external_id"] and bool(row["add_attempts"]))
        if self._farmax_holds:
            logging.getLogger(__name__).warning(
                "Farmax: confira os pedidos antigos no Velide antes de reenviar. "
                "%d pedidos antigos ou sem data em revisão; %d com vínculo no Velide; "
                "%d com tentativa sem confirmação.",
                len(self._farmax_holds), linked, attempted,
            )

    def owns(self, internal):
        return self.ownership is None or self.ownership.owns(internal)

    def _executable(self, internal):
        return internal not in self._farmax_holds and (
            self.ownership is None or self.ownership.executable(internal))

    def _owned_rows(self, rows, executable=False):
        if executable and self._farmax_holds:
            rows = [row for row in rows if row["internal_id"] not in self._farmax_holds]
        if self.ownership is None or not rows:
            return rows
        if not executable and len(rows) <= 500:
            owned = self.ownership.registry.owned_candidates(self.ownership.name, [r["internal_id"] for r in rows])
        else:
            owned = self.ownership.registry.owned_ids(self.ownership.name, executable)
        return [row for row in rows if row["internal_id"] in owned]

    def _drain_intake(self):
        if self.ownership is None:
            return
        for receipt in self.ownership.registry.receipts(self.ownership.name):
            # Replay the committed ledger snapshot, not a new scanner observation.
            # A business hold commits and drains; a failed transaction still stops us.
            self.accept(receipt["internal_id"], receipt["payload"], receipt["source_file"],
                        receipt["episode"], replay=receipt)

    @contextmanager
    def _db(self):
        # Serialize local invalidation with the final ERP check/write/commit.
        # Reentrant for repository branch checks on the same worker thread.
        start = time.monotonic()
        with self._effect_lock:
            if self.diagnostics:
                acquired = timing("journal.lock", start, profile=self.profile)
            with committed_decisions() as events, self._transaction_db() as db:
                if self.diagnostics:
                    ready = timing("sqlite.begin", acquired, profile=self.profile)
                yield db
                collect_decisions(db._get_conn(), events)
            if self.diagnostics:
                timing("sqlite.commit", ready, profile=self.profile)

    @contextmanager
    def _transaction_db(self):
        with SQLiteManager(self.path) as db:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            existing_scope = conn.execute("SELECT scope FROM SyncScope WHERE id=1").fetchone()
            if not existing_scope and len(self.scope.split("|")) == 4:
                import uuid
                for row in conn.execute("SELECT external_delivery_id FROM DeliveryMapping UNION ALL SELECT velide_id FROM DeliverymenMapping"):
                    try:
                        uuid.UUID(row[0])
                    except ValueError:
                        raise ValueError("Legacy mappings require a native migration manifest")
            conn.execute("INSERT OR IGNORE INTO SyncScope(id,scope) VALUES(1,?)", (self.scope,))
            bound = conn.execute("SELECT scope FROM SyncScope WHERE id=1").fetchone()[0]
            if bound != self.scope:
                raise ValueError("Database belongs to another endpoint/source; apply a migration manifest first")
            if self.source_timezone:
                import pytz
                pytz.timezone(self.source_timezone)
                previous_zone = conn.execute("SELECT source_timezone FROM SyncScope WHERE id=1").fetchone()[0]
                if previous_zone is not None and previous_zone != self.source_timezone:
                    raise ValueError("Bound source timezone changed; qualify original receipts offline")
                if previous_zone is None:
                    conn.execute("UPDATE SyncScope SET source_timezone=? WHERE id=1", (self.source_timezone,))
            if self.source_identity:
                previous = conn.execute("SELECT source_identity FROM SyncScope WHERE id=1").fetchone()[0]
                if previous != self.source_identity:
                    has_work = conn.execute("SELECT 1 FROM SyncOrders UNION ALL SELECT 1 FROM SyncSource UNION ALL SELECT 1 FROM DeliveryMapping LIMIT 1").fetchone()
                    if previous is not None or has_work:
                        raise ValueError("Physical source configuration is unverified or changed; qualify it in the offline migration manifest")
                    conn.execute("UPDATE SyncScope SET source_identity=? WHERE id=1", (self.source_identity,))
            yield db

    def _rows(self, conn, sql, args=()):
        cursor = conn.execute(sql, (self.scope,) + tuple(args))
        names = [field[0] for field in cursor.description]
        rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        if "projection_since" in names:
            for row in rows:
                if row.get("projection_blocker") == "CHECKOUT_PENDING":
                    row["checkout_warning_minutes"] = self.checkout_warning_minutes
                    row["source_timezone"] = self.source_timezone
        return rows

    def bind_farmax_branch(self, branch):
        with self._db() as db:
            conn = db._get_conn()
            bound = conn.execute("SELECT farmax_branch FROM SyncScope WHERE id=1").fetchone()[0]
            if bound == branch:
                return
            if bound is not None:
                raise ValueError("Farmax local branch changed; use a separately qualified source binding")
            from local_upgrade import adopt_observed_farmax_branch
            if adopt_observed_farmax_branch(conn, self.scope, branch):
                return
            rows = self._rows(conn,"SELECT payload FROM SyncOrders WHERE scope=?")
            contexts = [(json.loads(row["payload"] or "{}").get("source_context") or {}).get("branch_id") for row in rows]
            if contexts and any(value != branch for value in contexts):
                raise ValueError("Existing work has no verified branch provenance; qualify its branch offline")
            conn.execute("UPDATE SyncScope SET farmax_branch=? WHERE id=1",(branch,))

    def restore(self):
        self._drain_intake()
        with self._db() as db:
            conn = db._get_conn()
            # Preserve pre-upgrade identities, including unresolved MISSING/FAILED.
            for external, internal, status in db.get_all_deliveries():
                if len(self.scope.split("|")) == 4:
                    import uuid
                    try:
                        uuid.UUID(external)
                    except ValueError:
                        raise ValueError("Legacy delivery mapping requires a native migration manifest")
                state = "TERMINAL" if status in (DeliveryStatus.CANCELLED, DeliveryStatus.DELIVERED) else "IMPORTED"
                conn.execute("""INSERT OR IGNORE INTO SyncOrders
                    (scope, internal_id, external_id, submission) VALUES (?, ?, ?, ?)""",
                             (self.scope, internal, external, state))
            rows = self._owned_rows(self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=?"))
            for row in rows:
                if row["internal_id"] in self._farmax_holds:
                    row["historical_hold"] = True
            return rows

    def accept(self, internal_id, payload, source_file=None, episode=None, *, replay=None):
        conflict = False
        farmax = self.scope.split("|")[1:2] == ["Farmax"]
        if not farmax:
            episode = None
        raw_receipt = payload.get("createdAt")
        normalized = canonical_payload(payload, self.source_timezone, len(self.scope.split("|")) == 2)
        receipt = replay
        if self.ownership:
            receipt = receipt or self.ownership.registry.capture(
                internal_id, normalized, source_file, self.ownership.name, episode)
            if receipt["profile"] != self.ownership.name:
                # The receipt is durable in the common ledger and will be
                # drained by its owner's dispatcher, even if it is logged out.
                return {"internal_id": internal_id, "submission": "TERMINAL",
                        "cancellation": "NONE", "external_id": None, "source_review": None,
                        "skipped_backend": True}
            if farmax:
                payload, episode = receipt["payload"], receipt["episode"]
                if normalized.get("createdAt") != payload.get("createdAt"):
                    raw_receipt = payload.get("createdAt")
        with self._db() as db:
            conn = db._get_conn()
            zone = conn.execute("SELECT source_timezone FROM SyncScope WHERE id=1").fetchone()[0]
            allow_naive = len(self.scope.split("|")) == 2
            normalized = canonical_payload(payload, zone, allow_naive)
            conn.execute("""INSERT OR IGNORE INTO SyncOrders(scope,internal_id,payload,source_receipt_raw,farmax_episode)
                VALUES(?,?,?,?,?)""", (self.scope, internal_id, encode(normalized), raw_receipt, episode))
            # Restoration may supply the missing source snapshot, but never change
            # an already accepted payload or reset a tombstone.
            conn.execute("""UPDATE SyncOrders SET payload=? WHERE scope=? AND internal_id=?
                AND payload IS NULL""", (encode(normalized), self.scope, internal_id))
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            original = json.loads(row["payload"])
            before = comparable_payload(original, zone, allow_naive)
            after = comparable_payload(normalized, zone, allow_naive)
            changes = receipt_changes(before, after, internal_id, row["farmax_episode"], episode, farmax=farmax)
            if changes:
                conflict = True
                self._latch_source_review(conn, internal_id, {"kind": "SOURCE_CONFLICT",
                    **({"filename": source_file} if source_file else {}),
                    "changes": changes, "reader": self.ownership.name if self.ownership else "local",
                    "message": "Source payload conflicts with an already accepted order", "observed_payload": normalized})
            elif not farmax:
                conn.execute("UPDATE SyncOrders SET payload=?,source_receipt_raw=COALESCE(source_receipt_raw,?) WHERE scope=? AND internal_id=?",
                    (encode(canonical_payload(original, zone, allow_naive)), raw_receipt, self.scope, internal_id))
            if receipt and receipt["conflict"]:
                self._latch_source_review(conn, internal_id, dict(
                    receipt.get("evidence", {}), kind="SOURCE_CONFLICT", message=receipt["conflict"]))
                conflict = True
            if farmax:
                if presale_seen(original) or presale_seen(normalized) or (receipt and receipt["presale_observed"]):
                    conn.execute("UPDATE SyncOrders SET presale_observed=1 WHERE scope=? AND internal_id=? AND presale_observed=0",
                                 (self.scope, internal_id))
                conn.execute("UPDATE SyncSource SET resolved=1,last_error=NULL WHERE scope=? AND source_id=? AND resolved=0",
                             (self.scope, "farmax:" + internal_id))
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            if self.scope.split("|")[-1] == "CDS" or "|CDS|" in self.scope:
                from upgrade_cds import cds_upgrade_hold
                hold = cds_upgrade_hold(conn, self.scope, internal_id, source_file)
                if hold and not row["source_review"]:
                    self._latch_source_review(conn, internal_id, hold)
                    conn.execute("UPDATE SyncOrders SET submission='NEEDS_REVIEW' WHERE scope=? AND internal_id=?", (self.scope, internal_id))
                    row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
        # The hold must commit before the caller receives the conflict. Raising
        # inside the transaction would roll back the very protection required.
        if self.ownership:
            self.ownership.registry.recorded(self.ownership.name, internal_id, receipt["conflict"], receipt["revision"])
        if conflict and replay is None:
            raise ValueError("Source payload conflicts with an already accepted order; durable review hold recorded")
        return row

    def active_orders(self, changed=(), jobs=(), poll=True, audit=True):
        """Resolve hints locally. Never send a socket-supplied ID as a reference."""
        with self._db() as db:
            conn = db._get_conn()
            selected = {}
            for column, keys in (("internal_id", changed), ("job_id", jobs)):
                for start in range(0, len(keys), 500):
                    batch = keys[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    # Sort the bounded result locally: ORDER BY internal_id can
                    # make SQLite walk the entire scope for multiple job IDs.
                    rows = conn.execute(f"""SELECT internal_id FROM SyncOrders
                        WHERE scope=? AND {column} IN ({placeholders}) AND
                        (external_id IS NOT NULL OR (submission<>'TERMINAL' AND cancellation<>'ACKNOWLEDGED'))""",
                        (self.scope, *batch))
                    selected.update((key, None) for key in sorted(row[0] for row in rows))
            if poll:
                rows = conn.execute("""SELECT internal_id FROM SyncOrders WHERE scope=?
                    AND submission<>'TERMINAL' AND cancellation<>'ACKNOWLEDGED'
                    ORDER BY internal_id""", (self.scope,))
                selected.update((row[0], None) for row in rows)
            page = self._history_page(conn) if audit else None
            if page:
                selected.update((key, None) for key in sorted(page.ids))
            ids = list(selected)
            if self.ownership and ids:
                owned = self.ownership.registry.owned_candidates(self.ownership.name, ids)
                ids = [key for key in ids if key in owned]
            if page and page.ids.isdisjoint(ids):
                # Even a page made entirely of transferred orders must progress.
                self._save_history_page(conn, page)
                page = None
            return NativeReadPlan(ids, page)

    def _history_page(self, conn):
        # Bound both ends of the sweep: additions cannot postpone wraparound.
        row = conn.execute("""SELECT payload FROM SyncSource
            WHERE scope=? AND source_id='native-audit'""", (self.scope,)).fetchone()
        cursor = json.loads(row[0]) if row else {}
        after, through = cursor.get("after", ""), cursor.get("through")
        history = """SELECT internal_id FROM SyncOrders WHERE scope=?
            AND external_id IS NOT NULL AND (submission='TERMINAL' OR cancellation='ACKNOWLEDGED')"""
        if through is None:
            last = conn.execute(history + " ORDER BY internal_id DESC LIMIT 1", (self.scope,)).fetchone()
            if last is None:
                return None
            through = last[0]
        keys = [row[0] for row in conn.execute(history + """
            AND internal_id>? AND internal_id<=? ORDER BY internal_id LIMIT 100""",
            (self.scope, after, through))]
        if len(keys) < 100 or keys[-1] == through:
            return AuditPage(frozenset(keys), "", None)
        return AuditPage(frozenset(keys), keys[-1], through)

    def _save_history_page(self, conn, page):
        conn.execute("""INSERT INTO SyncSource(scope,source_id,payload,resolved)
            VALUES(?,'native-audit',?,1) ON CONFLICT(scope,source_id)
            DO UPDATE SET payload=excluded.payload""",
            (self.scope, encode({"after": page.after, "through": page.through})))

    def get_order(self, internal):
        with self._db() as db:
            rows = self._rows(db._get_conn(),"SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?",(internal,))
            return rows[0] if rows else None

    def bootstrap_status(self):
        with self._db() as db:
            row = db._get_conn().execute("SELECT payload FROM SyncSource WHERE scope=? AND source_id='native-bootstrap'", (self.scope,)).fetchone()
            return json.loads(row[0]) if row else {"after": "", "complete": False}

    def bootstrap_progress(self, after, complete):
        with self._db() as db:
            db._get_conn().execute("""INSERT INTO SyncSource(scope,source_id,payload,resolved) VALUES(?,'native-bootstrap',?,1)
                ON CONFLICT(scope,source_id) DO UPDATE SET payload=excluded.payload""",
                (self.scope, encode({"after": after, "complete": complete})))

    def native_recovery_ready(self):
        """Read bootstrap and feed recovery from one SQLite snapshot.

        Dirty work includes deferred retries and locally queued identities: an
        existing local row is not proof that its remote mapping was recovered.
        """
        with self._db() as db:
            row = db._get_conn().execute("""
                SELECT source.payload, feed.scope, feed.resync_boundary,
                       EXISTS(SELECT 1 FROM SyncDirtyOrders WHERE scope=?)
                FROM SyncSource AS source
                LEFT JOIN SyncRemoteFeed AS feed ON feed.scope=source.scope
                WHERE source.scope=? AND source.source_id='native-bootstrap'
            """, (self.scope, self.scope)).fetchone()
            return bool(row and json.loads(row[0])["complete"]
                        and row[1] is not None and row[2] is None and not row[3])

    def feed_status(self):
        with self._db() as db:
            rows = self._rows(db._get_conn(), "SELECT * FROM SyncRemoteFeed WHERE scope=?")
            return dict(rows[0], initialized=True) if rows else {
                "cursor": "0", "resync_after": None, "resync_boundary": None, "initialized": False}

    def accept_change_page(self, page):
        """Advance only with durable work. Transport delivery is not an ACK."""
        from api.native_change_contract import validate_change_page
        validate_change_page(page)
        with self._db() as db:
            conn = db._get_conn()
            conn.execute("INSERT OR IGNORE INTO SyncRemoteFeed(scope) VALUES(?)", (self.scope,))
            cursor, boundary = conn.execute("SELECT cursor,resync_boundary FROM SyncRemoteFeed WHERE scope=?", (self.scope,)).fetchone()
            initial = page["afterSequence"] is None and cursor == "0" and page["resyncRequired"]
            if boundary is not None or (page["afterSequence"] != cursor and not initial):
                return False
            if page["resyncRequired"]:
                conn.execute("UPDATE SyncRemoteFeed SET resync_after='',resync_boundary=? WHERE scope=?",
                             (page["headSequence"], self.scope))
                # Include retained local identities missing from enumeration.
                # Unknown absence is reconciled explicitly, never cancellation.
                invalidation = "resync:" + str(uuid.uuid4())
                tail = self._dirty_tail(conn)
                conn.execute("""INSERT OR IGNORE INTO SyncDirtyOrders(scope,internal_id,revision,invalidation,queue_position)
                    SELECT scope,internal_id,COALESCE(remote_revision,'0'),?,rowid+? FROM SyncOrders
                    WHERE scope=? AND external_id IS NOT NULL""", (invalidation, tail, self.scope))
                conn.execute("UPDATE SyncDirtyOrders SET invalidation=?,retry_at=0 WHERE scope=?",
                             (invalidation, self.scope))
                self._invalidate_effects(conn, None)
                return True
            for event in page["events"]:
                internal, revision = event["externalOrderId"], event["revision"]
                # Source/job bookkeeping can change without a history revision
                # bump. A new feed cursor still requires a read in that case.
                conn.execute("""INSERT INTO SyncDirtyOrders(scope,internal_id,revision,invalidation,queue_position) VALUES(?,?,?,?,?)
                    ON CONFLICT(scope,internal_id) DO UPDATE SET
                    revision=CAST(MAX(CAST(SyncDirtyOrders.revision AS INTEGER),CAST(excluded.revision AS INTEGER)) AS TEXT),
                    invalidation=excluded.invalidation,retry_at=0""",
                    (self.scope, internal, revision, "event:" + event["sequence"], self._dirty_tail(conn)+1))
                self._invalidate_effects(conn, internal)
            conn.execute("UPDATE SyncRemoteFeed SET cursor=? WHERE scope=?", (page["eventSequence"], self.scope))
            return bool(page["events"])

    def dirty_orders(self, due_only=False):
        with self._db() as db:
            return self._rows(db._get_conn(), "SELECT internal_id FROM SyncDirtyOrders WHERE scope=?" +
                              (" AND retry_at<=?" if due_only else "") + " ORDER BY queue_position,internal_id LIMIT 100",
                              (time.time(),) if due_only else ())

    def _dirty_tail(self, conn):
        return conn.execute("SELECT COALESCE(MAX(queue_position),0) FROM SyncDirtyOrders WHERE scope=?",
                            (self.scope,)).fetchone()[0]

    def claim_dirty_orders(self):
        """Reserve a fair retry turn before HTTP, including missing/failed reads."""
        with self._db() as db:
            conn = db._get_conn()
            now = time.time()
            rows = self._rows(conn, """SELECT D.internal_id,D.invalidation,
                O.cancellation,O.cancellation_request_id,O.effect_generation
                FROM SyncDirtyOrders D LEFT JOIN SyncOrders O
                ON O.scope=D.scope AND O.internal_id=D.internal_id WHERE D.scope=?
                AND D.retry_at<=? ORDER BY D.queue_position,D.internal_id LIMIT 100""", (now,))
            tail = self._dirty_tail(conn)
            for position, row in enumerate(rows, tail+1):
                # Move a served order to the tail independently of wake-up time.
                # Repeated notifications retain its place instead of jumping ahead.
                conn.execute("""UPDATE SyncDirtyOrders SET retry_at=?,attempts=attempts+1,queue_position=?
                    WHERE scope=? AND internal_id=?""", (now+30, position, self.scope, row["internal_id"]))
            return rows

    def resync_progress(self, boundary, after, complete):
        with self._db() as db:
            conn = db._get_conn()
            if complete:
                conn.execute("""UPDATE SyncRemoteFeed SET cursor=?,resync_after=NULL,resync_boundary=NULL
                    WHERE scope=? AND resync_boundary=?""", (boundary, self.scope, boundary))
            else:
                conn.execute("UPDATE SyncRemoteFeed SET resync_after=? WHERE scope=? AND resync_boundary=?",
                             (after, self.scope, boundary))

    def freeze_request(self, internal_id, request):
        with self._db() as db:
            conn = db._get_conn()
            conn.execute("UPDATE SyncOrders SET request=? WHERE scope=? AND internal_id=? AND request IS NULL",
                         (encode(request), self.scope, internal_id))
            return self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]

    def _native_cds(self):
        parts = self.scope.split("|")
        return len(parts) == 4 and parts[1] == "CDS"

    def _cds_delete_ready(self, conn, row):
        """Check both at claim and immediately before native transport."""
        request = row["cancellation_request_id"]
        if (
            row["source_review"]
            or row["authority_conflict_revision"] is not None
            or row["submission"] == "TERMINAL"
            or not isinstance(request, str)
            or not request.strip()
            or len(request) > 200
        ):
            return False
        remote = json.loads(row["remote_state"] or "{}")
        status = remote.get("deliveryStatus")
        disposition = remote.get("cancellation")
        if (
            remote.get("found") is False
            or remote.get("retainedOutcome")
            or remote.get("heldAt")
            or remote.get("code") == "UNRESOLVED_HISTORY"
            or remote.get("cancellationRequestId") not in (None, request)
            or remote.get("deleted")
            or status in ("CANCELLED", "COMPLETED", "INDETERMINATE")
            or disposition not in (None, "NONE", "REQUESTED")
        ):
            return False
        # A previous version could invent 'legacy' on claim. Require positive
        # evidence of that precise outstanding receipt before ever retrying it.
        recovered = row["cancellation_evidence"] == "RECOVERED_UNKNOWN"
        if (request == "legacy" or recovered or disposition == "REQUESTED") and (
            disposition != "REQUESTED"
            or remote.get("cancellationRequestId") != request
            or remote.get("externalOrderId") != row["internal_id"]
            or remote.get("found") is not True
            or remote.get("jobId") != row["job_id"]
            or remote.get("deliveryId") != row["external_id"]
            or (row["external_id"] and status not in ("PENDING", "IN_TRANSIT"))
            or remote.get("deleted") is not False
            or remote.get("revision") is None
            or remote["revision"] != row["remote_revision"]
        ):
            return False
        key = (self.scope, row["internal_id"])
        blocked = conn.execute(
            """SELECT 1 FROM SyncDirtyOrders WHERE scope=? AND internal_id=?
               UNION ALL SELECT 1 FROM SyncCancellationReceipts
               WHERE scope=? AND internal_id=? AND request_id=? LIMIT 1""",
            (*key, *key, request),
        ).fetchone()
        return blocked is None

    def claim(self, native=False, ready=None):
        self._drain_intake()
        with self._db() as db:
            conn = db._get_conn()
            rows = self._rows(conn, """SELECT * FROM SyncOrders WHERE scope=? AND retry_at<=?
                AND cancellation IN ('NONE','REQUESTED') AND submission<>'TERMINAL'
                AND NOT EXISTS (SELECT 1 FROM SyncAddressCases c JOIN DeliveryMapping m
                    ON m.internal_delivery_id=c.internal_id WHERE c.scope=SyncOrders.scope
                    AND c.internal_id=SyncOrders.internal_id AND SyncOrders.external_id IS NULL)
                AND ((cancellation='REQUESTED' AND (external_id IS NOT NULL OR ? OR
                     (request IS NOT NULL AND payload IS NOT NULL AND submission IN ('SUBMITTING','RETRY','NEEDS_REVIEW'))))
                     OR (cancellation='NONE' AND submission IN ('QUEUED','SUBMITTING','RETRY')
                         AND payload IS NOT NULL AND source_review IS NULL))
                ORDER BY rowid""", (time.time(), native))
            rows = self._owned_rows(rows, executable=True)
            # The dispatcher can lose recovery readiness while queued behind
            # another journal writer. Recheck under the lock before claiming.
            if not rows or (ready is not None and not ready()):
                return None
            for row in rows:
                if self.farmax_dispatch and row["source_review"]:
                    continue  # Do not cancel a different sale after an identity conflict.
                row["operation"] = "DELETE" if row["cancellation"] == "REQUESTED" and (row["external_id"] or native) else "ADD"
                if (
                    row["operation"] == "DELETE"
                    and self._native_cds()
                    and not self._cds_delete_ready(conn, row)
                ):
                    continue
                if self.farmax_dispatch and row["operation"] == "ADD":
                    if self.farmax_dispatch.reserve(conn, row):
                        return address_cases.for_dispatch(conn, row)
                    continue
                break
            else:
                return None
            if native and row["operation"] == "DELETE" and not row["cancellation_request_id"]:
                row["cancellation_request_id"] = "legacy"
                row["cancellation_evidence"] = row["cancellation_evidence"] or "RECOVERED_UNKNOWN"
                conn.execute("""UPDATE SyncOrders SET cancellation_request_id=?,cancellation_evidence=?
                    WHERE scope=? AND internal_id=?""",
                    (row["cancellation_request_id"], row["cancellation_evidence"], self.scope, row["internal_id"]))
            conn.execute("""UPDATE SyncOrders SET attempts=attempts+1,
                submission=CASE WHEN ?='ADD' THEN 'SUBMITTING' ELSE submission END
                WHERE scope=? AND internal_id=?""", (row["operation"], self.scope, row["internal_id"]))
            row["attempts"] += 1
            counter = "delete_attempts" if row["operation"] == "DELETE" else "add_attempts"
            conn.execute("UPDATE SyncOrders SET " + counter + "=" + counter + "+1 WHERE scope=? AND internal_id=?", (self.scope, row["internal_id"]))
            return address_cases.for_dispatch(conn, row) if row["operation"] == "ADD" else row

    def dispatch_is_current(self, internal, attempt, operation):
        if not self._executable(internal):
            return False
        with self._db() as db:
            rows = self._rows(db._get_conn(),"SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?",(internal,))
            if not rows or rows[0]["attempts"] != attempt:
                return False
            row = rows[0]
            if operation == "DELETE":
                if self._native_cds():
                    return (
                        row["cancellation"] == "REQUESTED"
                        and self._cds_delete_ready(db._get_conn(), row)
                    )
                return row["cancellation"] == "REQUESTED" and not (self.farmax_dispatch and row["source_review"])
            if db._get_conn().execute("""SELECT 1 FROM SyncAddressCases c JOIN DeliveryMapping m
                    ON m.internal_delivery_id=c.internal_id WHERE c.scope=? AND c.internal_id=?""",
                    (self.scope, internal)).fetchone():
                return False
            recovery = (len(self.scope.split("|")) == 2 and row["cancellation"] == "REQUESTED"
                        and row["request"] is not None)
            return row["submission"] == "SUBMITTING" and (row["cancellation"] == "NONE" or recovery) and row["source_review"] is None and row["external_id"] is None and row["job_id"] is None

    def imported(self, internal_id, external_id):
        with self._db() as db:
            conn = db._get_conn()
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            if row["cancellation"] == "ACKNOWLEDGED" or row["submission"] == "TERMINAL":
                return False
            if row["external_id"] and row["external_id"] != external_id:
                raise ValueError("Conflicting remote delivery mapping")
            conn.execute("""UPDATE SyncOrders SET external_id=?, submission='IMPORTED',
                dispatch_state=CASE WHEN dispatch_state IS NOT NULL THEN 'CONFIRMED' END,
                dispatch_reason=NULL,retry_at=0,last_error=NULL WHERE scope=? AND internal_id=?""",
                         (external_id, self.scope, internal_id))
            existing = db.get_delivery_by_internal_id(internal_id)
            if existing and existing[0] != external_id:
                raise ValueError("Conflicting remote delivery mapping")
            if not existing and not db.add_delivery_mapping(external_id, internal_id, DeliveryStatus.ADDED):
                raise RuntimeError("Could not persist delivery mapping")
            if row["dispatch_state"] and row["dispatch_state"] != "CONFIRMED":
                decision(conn, self.scope, internal_id, "CONFIRMED", outcome="LINK", attempt=row["attempts"])
        return external_id

    def accepted_job(self, internal_id, job_id, attempt=None):
        with self._db() as db:
            result = db._get_conn().execute("""UPDATE SyncOrders SET job_id=?,submission='ACCEPTED',last_error=NULL,retry_at=0,
                dispatch_state=CASE WHEN dispatch_state IS NOT NULL THEN 'CONFIRMED' END,dispatch_reason=NULL
                WHERE scope=? AND internal_id=? AND external_id IS NULL AND submission<>'TERMINAL'
                AND cancellation<>'ACKNOWLEDGED' AND (? IS NULL OR attempts=?)
                AND (dispatch_state IS NULL OR dispatch_state='TRANSMITTING')""",
                (job_id, self.scope, internal_id, attempt, attempt))
            if result.rowcount == 1 and self.farmax_dispatch:
                decision(db._get_conn(), self.scope, internal_id, "CONFIRMED", outcome="JOB", attempt=attempt)
            return result.rowcount == 1

    @staticmethod
    def address_rejected(row):
        # Never replay a rejected ADD to discover an ID for cancellation.
        # A timeout, including one that exhausted its budget, is different.
        return not row["job_id"] and bool(address_cases.rejection(row))

    def _refused_or_unsent_correction(self, conn, row):
        # A queued correction can have many historical attempts and a request
        # from the refusal. No response is outstanding for that refusal.
        return self.address_rejected(row) or (
            row["submission"] == "QUEUED" and not row["add_attempts"]
            and conn.execute("""SELECT 1 FROM SyncAddressCases
                WHERE scope=? AND internal_id=? AND corrected_request IS NOT NULL""",
                (self.scope, row["internal_id"])).fetchone() is not None)

    def needs_review(self, internal_id, operation, error, attempt=None, code=None):
        """Return the committed outcome, including any concurrent cancellation or source hold."""
        if code:
            error = encode({"code": code, "message": error})
        with self._db() as db:
            conn = db._get_conn()
            result = conn.execute("""UPDATE SyncOrders SET last_error=?,
                submission=CASE WHEN ?='ADD' THEN 'NEEDS_REVIEW' ELSE submission END,
                cancellation=CASE WHEN ?='DELETE' OR (?='ADD' AND cancellation='REQUESTED') THEN 'CONFLICT' ELSE cancellation END
                WHERE scope=? AND internal_id=? AND submission<>'TERMINAL' AND cancellation<>'ACKNOWLEDGED'
                AND (? IS NULL OR attempts=?) AND (?<>'ADD' OR (external_id IS NULL AND job_id IS NULL))""",
                (error, operation, operation, operation, self.scope, internal_id, attempt, attempt, operation))
            if result.rowcount != 1:
                return None
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            if operation == "ADD" and row["dispatch_state"] == "TRANSMITTING":
                conn.execute("UPDATE SyncOrders SET dispatch_state='REFUSED' WHERE scope=? AND internal_id=?",
                             (self.scope, internal_id))
                row["dispatch_state"] = "REFUSED"
                decision(conn, self.scope, internal_id, "REFUSED", code=code, attempt=attempt)
            address_cases.observe(conn, row)
            return row

    def address_history(self):
        with self._db() as db:
            return address_cases.cases(self, db._get_conn())

    def review_inbox(self):
        return self.review_snapshot()[0]

    def review_snapshot(self, include_history=True):
        with self._db() as db:
            conn = db._get_conn()
            scan = self._rows(conn, "SELECT * FROM SyncFarmaxScans WHERE scope=?")
            rows = address_cases.cases(self, conn, include_history=include_history)
            rows.extend(farmax_reviews.cases(self, conn, include_history))
            return rows, scan[0] if scan else {}

    def save_notices(self, notices):
        with self._db() as db:
            db._get_conn().execute("""INSERT INTO SyncFarmaxScans(scope,notices) VALUES(?,?)
                ON CONFLICT(scope) DO UPDATE SET notices=excluded.notices""", (self.scope, encode(notices)))

    def restore_problem(self, internal, error):
        """Hydration may fail before any request to update the ERP."""
        with self._db() as db:
            conn = db._get_conn()
            if not conn.execute("""SELECT 1 FROM SyncOrders WHERE scope=? AND internal_id=?
                    AND external_id IS NOT NULL AND cancellation='NONE'""", (self.scope, internal)).fetchone():
                return True
            issue = farmax_reviews.source_reason({"message": str(error)})
            if issue == "HEADER":
                farmax_reviews.require_proof(conn, self.scope, internal)
                # Hydration reads no removal log. Keep stronger evidence from
                # a complete status poll until a comparable read replaces it.
                prior = conn.execute("""SELECT evidence FROM SyncFarmaxReviews
                    WHERE scope=? AND internal_id=? AND reason='READ'""", (self.scope, internal)).fetchone()
                if prior and json.loads(prior[0]).get("issue") == "REMOVED":
                    return False
            return farmax_reviews.record(conn, self.scope, internal, "READ", issue=issue)

    def mark_review(self, internal, reason, version, reviewed):
        with self._db() as db:
            conn = db._get_conn()
            farmax_reviews.mark(self, conn, internal, reason, version, reviewed)
            decision(conn, self.scope, internal, "REVIEWED" if reviewed else "REOPENED", reason=reason)

    def scan_completed(self, recheck=True):
        with self._db() as db:
            farmax_reviews.scanned(db._get_conn(), self.scope)
        if recheck and self.farmax_dispatch and self.profile == "native":
            self._recheck_linked_hold()

    def _recheck_linked_hold(self):
        """At most one read per completed scan for pre-upgrade writer holds.

        Never release conflicting intake receipts, financial guards, ambiguous
        branches, changed customers/dates, cancellation or remote identity holds.
        """
        with self._db() as db:
            conn = db._get_conn()
            candidates = self._rows(conn, """SELECT o.* FROM SyncOrders o
                WHERE scope=? AND source_review IS NOT NULL AND external_id IS NOT NULL
                AND cancellation='NONE' AND authority_conflict_revision IS NULL
                AND internal_id>? ORDER BY internal_id LIMIT 1""", (self._review_cursor,))
            if not candidates:
                self._review_cursor = ""
                return
            row = candidates[0]
            internal = self._review_cursor = row["internal_id"]
            review = json.loads(row["source_review"])
            if (not farmax_reviews.recoverable_writer_hold(review) or not self._executable(internal)
                    or time.monotonic() < self._review_retry.get(internal, 0)):
                return
            remote = json.loads(row["remote_state"] or "{}")
            if (row["remote_revision"] is None or not remote.get("found") or remote.get("deleted")
                    or remote.get("deliveryStatus") not in ("PENDING", "IN_TRANSIT", "COMPLETED")
                    or self._next_ready(conn, 0, report=False)):
                return
            if not conn.execute("""SELECT 1 FROM SyncEffects WHERE scope=? AND internal_id=? AND sequence=?
                    AND state='SUPERSEDED' AND effect_key='projection'""",
                    (self.scope, internal, review["effect_sequence"])).fetchone():
                return
            proof = self._link_proof(conn, internal, row)
            if not proof:
                return
            proof.update(source_context=proof["_linked_source"], farmax_episode=row["farmax_episode"])
            self._review_retry[internal] = time.monotonic() + 60
        try:
            if not self.farmax_dispatch.repository.verify_linked_sale(internal, proof):
                return
        except (ValueError, TypeError, KeyError):
            return
        with self._db() as db:
            conn = db._get_conn()
            if not self._executable(internal) or not self._link_proof(conn, internal, row):
                return
            result = conn.execute("""UPDATE SyncOrders SET source_review=NULL,last_error=NULL,farmax_reverify=1,
                projection_outcome='PENDING',projection_reason=NULL,effect_authority=NULL,
                effect_generation=effect_generation+1 WHERE scope=? AND internal_id=? AND source_review=?
                AND effect_generation=? AND external_id=? AND cancellation='NONE' AND payload=?
                AND farmax_episode IS ? AND remote_revision IS ?
                AND authority_conflict_revision IS NULL AND NOT EXISTS (SELECT 1 FROM SyncDirtyOrders
                    WHERE scope=SyncOrders.scope AND internal_id=SyncOrders.internal_id)""",
                (self.scope, internal, row["source_review"], row["effect_generation"], row["external_id"],
                 row["payload"], row["farmax_episode"], row["remote_revision"]))
            if result.rowcount:
                # Fence ordinary reads already in flight. Only a feed worker
                # claiming this obligation after commit can authorize a write.
                conn.execute("""INSERT INTO SyncDirtyOrders(scope,internal_id,revision,invalidation,queue_position)
                    VALUES(?,?,?,?,?)""", (self.scope, internal, row["remote_revision"],
                                          "recheck:" + str(uuid.uuid4()), self._dirty_tail(conn) + 1))
                self._review_retry.pop(internal, None)
                decision(conn, self.scope, internal, "SOURCE_REVERIFIED", outcome="AWAIT_REMOTE")

    @staticmethod
    def _link_proof(conn, internal, row):
        original = json.loads(row["payload"] or "{}")
        if (not row["external_id"] or not qualified_farmax(original, internal)
                or not isinstance(original.get("address"), str)
                or "address" not in original["source_context"]
                or not conn.execute("""SELECT 1 FROM DeliveryMapping
                    WHERE internal_delivery_id=? AND external_delivery_id=?""",
                    (internal, row["external_id"])).fetchone()):
            return {}
        remote = json.loads(row["remote_state"] or "{}")
        if remote and (not remote.get("found") or remote.get("deliveryId") != row["external_id"]
                       or not recovery_matches(row, remote, verify_link=True)):
            return {}
        current = remote.get("currentAddress") if remote.get("deliveryId") == row["external_id"] else None
        return {"_linked_source": original["source_context"], "_destination": original["address"],
                "_current_destination": current, "_neighbourhood": original.get("neighbourhood"),
                "_reverify": bool(row["farmax_reverify"])}

    def review_address(self, internal, version, reviewed):
        with self._db() as db:
            conn = db._get_conn()
            row = address_cases.checked(self, conn, internal, version, "PENDING" if reviewed else "REVIEWED")
            conn.execute("UPDATE SyncAddressCases SET reviewed=?,version=version+1 WHERE scope=? AND internal_id=?",
                         (reviewed, self.scope, internal))
            address_cases.event(conn, row, "REVIEWED" if reviewed else "REOPENED")

    def check_delivery_link(self, case, repository, delivery_id=None):
        """Read-only preflight. Only native_states may commit a link or enqueue ERP work."""
        if case.get("address_reason") == address_cases.COVERAGE:
            return False
        internal = case["internal_id"]
        original, sale = address_cases.active_sale(case, repository)
        if original["source_context"].get("address") != sale.source_context["address"]:
            return False
        # Check after the Firebird read, outside its transaction. An intervening
        # review, cancellation, competing mapping or feed event invalidates the UI.
        with self._db() as db:
            conn = db._get_conn()
            current = address_cases.checked(self, conn, internal, case["version"], "PENDING")
            if (current["address_reason"] == address_cases.COVERAGE
                    or current["job_id"] != case["job_id"] or not current["job_id"]
                    or current["scope"] != case["scope"]
                    or conn.execute("SELECT 1 FROM SyncDirtyOrders WHERE scope=? AND internal_id=?",
                                    (self.scope, internal)).fetchone()):
                return False
            if delivery_id and conn.execute("SELECT 1 FROM DeliveryMapping WHERE external_delivery_id=?",
                                            (delivery_id,)).fetchone():
                return False
            return True

    def reread_address(self, internal, version, repository, confirmed=None):
        with self._db() as db:
            row = address_cases.checked(self, db._get_conn(), internal, version, "PENDING")
        # Firebird runs outside the local write lock. Confirm against another
        # fresh read and a second locked check of the same case version.
        payload = address_cases.edited_payload(row, repository)
        if confirmed is None:
            return payload
        if payload != confirmed:
            raise ValueError("Os dados mudaram no Farmax. Leia o endereço novamente.")
        with self._db() as db:
            address_cases.queue_correction(self, db._get_conn(), internal, version, payload)

    def _cds_cancellation(self, conn, row, state):
        """Recover only a server-issued receipt. Never synthesize a new intent."""
        internal, revision = row["internal_id"], state.get("revision")
        local, request = row["cancellation"], row["cancellation_request_id"]
        remote, remote_id = state["cancellation"], state.get("cancellationRequestId")
        if remote == "NONE" and remote_id is None:
            if local == "REQUESTED" and (
                not request
                or request == "legacy"
                or row["cancellation_evidence"] == "RECOVERED_UNKNOWN"
            ):
                return "CONFLICT"
            return local
        if (
            revision is None
            or not isinstance(remote_id, str)
            or not remote_id.strip()
            or len(remote_id) > 200
            or (request is not None and request != remote_id)
            or (row["job_id"] and row["job_id"] != state.get("jobId"))
            or (row["external_id"] and row["external_id"] != state.get("deliveryId"))
        ):
            return "CONFLICT"
        if not request:
            row["cancellation_request_id"] = remote_id
            evidence = row["cancellation_evidence"] or "RECOVERED_UNKNOWN"
            row["cancellation_evidence"] = evidence
            conn.execute(
                """UPDATE SyncOrders
                   SET cancellation_request_id=?,cancellation_evidence=?
                   WHERE scope=? AND internal_id=?""",
                (remote_id, evidence, self.scope, internal),
            )
        consumed = conn.execute(
            """SELECT 1 FROM SyncCancellationReceipts
               WHERE scope=? AND internal_id=? AND request_id=?
               AND disposition='SUPERSEDED'""",
            (self.scope, internal, remote_id),
        ).fetchone()
        if remote == "SUPERSEDED" or consumed is not None:
            self._cancellation_receipt(conn, row, "SUPERSEDED", revision)
            return "NONE"
        if remote == "ACKNOWLEDGED":
            if (
                state.get("deliveryId")
                and not state.get("deleted")
                and state.get("deliveryStatus") != "CANCELLED"
            ):
                return "CONFLICT"
            self._cancellation_receipt(conn, row, "ACKNOWLEDGED", revision)
            return "ACKNOWLEDGED"
        if remote != "REQUESTED" or state.get("retainedOutcome"):
            return "CONFLICT"
        if local in ("ACKNOWLEDGED", "CONFLICT"):
            return local
        return "REQUESTED"

    def native_states(self, states, farmax=True, dirty_claim=None, audit=None):
        """Commit accepted remote facts and their ERP obligations in one transaction."""
        cds = self._native_cds()
        if cds:
            farmax = False
        read_fences = {row["internal_id"]: row for row in dirty_claim or []}
        with self._db() as db:
            conn = db._get_conn()
            for state in states:
                internal = state["externalOrderId"]
                if self.ownership and not self.ownership.registry.adopt_remote(self.ownership.name, internal):
                    continue
                known = conn.execute("SELECT remote_revision,external_id FROM SyncOrders WHERE scope=? AND internal_id=?",
                                     (self.scope, internal)).fetchone()
                revision = state.get("revision")
                if revision is not None and (not isinstance(revision, str) or not revision or any(c not in "0123456789" for c in revision)):
                    raise ValueError("Invalid authoritative revision")
                transition = state.get("logisticsRevision")
                if transition is not None and (not isinstance(transition, str) or not transition.isascii()
                        or not transition.isdecimal() or revision is None or int(transition) > int(revision)):
                    raise ValueError("Invalid delivery transition revision")
                if known and known[0] is not None and (revision is None or int(revision) < int(known[0])):
                    continue
                read_fence = read_fences.get(internal, {})
                dirty = conn.execute("SELECT revision,invalidation FROM SyncDirtyOrders WHERE scope=? AND internal_id=?", (self.scope, internal)).fetchone()
                if dirty and (read_fence.get("invalidation") != dirty[1]
                              or revision is None or int(revision) < int(dirty[0])):
                    # Only the reader started for this invalidation can consume it.
                    # Periodic/bootstrap reads leave notified orders to the feed.
                    continue
                rechecking = dirty and dirty[1].startswith("recheck:")
                if (farmax and known and known[1] and (rechecking or (self.farmax_dispatch and state.get("deliveryId")))
                        and (not state["found"] or state.get("deliveryId") != known[1])):
                    self._latch_source_review(conn, internal, {
                        "kind": "REMOTE_IDENTITY", "revision": revision,
                        "message": "Confira o vínculo original da entrega no Velide com o suporte."})
                    conn.execute("DELETE FROM SyncDirtyOrders WHERE scope=? AND internal_id=?", (self.scope, internal))
                    continue
                if not state["found"]:
                    self._invalidate_effects(conn, internal)
                    conn.execute("UPDATE SyncOrders SET last_error='Remote reference unresolved',remote_state=?,remote_revision=COALESCE(?,remote_revision) WHERE scope=? AND internal_id=?",
                                 (encode(state), revision, self.scope, internal))
                    continue
                source, request = state.get("source"), state.get("request")
                if farmax and known and self.farmax_dispatch:
                    local = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal,))[0]
                    linked = bool(local["external_id"] and state.get("deliveryId") == local["external_id"])
                    if not recovery_matches(local, state, verify_link=linked):
                        self._latch_source_review(conn, internal, {
                            "kind": "REMOTE_IDENTITY", "revision": revision,
                            "message": "Não foi possível confirmar a identidade da venda no histórico do Velide."})
                        # This revision was inspected and durably held. Do not block
                        # recovery of unrelated orders behind the same feed entry.
                        conn.execute("DELETE FROM SyncDirtyOrders WHERE scope=? AND internal_id=?",
                                     (self.scope, internal))
                        continue
                payload = None
                if source and request:
                    payload = encode(canonical_payload({"internal_id": internal, "customerName": source["customerName"],
                        "customerContact": source.get("customerContact"), "address": request["rawAddress"],
                        "address2": request.get("rawComplemento"), "reference": request.get("rawReference"),
                        "neighbourhood": request.get("rawNeighbourhood"), "createdAt": request["createdAtIntent"],
                        "source_context": source.get("sourceContext")}))
                conn.execute("INSERT OR IGNORE INTO SyncOrders(scope,internal_id,payload,submission) VALUES(?,?,?,'ACCEPTED')",
                             (self.scope, internal, payload))
                row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal,))[0]
                external = state.get("deliveryId")
                if row["external_id"] and external and row["external_id"] != external:
                    raise ValueError("Native order mapping conflicts with local identity")
                submission = "IMPORTED" if external else "ACCEPTED"
                error = state.get("error")
                cancellation = row["cancellation"]
                remote_request = state.get("cancellationRequestId")
                if farmax and state["cancellation"] != "NONE" and not row["cancellation_request_id"]:
                    # Local loss/recovery must retry the original receipt, including
                    # older requests that used the server's reserved legacy key.
                    row["cancellation_request_id"] = remote_request or "legacy"
                    row["cancellation_evidence"] = row["cancellation_evidence"] or "RECOVERED_UNKNOWN"
                    conn.execute("""UPDATE SyncOrders SET cancellation_request_id=?,cancellation_evidence=?
                        WHERE scope=? AND internal_id=?""",
                        (row["cancellation_request_id"], row["cancellation_evidence"], self.scope, internal))
                same_request = (not row["cancellation_request_id"] or
                                (remote_request or "legacy") == row["cancellation_request_id"])
                consumed = farmax and conn.execute("""SELECT 1 FROM SyncCancellationReceipts
                    WHERE scope=? AND internal_id=? AND request_id=? AND disposition='SUPERSEDED'""",
                    (self.scope, internal, row["cancellation_request_id"])).fetchone() is not None
                observed_job = state.get("jobId")
                if cds:
                    cancellation = self._cds_cancellation(conn, row, state)
                    if cancellation == "CONFLICT":
                        observed_job = row["job_id"] or observed_job
                        error = error or "Confira o cancelamento no Velide."
                elif (cancellation == "NONE"
                        and state["cancellation"] in ("REQUESTED", "CONFLICT")
                        and (not farmax or (same_request and not consumed))):
                    cancellation = state["cancellation"]
                if state.get("importStatus") == "FAILED" and not external:
                    submission = "NEEDS_REVIEW"
                if state.get("retainedOutcome"):
                    submission = "NEEDS_REVIEW" if state["retainedOutcome"] == "UNKNOWN" else "TERMINAL"
                remote_terminal = state.get("deliveryStatus") == "CANCELLED" or state["deleted"]
                if farmax:
                    superseded = (state["cancellation"] == "SUPERSEDED" and same_request) or consumed
                    # V5 also acknowledged remote-only cancellation/deletion.
                    # Such rows migrate as "legacy", but have no server request
                    # receipt. Recover them only from a read started after the
                    # retained ACK, with no intervening local invalidation/ACK.
                    legacy_restored = (cancellation == "ACKNOWLEDGED"
                        and row["cancellation_request_id"] == "legacy"
                        and state["cancellation"] == "NONE" and remote_request is None
                        and external and not remote_terminal and revision is not None
                        and state.get("deliveryStatus") in ("PENDING", "IN_TRANSIT", "COMPLETED")
                        and read_fence.get("cancellation") == "ACKNOWLEDGED"
                        and read_fence.get("cancellation_request_id") == "legacy"
                        and read_fence.get("effect_generation") == row["effect_generation"])
                    superseded = superseded or legacy_restored
                    if cancellation == "ACKNOWLEDGED" and external and not remote_terminal and not superseded:
                        # An ACK carries no history revision. A read newer than
                        # our last snapshot can still have started before that
                        # ACK. Keep the request closed without a matching receipt
                        # or the legacy post-ACK fence, retaining dirty work.
                        continue
                    if superseded:
                        self._cancellation_receipt(conn, row, "SUPERSEDED", revision)
                        if cancellation != "NONE":
                            # Fence a response that was already on its way.
                            conn.execute("UPDATE SyncOrders SET attempts=attempts+1 WHERE scope=? AND internal_id=?", (self.scope, internal))
                        cancellation = "NONE"
                    if remote_terminal or (state["cancellation"] == "ACKNOWLEDGED" and not external):
                        submission = "TERMINAL"
                    if state["cancellation"] == "ACKNOWLEDGED" and row["cancellation_request_id"] and same_request and not consumed:
                        self._cancellation_receipt(conn, row, "ACKNOWLEDGED", revision)
                        if remote_terminal or not external:
                            cancellation = "ACKNOWLEDGED"
                elif (state["cancellation"] == "ACKNOWLEDGED" and not external) or remote_terminal:
                    submission, cancellation = "TERMINAL", "ACKNOWLEDGED"
                if cds and row["cancellation"] == "REQUESTED" and (
                    cancellation != "REQUESTED"
                ):
                    # Invalidate workers already past preflight.
                    conn.execute(
                        """UPDATE SyncOrders SET attempts=attempts+1
                           WHERE scope=? AND internal_id=?""",
                        (self.scope, internal),
                    )
                if external:
                    existing = db.get_delivery_by_internal_id(internal)
                    if existing and existing[0] != external:
                        raise ValueError("Migrate legacy delivery mappings before enabling native synchronization")
                    if not existing and not db.add_delivery_mapping(external, internal, DeliveryStatus.ADDED):
                        raise RuntimeError("Could not save native mapping")
                evidence = self._native_evidence(conn, row, state)
                if farmax:
                    error = self._accept_effect_authority(conn, row, state, cancellation, payload, evidence) or error
                elif cancellation == "NONE" and not row["source_review"]:
                    # CDS has no ERP projection. Keep declarations and unresolved
                    # trips visible on restart until a newer revision replaces them.
                    error = error or evidence.error
                    if evidence.status == DeliveryStatus.DELIVERED and not error:
                        submission = "TERMINAL"
                    if external:
                        mapped = evidence.status if not error else DeliveryStatus.ADDED
                        if mapped and (not existing or existing[1] != mapped):
                            conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?",
                                         (mapped.value, internal))
                if row["source_review"]:
                    error = json.loads(row["source_review"]).get("message") or "Source review is required"
                if farmax and self._completion_observed(conn, internal):
                    submission = "TERMINAL"
                if (farmax and not external and state.get("importStatus") == "FAILED"
                        and (row["submission"] != "NEEDS_REVIEW" or row["job_id"] != state.get("jobId")
                             or json.loads(row["remote_state"] or "{}").get("code") != state.get("code"))):
                    decision(conn, self.scope, internal, "REFUSED", outcome="JOB_FAILED", attempt=row["attempts"])
                elif farmax and ((external and not row["external_id"]) or
                                 (row["dispatch_state"] and row["dispatch_state"] != "CONFIRMED")):
                    decision(conn, self.scope, internal, "CONFIRMED", outcome="LINK" if external else "REMOTE_STATE",
                             attempt=row["attempts"], revision=revision)
                conn.execute("""UPDATE SyncOrders SET submission=?,cancellation=?,external_id=COALESCE(?,external_id),
                    dispatch_state=CASE WHEN dispatch_state IS NOT NULL THEN 'CONFIRMED' END,dispatch_reason=NULL,
                    job_id=COALESCE(?,job_id),payload=COALESCE(payload,?),remote_state=?,remote_revision=COALESCE(?,remote_revision),last_error=? WHERE scope=? AND internal_id=?""",
                    (submission, cancellation, external, observed_job, payload,
                     encode(state), revision, error, self.scope, internal))
                if (remote_terminal or cancellation == "ACKNOWLEDGED") and submission == "TERMINAL":
                    conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?",
                                 (DeliveryStatus.CANCELLED.value, internal))
                elif farmax and external and state.get("deliveryStatus") == "PENDING":
                    conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?",
                                 (DeliveryStatus.ADDED.value, internal))
                conn.execute("DELETE FROM SyncDirtyOrders WHERE scope=? AND internal_id=? AND CAST(revision AS INTEGER)<=?",
                             (self.scope, internal, int(revision or "0")))
            references = [state["externalOrderId"] for state in states]
            if not references:
                return []
            placeholders = ",".join("?" for _ in references)
            rows = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id IN (" + placeholders + ")", references)
            for row in rows:
                address_cases.observe(conn, row)
            if audit is not None:
                # Earlier batches have committed. The last batch and the audit
                # boundary succeed together, independently of the feed cursor.
                self._save_history_page(conn, audit)
            return rows

    def _invalidate_effects(self, conn, internal):
        # The feed only withdraws permission to write. It supplies no evidence
        # that an observed item discrepancy or preserved local return is gone.
        where = "scope=?" if internal is None else "scope=? AND internal_id=?"
        args = (self.scope,) if internal is None else (self.scope, internal)
        conn.execute("""UPDATE SyncOrders SET effect_generation=effect_generation+1,effect_authority=NULL,
            projection_outcome=CASE WHEN projection_outcome IN ('PARTIAL','RETURN_PRESERVED')
                THEN projection_outcome ELSE 'PENDING' END,
            projection_reason=CASE WHEN projection_outcome IN ('PARTIAL','RETURN_PRESERVED') THEN projection_reason END,
            projection_blocker=NULL,projection_since=NULL WHERE """ + where, args)
        conn.execute("UPDATE SyncEffects SET state='SUPERSEDED' WHERE state='PENDING' AND " + where, args)

    def source_review(self, internal, evidence):
        with self._db() as db:
            conn = db._get_conn()
            self._latch_source_review(conn, internal, evidence)

    def _legacy_adopted(self, conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='UpgradeInstallation'").fetchone():
            return False
        return conn.execute("SELECT 1 FROM UpgradeInstallation WHERE id=1 AND scope=? AND legacy_adopted=1", (self.scope,)).fetchone() is not None

    def _presale_void(self, conn, row, evidence, previous):
        from api.farmax_progress import retained_presale_void

        if not (evidence["accepted"] and evidence["decision"] == "UNRESOLVED"
                and row["payload"] and not row["source_review"] and previous
                and all(item.get("pending_delivery") is True and item.get("status") == "I"
                        for item in evidence["items"])):
            return False
        if previous.get("presale_void") and previous["items"] == evidence["items"]:
            return True
        if previous == evidence:
            return False
        internal = row["internal_id"]
        if (row["cancellation"] != "NONE" or row["submission"] == "TERMINAL"
                or row["authority_conflict_revision"] or not self._executable(internal)):
            return False
        if row["effect_authority"]:
            authority = json.loads(row["effect_authority"])
            facts = authority.get("facts") or {}
            if (authority.get("blocked") or facts.get("deliveryStatus") != "PENDING"
                    or facts.get("execution") or facts.get("heldAt") or facts.get("retainedOutcome")):
                return False
        if row["external_id"] and not conn.execute("""SELECT 1 FROM DeliveryMapping
                WHERE internal_delivery_id=? AND external_delivery_id=? AND status=?""",
                (internal, row["external_id"], DeliveryStatus.ADDED.value)).fetchone():
            return False
        events = conn.execute("""SELECT evidence FROM SyncFarmaxEvents WHERE scope=? AND internal_id=?
            ORDER BY sequence DESC LIMIT 2""", (self.scope, internal))
        history = [json.loads(event[0]) for event in events]
        return bool(history and history[0] == previous and retained_presale_void(evidence, history))

    def record_farmax_batch(self, observations):
        """One bounded commit, preserving every transition and per-sale outcome."""
        results = []
        with self._db() as db:
            conn = db._get_conn()
            for internal, progress in observations:
                conn.execute("SAVEPOINT observation")
                try:
                    result = self.record_farmax_progress(internal, progress, batch_db=db)
                except (ValueError, KeyError, TypeError) as error:
                    conn.execute("ROLLBACK TO observation")
                    results.append((None, str(error)))
                else:
                    results.append((result, None))
                conn.execute("RELEASE observation")
        return results

    def record_farmax_progress(self, internal, progress, *, batch_db=None):
        from api.farmax_progress import ambiguous_positions, correlate_progress
        progress = dict(progress)
        observed = progress.pop("_logistics_read", None)
        internal = normalize_farmax_id(internal)
        with (nullcontext(batch_db) if batch_db is not None else self._db()) as db:
            conn = db._get_conn()
            rows = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal,))
            if not rows:
                return {"accepted": False, "request_cancel": False}
            row = rows[0]
            payload = json.loads(row["payload"] or "{}")
            previous = json.loads(row["farmax_progress"] or "{}")
            expected = json.loads(row["source_context"]) if row["source_context"] else payload.get("source_context")
            evidence = correlate_progress(internal, expected, previous, progress, self._legacy_adopted(conn))
            if (observed and evidence["accepted"] and evidence["decision"] == "ACTIVE"
                    and row["projection_outcome"] == "PENDING" and row["effect_authority"]):
                self._remember_local_baseline(conn, row, *observed)
            # Status can change before CONCLUIDO during checkout. Keep evidence
            # across snapshots and execution changes, separate from sale identity.
            if evidence["accepted"] and (
                    row["presale_observed"] or (expected or {}).get("presale_observed") or previous.get("presale_observed")
                    or row["projection_blocker"] == "CHECKOUT_PENDING"
                    or any(item["status"] in ("P", "E") for snapshot in (previous, evidence)
                           for item in snapshot.get("ledger", []))):
                evidence["presale_observed"] = True
            if self._presale_void(conn, row, evidence, previous):
                evidence.update(decision="CANCEL", presale_void=True,
                                reason="Pré-venda de entrega cancelada no Farmax antes da saída.")
            # The last observation can be a rejection. It interrupts the
            # cancellation sequence but must never replace the accepted ledger.
            latest = conn.execute(
                "SELECT sequence,evidence FROM SyncFarmaxEvents WHERE scope=? AND internal_id=? "
                "ORDER BY sequence DESC LIMIT 1", (self.scope, internal)
            ).fetchone()
            serialized = encode(evidence)
            changed = not latest or latest[1] != serialized
            if ((changed or row["farmax_reverify"]) and row["external_id"] and row["cancellation"] == "NONE"
                    and evidence["accepted"] and evidence["decision"] == "ACTIVE"):
                # Startup may have seen a missing header between two identical
                # polls. Only a verified projection may release the write fence.
                conn.execute("DELETE FROM SyncFarmaxReviews WHERE scope=? AND internal_id=? AND reason='READ'",
                             (self.scope, internal))
            if changed:
                conn.execute("INSERT INTO SyncFarmaxEvents(scope,internal_id,evidence) VALUES(?,?,?)", (self.scope, internal, serialized))
                if row["external_id"] and row["cancellation"] == "NONE":
                    if (evidence.get("read_issue") in ("CLOCKS", "DETAILS")
                            and any(item.get("status") in ("P", "E") for item in evidence.get("items", []))):
                        # Incomplete reads cannot authorize cancellation or
                        # refresh identity. They can still require checkout.
                        conn.execute("UPDATE SyncOrders SET presale_observed=1 WHERE scope=? AND internal_id=?",
                                     (self.scope, internal))
                    if evidence["decision"] != "CANCEL" and not (evidence["accepted"] and evidence["decision"] == "ACTIVE"):
                        issue = farmax_reviews.read_problem(evidence)
                        if issue in ("HEADER", "REMOVED"):
                            farmax_reviews.require_proof(conn, self.scope, internal)
                        if issue:
                            farmax_reviews.record(conn, self.scope, internal, "READ", issue=issue)
                # Failed observations don't erase the last complete item ledger.
                if evidence["accepted"]:
                    if row["projection_blocker"] == "CHECKOUT_PENDING" and evidence["decision"] == "ACTIVE":
                        conn.execute("""UPDATE SyncEffects SET retry_at=0 WHERE scope=? AND internal_id=?
                            AND state='PENDING' AND generation=?""", (self.scope, internal, row["effect_generation"]))
                    conn.execute("""UPDATE SyncOrders SET farmax_progress=?,presale_observed=MAX(presale_observed,?)
                        WHERE scope=? AND internal_id=?""",
                        (serialized, bool(evidence.get("presale_observed")), self.scope, internal))
                    # A full snapshot can refresh the current item set for a
                    # route audit even if cancellation still has unknown rows.
                    if (evidence["source_context"].get("delivery_date") is not None
                            and not ambiguous_positions(evidence, expected)):
                        conn.execute("UPDATE SyncOrders SET source_context=? WHERE scope=? AND internal_id=?", (encode(evidence["source_context"]), self.scope, internal))
            elif not evidence["accepted"]:
                conn.execute("UPDATE SyncFarmaxEvents SET repeats=repeats+1,last_seen=CURRENT_TIMESTAMP "
                             "WHERE sequence=?", (latest[0],))
            # Current item evidence lives in source_context and farmax_progress.
            # Never rewrite the intake receipt to make a later item set match it.
            items = evidence.get("items", [])
            refresh_dispatch = False
            if ((not row["source_review"] or farmax_reviews.recoverable_writer_hold(json.loads(row["source_review"])))
                    and not evidence["accepted"] and evidence.get("snapshot_complete")
                    and evidence.get("mismatch") in ("customer_id", "sale_date", "delivery_date", "branch_id", "sale_id")
                    and items and all(item.get("delivery_exists") is False for item in items)):
                # A missing courier is not the problem when the target no longer
                # exists and the remaining items contradict the retained sale.
                self._latch_source_review(conn, internal, {"kind": "SOURCE_CONFLICT",
                    "message": evidence["reason"], "mismatch": evidence["mismatch"], "delivery_missing": True})
                refresh_dispatch = True
            if changed and evidence["accepted"] and evidence["decision"] == "ACTIVE":
                if row["projection_blocker"] in farmax_reviews.READ_WAIT:
                    conn.execute("""UPDATE SyncEffects SET retry_at=0 WHERE scope=? AND internal_id=?
                        AND state='PENDING' AND generation=?""", (self.scope, internal, row["effect_generation"]))
                if row["dispatch_reason"] and row["submission"] in ("QUEUED", "ACCEPTED"):
                    conn.execute("UPDATE SyncOrders SET retry_at=0 WHERE scope=? AND internal_id=?", (self.scope, internal))
                if (row["projection_blocker"] == "RETURN_RECORDED" and items
                        and all(item.get("pending_delivery") for item in items)):
                    conn.execute("""UPDATE SyncEffects SET retry_at=0 WHERE scope=? AND internal_id=?
                        AND state='PENDING' AND generation=?""", (self.scope, internal, row["effect_generation"]))
            request_cancel = False
            conflict_payload = None
            if evidence["accepted"] and evidence["decision"] == "CANCEL":
                fingerprint = sha256(encode({"ledger": evidence.get("ledger"),
                    "incarnation": {key: evidence["source_context"].get(key) for key in
                                    ("branch_id", "sale_id", "customer_id", "sale_date", "sale_time")},
                    "removed": any(item.get("delivery_deleted") for item in evidence.get("items", []))}).encode("utf-8")).hexdigest()
                # One cancellation per observed source lifetime. Metadata or item
                # churn within a cancelled lifetime cannot override user restoration.
                if row["cancellation"] == "NONE" and row["cancellation_evidence"] is None:
                    unsent = never_sent(row)
                    disposition = "ACKNOWLEDGED" if unsent else "REQUESTED"
                    if self._refused_or_unsent_correction(conn, row):
                        disposition = "CONFLICT"
                    conn.execute("""UPDATE SyncOrders SET cancellation=?,cancellation_request_id=?,cancellation_evidence=?,
                        retry_at=0,add_attempts=CASE WHEN external_id IS NULL AND request IS NOT NULL THEN 0 ELSE add_attempts END
                        WHERE scope=? AND internal_id=?""",
                        (disposition, str(uuid.uuid4()), fingerprint, self.scope, internal))
                    self._invalidate_effects(conn, internal)
                    request_cancel = disposition != "CONFLICT"
                    if not request_cancel:
                        conflict_payload = payload
                        logging.getLogger(__name__).warning(
                            "Pedido %s: envio recusado por endereço inválido. Confira o cancelamento no Velide.", internal)
                elif row["cancellation"] == "REQUESTED":
                    request_cancel = True
            elif row["cancellation_evidence"] and evidence["accepted"] and evidence["decision"] == "ACTIVE":
                # A genuinely new cancellation after an observed active source
                # starts a new evidence lifetime; repeated C snapshots do not.
                conn.execute("UPDATE SyncOrders SET cancellation_evidence=NULL WHERE scope=? AND internal_id=? AND cancellation='NONE'",
                             (self.scope, internal))
            current_request = conn.execute("""SELECT cancellation_request_id,cancellation_evidence
                FROM SyncOrders WHERE scope=? AND internal_id=?""", (self.scope, internal)).fetchone()
        if changed:
            logger = logging.getLogger(__name__)
            if evidence.get("presale_void"):
                logger.info("Pedido %s: %s", internal, evidence["reason"])
            elif evidence["accepted"] and evidence.get("cancelled_items"):
                from utils.log_messages import cancellation_summary
                logger.info("Pedido %s: %s/%s itens cancelados (%.1f%%). %s", internal,
                            evidence["cancelled_items"], evidence["total_items"], evidence["percentage"],
                            "Cancelamento identificado no Farmax." if evidence["decision"] == "CANCEL" else "A entrega permanece ativa.",
                            extra=cancellation_summary(internal, evidence))
            elif evidence.get("decision") in ("UNRESOLVED", "REMOVAL_CANDIDATE") or not evidence["accepted"]:
                logger.warning("Pedido %s: %s", internal, evidence.get("reason"))
        return dict(evidence, changed=changed, request_cancel=request_cancel, conflict_payload=conflict_payload,
                    refresh_dispatch=refresh_dispatch,
                    external_id=row["external_id"],
                    cancellation_request_id=current_request[0], cancellation_evidence=current_request[1])

    def _latch_source_review(self, conn, internal, evidence):
        row = conn.execute("SELECT source_review FROM SyncOrders WHERE scope=? AND internal_id=?", (self.scope, internal)).fetchone()
        value = encode(evidence) if evidence else None
        if row and row[0] != value:
            if evidence and self.scope.split("|")[1:2] == ["Farmax"]:
                # Full conflicting receipts already live in the intake ledger.
                # Do not duplicate names or destination data in the decision log.
                decision(conn, self.scope, internal, "SOURCE_REVIEW", **{
                    key: evidence[key] for key in ("kind", "reader", "revision", "changes", "mismatch") if key in evidence})
                if row[0] and not farmax_reviews.recoverable_writer_hold(json.loads(row[0])):
                    return
            self._invalidate_effects(conn, internal)
            conn.execute("UPDATE SyncOrders SET source_review=?,last_error=? WHERE scope=? AND internal_id=?",
                         (value, evidence.get("message") if evidence else None, self.scope, internal))

    def _remember_local_baseline(self, conn, row, started, fields):
        # A callback from an older poll can arrive after the new route action.
        # Compare the read start in the same process, never a business clock.
        pending = conn.execute("""SELECT sequence,payload FROM SyncEffects WHERE scope=? AND internal_id=?
            AND generation=? AND effect_key='projection' AND state='PENDING' AND audit=0""",
            (self.scope, row["internal_id"], row["effect_generation"])).fetchone()
        if pending:
            payload = json.loads(pending[1])
            accepted = payload.get("accepted_in")
            if (accepted and "local_baseline" not in payload
                    and (accepted[0] != _session or started > accepted[1])):
                payload["local_baseline"] = fields
                conn.execute("UPDATE SyncEffects SET payload=? WHERE sequence=?", (encode(payload), pending[0]))

    def _native_evidence(self, conn, row, state):
        revision = state.get("revision")
        if revision is None:
            if state.get("deliveryId") or state.get("deliveryStatus"):
                return DeliveryEvidence(error="Versioned authoritative state is required")
            return delivery_evidence(state)
        if row["remote_revision"] == revision:
            previous = json.loads(row["remote_state"] or "{}")
            if (row["authority_conflict_revision"] == revision or
                    (previous.get("found") and projection_facts(previous) != projection_facts(state))):
                conn.execute("UPDATE SyncOrders SET authority_conflict_revision=? WHERE scope=? AND internal_id=?",
                             (revision, self.scope, row["internal_id"]))
                return DeliveryEvidence(error="Conflicting lifecycle facts at the same revision")
        if row["authority_conflict_revision"]:
            conn.execute("UPDATE SyncOrders SET authority_conflict_revision=NULL WHERE scope=? AND internal_id=?",
                         (self.scope, row["internal_id"]))
        return delivery_evidence(state)

    def _accept_effect_authority(self, conn, row, state, cancellation, restored_payload, evidence):
        internal, route = row["internal_id"], state.get("execution")
        status = state.get("deliveryStatus")
        facts = projection_facts(state)
        previous_state = json.loads(row["remote_state"] or "{}")
        previous_facts = projection_facts(previous_state)
        blocked = cancellation != "NONE" or state.get("deleted") or state.get("deliveryStatus") == "CANCELLED" or bool(row["source_review"])
        error = "Source/cancellation conflict requires review" if row["source_review"] or cancellation == "CONFLICT" else None
        # A declared outcome is not a physical trip. Invalidate any queued
        # write, but keep the identity observable for revision or reopening.
        administrative = None
        if not blocked and (evidence.administrative or evidence.error):
            blocked = True
            administrative, error = evidence
        transition = state.get("logisticsRevision")
        authority = encode({"facts": facts, "blocked": bool(blocked), "transition": transition})
        if authority != row["effect_authority"]:
            self._invalidate_effects(conn, internal)
            conn.execute("UPDATE SyncOrders SET effect_authority=? WHERE scope=? AND internal_id=?", (authority, self.scope, internal))
        if administrative:
            conn.execute("""UPDATE SyncOrders SET projection_outcome='ADMINISTRATIVE',projection_reason=NULL
                WHERE scope=? AND internal_id=?""", (self.scope, internal))
            conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?",
                         (administrative.value, internal))
            return None
        if blocked:
            outcome = "UNSUPPORTED" if state.get("deleted") or state.get("deliveryStatus") == "CANCELLED" else "PENDING"
            reason = ("Farmax não representa exclusão/cancelamento logístico; identidade preservada."
                      if outcome == "UNSUPPORTED" else error)
            conn.execute("UPDATE SyncOrders SET projection_outcome=?,projection_reason=? WHERE scope=? AND internal_id=?",
                         (outcome, reason, self.scope, internal))
            return error
        if status not in ("PENDING", "IN_TRANSIT", "COMPLETED"):
            return None
        generation = conn.execute("SELECT effect_generation FROM SyncOrders WHERE scope=? AND internal_id=?", (self.scope, internal)).fetchone()[0]
        order = json.loads(row["payload"] or restored_payload or "{}")
        route = route if status != "PENDING" else {}
        mapping = conn.execute("SELECT local_id FROM DeliverymenMapping WHERE velide_id=?", (route.get("courierId"),)).fetchone()
        operation = {"PENDING": "WAITING", "IN_TRANSIT": "IN_ROUTE", "COMPLETED": "DONE"}[status]
        effect = {"execution_id": route.get("id"), "operation": operation, "started_at": route.get("startedAt"),
                  "execution_revision": route.get("revision"),
                  "completed_at": route.get("completedAt") if status == "COMPLETED" else None,
                  "courier": route.get("courierId"), "courier_local_id": mapping[0] if mapping else None,
                  "source_context": order.get("source_context"), "authoritative_projection": True,
                  "revision": state["revision"], "generation": generation,
                  "source_scope": sha256(encode([self.scope, self.source_identity]).encode("utf-8")).hexdigest()}
        # One target, not departure followed by completion. Reaudit acknowledged
        # fields every minute even when the remote facts have not changed.
        existing = conn.execute("SELECT generation,state,verified_at,payload,audit,queued_at FROM SyncEffects WHERE scope=? AND internal_id=? AND effect_key='projection'",
                                (self.scope, internal)).fetchone()
        if not existing or existing[0] != generation or (existing[1] == "ACKNOWLEDGED" and (existing[2] or 0) <= time.time()-60):
            if existing and existing[0] == generation:
                generation += 1
                conn.execute("UPDATE SyncOrders SET effect_generation=? WHERE scope=? AND internal_id=?",
                             (generation, self.scope, internal))
                effect["generation"] = generation
            effect["application_id"] = str(uuid.uuid4())
            prior = json.loads(existing[3]) if existing else {}
            effect["initial_projection"] = (not existing or (
                existing[1] != "ACKNOWLEDGED" and prior.get("initial_projection", True)))
            if (previous_state.get("found")
                    and state.get("deliveryId") and previous_state.get("deliveryId") == state["deliveryId"]
                    and (previous_state.get("deleted") or previous_facts["deliveryStatus"] in (
                        "PENDING", "IN_TRANSIT", "COMPLETED", "INDETERMINATE", "CANCELLED"))
                    and not row["authority_conflict_revision"]):
                # A retained projection can predate a whole administrative
                # episode, or never have existed. Compare the accepted state
                # too, including when both sides of a correction arrived offline.
                changed = transition is not None and row["remote_revision"] is not None and (
                    int(transition) > int(row["remote_revision"]))
                if changed or previous_state.get("deleted") or previous_facts["deliveryStatus"] != status:
                    effect["route_action"] = True
                elif existing:
                    self._route_action(effect, prior, existing[1])
            same = existing and _route_target(prior) == _route_target(effect)
            audit = bool(same and not effect.get("route_action") and (existing[1] == "ACKNOWLEDGED" or existing[4]))
            continued = same and existing[1] != "ACKNOWLEDGED" and (
                not effect.get("route_action") or prior.get("application_id") == effect["application_id"])
            queued = existing[5] if continued and existing[5] else time.time()
            if effect.get("route_action"):
                effect["action_reason"] = ((prior.get("action_reason") if continued else None) or
                                           "{}->{}".format(previous_facts["deliveryStatus"], status))
                effect["accepted_in"] = (prior.get("accepted_in") if continued else None) or [_session, perf_counter()]
                if continued and "local_baseline" in prior:
                    effect["local_baseline"] = prior["local_baseline"]
            conn.execute("""INSERT INTO SyncEffects(scope,internal_id,effect_key,operation,payload,generation,application_id,audit,queued_at)
                VALUES(?,?,'projection',?,?,?,?,?,?) ON CONFLICT(scope,internal_id,effect_key) DO UPDATE SET
                operation=excluded.operation,payload=excluded.payload,generation=excluded.generation,
                audit=excluded.audit,queued_at=excluded.queued_at,
                application_id=excluded.application_id,state='PENDING',retry_at=0,last_error=NULL,
                observation=NULL,observed_at=NULL,attempts=0""",
                (self.scope, internal, operation, encode(effect), generation, effect["application_id"], audit, queued))
            if (row["projection_outcome"] not in ("RETURN_PRESERVED", "PARTIAL") or effect.get("route_action")
                    or (operation != "WAITING" and not mapping)):
                self._begin_projection(conn, internal, operation, mapping)
        return None

    @staticmethod
    def _route_action(effect, prior, state):
        # Merchant revisions, feed invalidations and periodic audits can all
        # advance without the operator changing this trip.
        old, new = _route_target(prior), _route_target(effect)
        if old is None or new is None:
            return
        if old == new:
            # Supersession before ACK (possibly after ERP commit) must reuse
            # the same one-shot permission, never mint a second one.
            if state != "ACKNOWLEDGED" and prior.get("route_action"):
                effect.update(route_action=True, application_id=prior["application_id"])
            return
        effect["route_action"] = True

    def _begin_projection(self, conn, internal, operation, mapping):
        blocker = "MAPPING_MISSING" if operation != "WAITING" and not mapping else None
        conn.execute("""UPDATE SyncOrders SET projection_outcome='PENDING',projection_reason=NULL,
            projection_blocker=?,projection_since=? WHERE scope=? AND internal_id=?""",
            (blocker, time.time() if blocker else None, self.scope, internal))

    def wake_mapped_effects(self):
        """Only a committed link in this database can wake its pending writes."""
        with self._db() as db:
            conn = db._get_conn()
            rows = self._rows(conn, """SELECT E.* FROM SyncEffects E JOIN SyncOrders O
                ON E.scope=O.scope AND E.internal_id=O.internal_id AND E.generation=O.effect_generation
                WHERE E.scope=? AND E.state='PENDING' AND O.projection_blocker='MAPPING_MISSING'
                AND O.cancellation='NONE' AND O.source_review IS NULL""")
            for row in self._owned_rows(rows, executable=True):
                courier = json.loads(row["payload"]).get("courier")
                if conn.execute("SELECT 1 FROM DeliverymenMapping WHERE velide_id=?", (courier,)).fetchone():
                    conn.execute("UPDATE SyncEffects SET retry_at=0 WHERE sequence=?", (row["sequence"],))

    def _cancellation_receipt(self, conn, row, disposition, revision=None):
        request = row.get("cancellation_request_id")
        if request:
            conn.execute("""INSERT OR IGNORE INTO SyncCancellationReceipts
                (scope,internal_id,request_id,disposition,evidence,revision) VALUES(?,?,?,?,?,?)""",
                (self.scope, row["internal_id"], request, disposition, row.get("cancellation_evidence"), revision))

    def _completion_observed(self, conn, internal):
        return conn.execute("""SELECT 1 FROM SyncEffects E JOIN SyncOrders O ON O.scope=E.scope AND O.internal_id=E.internal_id
            WHERE E.scope=? AND E.internal_id=? AND E.operation='DONE' AND E.state='ACKNOWLEDGED'
            AND E.observation='COMPLETED_FIELDS_MATCH'
            AND E.generation=O.effect_generation AND O.cancellation='NONE' AND O.source_review IS NULL""", (self.scope, internal)).fetchone() is not None

    def cancel(self, internal_id, external_id=None, request_id=None, evidence=None):
        if not self.owns(internal_id):
            raise ValueError("O cancelamento deve usar a conexão proprietária do pedido.")
        with self._db() as db:
            conn = db._get_conn()
            rows = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))
            if request_id is not None:
                # Source intent already committed. A queued callback can only
                # resume that exact request; it has no authority to create another.
                return rows[0] if (rows and rows[0]["cancellation_request_id"] == request_id
                    and rows[0]["cancellation_evidence"] == evidence
                    and rows[0]["cancellation"] in ("REQUESTED", "ACKNOWLEDGED")) else None
            if rows and rows[0]["cancellation_request_id"] and rows[0]["cancellation"] == "NONE":
                # Older unfenced callbacks cannot reopen consumed intent. A new
                # Farmax lifetime is created only by record_farmax_progress.
                return None
            conn.execute("""INSERT OR IGNORE INTO SyncOrders(scope,internal_id,external_id,submission)
                VALUES(?,?,?,?)""", (self.scope, internal_id, external_id, "IMPORTED" if external_id else "UNKNOWN"))
            conn.execute("""UPDATE SyncOrders SET cancellation_request_id=? WHERE scope=? AND internal_id=?
                AND (cancellation_request_id IS NULL OR cancellation='NONE')""",
                (str(uuid.uuid4()), self.scope, internal_id))
            conn.execute("""UPDATE SyncOrders SET external_id=COALESCE(external_id,?),
                retry_at=CASE WHEN cancellation='NONE' THEN 0 ELSE retry_at END,
                add_attempts=CASE WHEN cancellation='NONE' AND external_id IS NULL AND request IS NOT NULL THEN 0 ELSE add_attempts END,
                cancellation=CASE WHEN cancellation IN ('ACKNOWLEDGED','CONFLICT') THEN cancellation
                WHEN ? THEN 'CONFLICT'
                WHEN ? AND ? IS NULL
                    THEN 'ACKNOWLEDGED' ELSE 'REQUESTED' END
                WHERE scope=? AND internal_id=?""",
                (external_id, bool(rows and not external_id and self._refused_or_unsent_correction(conn, rows[0])),
                 bool(rows and never_sent(rows[0])), external_id, self.scope, internal_id))
            self._invalidate_effects(conn, internal_id)
            return self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]

    def cancelled(self, internal_id, attempt=None, request_id=None):
        with self._db() as db:
            conn = db._get_conn()
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            if attempt is not None and (row["attempts"] != attempt or row["cancellation"] != "REQUESTED"
                                        or row["cancellation_request_id"] != request_id):
                return False
            self._cancellation_receipt(conn, row, "ACKNOWLEDGED", row["remote_revision"])
            conn.execute("""UPDATE SyncOrders SET cancellation='ACKNOWLEDGED', submission='TERMINAL',
                last_error=NULL WHERE scope=? AND internal_id=?""", (self.scope, internal_id))
            conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?",
                         (DeliveryStatus.CANCELLED.value, internal_id))
            self._invalidate_effects(conn, internal_id)
            return True

    def cancellation_superseded(self, internal_id, attempt, request_id):
        with self._db() as db:
            conn = db._get_conn()
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            if row["attempts"] != attempt or row["cancellation_request_id"] != request_id:
                return False
            self._cancellation_receipt(conn, row, "SUPERSEDED", row["remote_revision"])
            conn.execute("UPDATE SyncOrders SET cancellation='NONE',last_error=NULL,attempts=attempts+1 WHERE scope=? AND internal_id=?",
                         (self.scope, internal_id))
            return True

    def failed(self, internal_id, operation, error, attempt=None, max_attempts=None, initial_delay=2, backoff_factor=2, code=None):
        if operation == "ADD" and code:
            error = encode({"code": code, "message": error})
        with self._db() as db:
            conn = db._get_conn()
            row = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))[0]
            if (operation == "ADD" and self.profile == "legacy" and row["dispatch_state"] == "TRANSMITTING"
                    and code in ("UNCERTAIN_RESPONSE", "INVALID_RESPONSE")
                    and (attempt is None or row["attempts"] == attempt)
                    and not row["external_id"] and not row["job_id"] and row["cancellation"] != "ACKNOWLEDGED"):
                park(conn, row, "RECONCILE", RECONCILE, code=code)
                return True
            phase_attempt = row["delete_attempts" if operation == "DELETE" else "add_attempts"]
            exhausted = max_attempts is not None and phase_attempt >= max(1, max_attempts)
            delay = min(300, initial_delay * backoff_factor ** min(max(0, phase_attempt - 1), 20))
            result = conn.execute("""UPDATE SyncOrders SET last_error=?,retry_at=?,
                submission=CASE WHEN ?='ADD' THEN ? ELSE submission END,
                cancellation=CASE WHEN ? AND (?='DELETE' OR cancellation='REQUESTED') THEN 'CONFLICT' ELSE cancellation END
                WHERE scope=? AND internal_id=? AND submission<>'TERMINAL' AND cancellation<>'ACKNOWLEDGED'
                AND (? IS NULL OR attempts=?) AND (?<>'ADD' OR (external_id IS NULL AND job_id IS NULL))""",
                (error, time.time()+delay, operation, "NEEDS_REVIEW" if exhausted else "RETRY", exhausted, operation,
                 self.scope, internal_id, attempt, attempt, operation))
            if result.rowcount and operation == "ADD" and row["dispatch_state"] == "TRANSMITTING":
                # Connecting failed before any request bytes. This must not
                # erase an earlier uncertain transmission of this command.
                unsent = code == "NOT_SENT" and row["cancellation"] == "NONE"
                conn.execute("""UPDATE SyncOrders SET dispatch_state=?,
                    dispatch_started_at=CASE WHEN ? THEN NULL ELSE dispatch_started_at END
                    WHERE scope=? AND internal_id=?""",
                    ("NOT_SENT" if unsent else "REPLAY", unsent, self.scope, internal_id))
                decision(conn, self.scope, internal_id, "NOT_SENT" if unsent else "REPLAY",
                         outcome="NOT_SENT" if unsent else "UNCERTAIN", attempt=attempt)
            return result.rowcount == 1

    def defer_cancellation(self, internal_id, attempt):
        with self._db() as db:
            message = "Aguardando a entrega sair da rota ativa para cancelar no Velide."
            if not self._native_cds():
                message = "Pedido cancelado no Farmax. " + message
            result = db._get_conn().execute("""UPDATE SyncOrders SET retry_at=?,
                last_error=?,
                delete_attempts=MAX(0,delete_attempts-1)
                WHERE scope=? AND internal_id=? AND attempts=? AND cancellation='REQUESTED'""",
                (time.time()+30, message, self.scope, internal_id, attempt))
            return result.rowcount == 1

    def _reopen_pending(self, conn, pending_ids):
        # Only the actual pending scan (at most 100 IDs) can rediscover an
        # R/V receipt. Overlapping INSERT logs are not evidence of reopening.
        # The SQLite bundled with Python 3.8 has no JSON extension.
        placeholders = ",".join("?" for _ in pending_ids)
        rows = conn.execute(f"""SELECT internal_id,request FROM SyncOrders
            WHERE scope=? AND internal_id IN ({placeholders}) AND dispatch_state='HISTORY'
            AND submission='TERMINAL' AND external_id IS NULL AND job_id IS NULL
            AND dispatch_started_at IS NULL AND cancellation='NONE' AND source_review IS NULL""",
            (self.scope, *pending_ids)).fetchall()
        for internal, request in rows:
            staged = json.loads(request or "{}").get("protocol") == "import-delivery-v1"
            conn.execute("""UPDATE SyncOrders SET submission=?,dispatch_state=?,retry_at=0,
                dispatch_reason=NULL,last_error=NULL WHERE scope=? AND internal_id=?""",
                ("ACCEPTED" if staged else "QUEUED", "STAGED" if staged else "WAIT_READ", self.scope, internal))

    def observe_source(self, observations, cursor=None, reserve_new=False, pending_ids=()):
        # The pending scan and the overlapping log window can see the same
        # sale on every tick. Only a new pending scan may revive a historical read.
        inserted = []
        with self._db() as db:
            conn = db._get_conn()
            if pending_ids:
                pending_ids = {normalize_farmax_id(internal) for internal in pending_ids}
                self._reopen_pending(conn, pending_ids)
            for source_id, payload in observations:
                result = conn.execute("""INSERT OR IGNORE INTO SyncSource(scope,source_id,payload,attempts,retry_at)
                    VALUES(?,?,?,?,?)""", (self.scope, source_id, encode(payload),
                                           int(reserve_new), time.time()+30 if reserve_new else 0))
                if not result.rowcount and pending_ids and payload.get("sale_id") in pending_ids:
                    prior = conn.execute("""SELECT payload FROM SyncSource WHERE scope=? AND source_id=? AND resolved=1
                        AND NOT EXISTS (SELECT 1 FROM SyncOrders WHERE scope=? AND internal_id=?)""",
                        (self.scope, source_id, self.scope, payload["sale_id"])).fetchone()
                    if prior and json.loads(prior[0]).get("history") in ("R", "V"):
                        result = conn.execute("""UPDATE SyncSource SET resolved=0,payload=?,attempts=1,retry_at=?
                            WHERE scope=? AND source_id=?""", (encode(payload), time.time()+30, self.scope, source_id))
                if result.rowcount:
                    inserted.append((source_id, payload))
            if cursor is not None:
                conn.execute("""INSERT INTO SyncCheckpoints(scope,cursor) VALUES(?,?)
                    ON CONFLICT(scope) DO UPDATE SET cursor=MAX(cursor,excluded.cursor)""", (self.scope, cursor))
        return inserted if reserve_new else observations

    def source_state(self):
        with self._db() as db:
            conn = db._get_conn()
            checkpoint = conn.execute("SELECT cursor FROM SyncCheckpoints WHERE scope=?", (self.scope,)).fetchone()
            conn.execute("""UPDATE SyncSource SET resolved=1,last_error=NULL WHERE scope=? AND resolved=0
                AND source_id LIKE 'farmax:%' AND EXISTS(SELECT 1 FROM SyncOrders o
                    WHERE o.scope=SyncSource.scope AND o.internal_id=substr(SyncSource.source_id,8)
                    AND o.payload IS NOT NULL)""", (self.scope,))
            pending = self._rows(conn, """SELECT * FROM SyncSource WHERE scope=? AND resolved=0
                AND source_id LIKE 'farmax:%' AND retry_at<=? ORDER BY attempts,rowid LIMIT 100""", (time.time(),))
            if self.ownership:
                retained = []
                for row in pending:
                    internal = json.loads(row["payload"])["sale_id"]
                    owner = self.ownership.registry.owner(internal)
                    if owner is not None and owner != self.ownership.name:
                        conn.execute("UPDATE SyncSource SET resolved=1 WHERE scope=? AND source_id=?", (self.scope, row["source_id"]))
                    else:
                        retained.append(row)
                pending = retained
            # Reserve a bounded retry turn, even if a worker crashes or the ERP
            # returns no detail rows. An unresolved prefix cannot starve later IDs.
            for row in pending:
                delay = min(900, 30 * 2 ** min(row["attempts"], 5))
                conn.execute("UPDATE SyncSource SET attempts=attempts+1,retry_at=?,last_error=COALESCE(last_error,?) WHERE scope=? AND source_id=?",
                             (time.time()+delay, "Os detalhes do pedido ainda não foram confirmados.", self.scope, row["source_id"]))
            return {"cursor": checkpoint[0] if checkpoint else None, "pending": pending}

    def remember_history(self, internal, status, **details):
        """Resolve late discovery locally. Never blacklist a sale number across profiles."""
        with self._db() as db:
            conn = db._get_conn()
            conn.execute("""INSERT INTO SyncSource(scope,source_id,payload,resolved)
                VALUES(?,?,?,1) ON CONFLICT(scope,source_id) DO UPDATE SET resolved=1,last_error=NULL,
                payload=excluded.payload WHERE SyncSource.resolved=0""",
                (self.scope, "farmax:" + internal, encode({"sale_id": internal, "history": status})))
            if farmax_reviews.history(conn, self.scope, internal, status, **details):
                decision(conn, self.scope, internal, "HISTORY", status=status)

    def exclude_before_intake(self, source_id, timestamp):
        """Keep the original decision even if the ERP dates later change."""
        with self._db() as db:
            conn = db._get_conn()
            row = conn.execute("SELECT payload FROM SyncSource WHERE scope=? AND source_id=? AND resolved=0",
                               (self.scope, source_id)).fetchone()
            if row:
                payload = json.loads(row[0])
                payload["before_intake"] = timestamp.isoformat()
                conn.execute("""UPDATE SyncSource SET resolved=1,last_error=NULL,payload=?
                    WHERE scope=? AND source_id=? AND resolved=0""", (encode(payload), self.scope, source_id))

    def resolve_source(self, source_id, error=None):
        with self._db() as db:
            conn = db._get_conn()
            previous = conn.execute("SELECT last_error FROM SyncSource WHERE scope=? AND source_id=?",
                                    (self.scope, source_id)).fetchone()
            conn.execute("UPDATE SyncSource SET resolved=?,last_error=? WHERE scope=? AND source_id=?",
                         (0 if error else 1, error, self.scope, source_id))
            return not previous or previous[0] != error

    def enqueue_effect(self, internal_id, key, operation, payload, remote_state=None):
        if not self._executable(internal_id):
            return False
        with self._db() as db:
            conn = db._get_conn()
            if len(self.scope.split("|")) != 2:
                # Native writes still require versioned authoritative snapshots.
                return False
            rows = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))
            if not rows or rows[0]["cancellation"] != "NONE" or rows[0]["source_review"]:
                return False
            row = rows[0]
            previous = json.loads(row["effect_authority"] or "{}")
            old = previous.get("facts", {}).get("execution", {})
            value = dict(payload, operation=operation)
            execution = value.get("execution_id")
            if not execution or not value.get("occurred_at"):
                raise ValueError("Faltam os dados da rota para atualizar o Farmax.")
            value["started_at"] = value.get("started_at") or (value["occurred_at"] if operation == "IN_ROUTE" else old.get("startedAt") if old.get("id") == execution else None)
            value["completed_at"] = value.get("completed_at") or (value["occurred_at"] if operation == "DONE" else None)
            value["courier"] = value.get("courier") or (old.get("courierId") if old.get("id") == execution else None)
            if not value["started_at"] or not value["courier"]:
                raise ValueError("Aguardando os dados de saída e do entregador da rota.")
            if old.get("id") and old["id"] != execution:
                from datetime import datetime
                if datetime.fromisoformat(value["started_at"].replace("Z", "+00:00")) <= datetime.fromisoformat(old["startedAt"].replace("Z", "+00:00")):
                    return False
            if old.get("id") == execution and old.get("completedAt") and operation == "IN_ROUTE":
                return False
            route = {"id": execution, "startedAt": value["started_at"], "completedAt": value["completed_at"], "courierId": value["courier"]}
            authority = {"facts": {"deliveryStatus": "COMPLETED" if operation == "DONE" else "IN_TRANSIT", "execution": route}, "blocked": False}
            if authority != previous:
                self._invalidate_effects(conn, internal_id)
                conn.execute("UPDATE SyncOrders SET effect_authority=? WHERE scope=? AND internal_id=?", (encode(authority), self.scope, internal_id))
            generation = conn.execute("SELECT effect_generation FROM SyncOrders WHERE scope=? AND internal_id=?", (self.scope, internal_id)).fetchone()[0]
            mapping = conn.execute("SELECT local_id FROM DeliverymenMapping WHERE velide_id=?", (value["courier"],)).fetchone()
            value["courier_local_id"] = mapping[0] if mapping else None
            value["source_context"] = json.loads(row["payload"] or "{}").get("source_context") or value.get("source_context")
            conn.execute("""INSERT INTO SyncEffects(scope,internal_id,effect_key,operation,payload,generation,queued_at) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(scope,internal_id,effect_key) DO UPDATE SET payload=excluded.payload,generation=excluded.generation,
                queued_at=excluded.queued_at,state='PENDING',retry_at=0,last_error=NULL,attempts=0 WHERE SyncEffects.generation<>excluded.generation""",
                (self.scope, internal_id, key, operation, encode(value), generation, time.time()))
            if authority != previous:
                self._begin_projection(conn, internal_id, operation, mapping)
            return True

    def next_effect(self):
        with self._db() as db:
            conn = db._get_conn()
            # A five-stop route can run together. Under continuous live work
            # reserve the next opportunity for the oldest eligible recheck.
            for audit in ((1, 0) if self._live_turns >= 5 else (0, 1)):
                effect = self._next_ready(conn, audit)
                if effect:
                    return effect
            return None

    def _next_ready(self, conn, audit, *, report=True):
        cursor = conn.execute("""SELECT E.*,O.projection_blocker FROM SyncEffects E
                JOIN SyncOrders O ON O.scope=E.scope AND O.internal_id=E.internal_id
                WHERE E.scope=? AND E.audit=? AND E.state='PENDING' AND E.retry_at<=?
                AND E.generation=O.effect_generation AND O.effect_authority IS NOT NULL
                AND O.cancellation='NONE' AND O.source_review IS NULL
                AND NOT EXISTS (SELECT 1 FROM SyncEffects P WHERE P.scope=E.scope AND P.internal_id=E.internal_id
                    AND P.generation=E.generation AND P.operation='IN_ROUTE' AND P.state='PENDING' AND E.operation='DONE')
                ORDER BY MAX(E.queued_at,E.retry_at), E.sequence""", (self.scope, audit, time.time()))
        names = [field[0] for field in cursor.description]
        for values in cursor:
            row = dict(zip(names, values))
            if row.pop("projection_blocker") == "MAPPING_MISSING" and row["retry_at"]:
                courier = json.loads(row["payload"]).get("courier")
                if not conn.execute("SELECT 1 FROM DeliverymenMapping WHERE velide_id=?", (courier,)).fetchone():
                    continue
            if self._executable(row["internal_id"]):
                if report and self.diagnostics:
                    wait = max(0, time.time() - max(row["retry_at"], row["queued_at"])) if row["queued_at"] else None
                    timing("effect.selected", profile=self.profile, sale=row["internal_id"],
                           generation=row["generation"], audit=audit, operation=row["operation"],
                           wait_ms=round(wait * 1000) if wait is not None else None,
                           overdue=bool(not audit and wait and wait >= 30))
                return row
        return None

    def prepare_effect(self, sequence, generation):
        with self._db() as db:
            conn = db._get_conn()
            rows = self._rows(conn, """SELECT E.* FROM SyncEffects E JOIN SyncOrders O ON O.scope=E.scope AND O.internal_id=E.internal_id
                WHERE E.scope=? AND E.sequence=? AND E.generation=? AND E.generation=O.effect_generation
                AND E.state='PENDING' AND O.cancellation='NONE' AND O.source_review IS NULL AND O.effect_authority IS NOT NULL""", (sequence, generation))
            if not rows:
                return None
            effect = rows[0]
            if not self._executable(effect["internal_id"]):
                return None
            payload = json.loads(effect["payload"])
            order = self._rows(conn, """SELECT scope,internal_id,payload,source_context,farmax_progress,projection_blocker,
                external_id,remote_state,farmax_reverify,
                presale_observed,farmax_episode,EXISTS(SELECT 1 FROM SyncFarmaxReviews r
                    WHERE r.scope=SyncOrders.scope AND r.internal_id=SyncOrders.internal_id
                    AND r.reason='DESTINATION') AS destination_review
                FROM SyncOrders WHERE scope=? AND internal_id=?""",
                (effect["internal_id"],))[0]
            if order["farmax_episode"]:
                payload["farmax_episode"] = order["farmax_episode"]
            progress = json.loads(order["farmax_progress"] or "{}")
            source = (json.loads(order["source_context"]) if order["source_context"] else
                      (not progress.get("unknown_items") and progress.get("source_context")) or
                      json.loads(order["payload"] or "{}").get("source_context"))
            if source:
                if order["presale_observed"] or progress.get("presale_observed") or order["projection_blocker"] == "CHECKOUT_PENDING":
                    source["presale_observed"] = True
                payload["source_context"] = source
            payload["legacy_adopted"] = self._legacy_adopted(conn)
            effect["link_proof"] = self._link_proof(conn, effect["internal_id"], order)
            effect["destination_review"] = order["destination_review"]
            if order["farmax_reverify"] and not effect["link_proof"]:
                raise FarmaxEvidenceError("Não foi possível confirmar o vínculo da venda após a ausência da entrega.")
            effect["payload"] = encode(payload)
            if effect["operation"] == "WAITING":
                return effect
            mapping = conn.execute("SELECT local_id FROM DeliverymenMapping WHERE velide_id=?", (payload["courier"],)).fetchone()
            if mapping and payload.get("courier_local_id") is None:
                payload["courier_local_id"] = normalize_farmax_id(mapping[0])
                effect["payload"] = encode(payload)
                conn.execute("UPDATE SyncEffects SET payload=? WHERE scope=? AND sequence=?", (effect["payload"], self.scope, sequence))
            if mapping and normalize_farmax_id(payload.get("courier_local_id")) != normalize_farmax_id(mapping[0]):
                raise FarmaxEvidenceError("Historical courier mapping changed; review its provenance")
        if not mapping:
            raise FarmaxMappingMissing("Abra Configurar Entregadores e vincule o entregador ao Farmax.")
        return effect

    def effect_is_current(self, sequence, generation):
        with self._db() as db:
            if self.ownership:
                row = db._get_conn().execute("SELECT internal_id FROM SyncEffects WHERE sequence=?", (sequence,)).fetchone()
                if not row or not self._executable(row[0]):
                    return False
            current = db._get_conn().execute("""SELECT E.operation,E.payload FROM SyncEffects E JOIN SyncOrders O
                ON O.scope=E.scope AND O.internal_id=E.internal_id
                WHERE E.scope=? AND E.sequence=? AND E.generation=? AND O.effect_generation=?
                AND E.state='PENDING' AND O.cancellation='NONE' AND O.source_review IS NULL""",
                (self.scope, sequence, generation, generation)).fetchone()
            if not current or current[0] == "WAITING":
                return bool(current)
            payload = json.loads(current[1])
            mapping = db._get_conn().execute("SELECT local_id FROM DeliverymenMapping WHERE velide_id=?",
                                             (payload["courier"],)).fetchone()
            return bool(mapping and payload.get("courier_local_id") is not None and
                        normalize_farmax_id(mapping[0]) == normalize_farmax_id(payload["courier_local_id"]))

    def apply_effect(self, sequence, generation, repository, timezone, current):
        start = time.monotonic()
        with self._effect_lock:
            if self.diagnostics:
                start = timing("effect.lock", start, profile=self.profile, sequence=sequence, generation=generation)
            effect = self.prepare_effect(sequence, generation)
            if not effect or not current():
                return None
            payload = json.loads(effect["payload"])
            if payload.get("authoritative_projection"):
                # Terminal orders are not in the live source-status tracker.
                # Audits must still refresh their exact item set/cancellation
                # evidence before comparing managed fields.
                from connectors.farmax.cancellation import cancellation_progress
                progress = cancellation_progress(repository.fetch_sales_statuses_by_id((int(effect["internal_id"]),)))
                self.record_farmax_progress(effect["internal_id"], progress)
                effect = self.prepare_effect(sequence, generation)
                if not effect or not current():
                    return None
                payload = json.loads(effect["payload"])
            if not payload.get("source_context") and payload.get("legacy_adopted"):
                # Establish original-installation provenance BEFORE the writer.
                # A second source read under row locks must match this baseline.
                source = repository.fetch_deliveries_by_id((int(effect["internal_id"]),), pending_only=False)
                if len(source) != 1 or not source[0].source_context:
                    raise FarmaxEvidenceError("Não foi possível identificar a venda original no Farmax.")
                payload["source_context"] = source[0].source_context
                with self._db() as db:
                    db._get_conn().execute("UPDATE SyncOrders SET source_context=COALESCE(source_context,?) WHERE scope=? AND internal_id=?",
                                          (encode(payload["source_context"]), self.scope, effect["internal_id"]))
            check = lambda: current() and self.effect_is_current(sequence, generation)
            for field in ("_linked_source", "_destination_change", "_split_clocks", "_observed_presale", "_reverify"):
                payload.pop(field, None)
            payload.update(effect["link_proof"])
            if self.diagnostics:
                start = timing("effect.source", start, profile=self.profile, sale=effect["internal_id"], generation=generation)
            try:
                result = repository.apply_delivery_effect(int(effect["internal_id"]), payload, timezone, authority_check=check)
            except (FarmaxDeliveryMissing, FarmaxCheckoutPending) as wait:
                # The locked read may differ from the poll. Persist these
                # protections before releasing the lock: a newer route can
                # supersede the worker's queued result before Qt handles it.
                with self._db() as db:
                    conn = db._get_conn()
                    if isinstance(wait, FarmaxDeliveryMissing):
                        farmax_reviews.require_proof(conn, self.scope, effect["internal_id"])
                    else:
                        conn.execute("UPDATE SyncOrders SET presale_observed=1 WHERE scope=? AND internal_id=?",
                                     (self.scope, effect["internal_id"]))
                raise
            if (payload.get("_reverify") or payload.get("_destination_change") or effect["destination_review"]
                    or payload.get("_split_clocks") or payload.get("_observed_presale")):
                with self._db() as db:
                    conn = db._get_conn()
                    if payload.get("_reverify"):
                        conn.execute("UPDATE SyncOrders SET farmax_reverify=0 WHERE scope=? AND internal_id=?",
                                     (self.scope, effect["internal_id"]))
                    if payload.get("_observed_presale"):
                        conn.execute("UPDATE SyncOrders SET presale_observed=1 WHERE scope=? AND internal_id=?",
                                     (self.scope, effect["internal_id"]))
                    if ("_destination_change" in payload
                            and farmax_reviews.destination(conn, self.scope, effect["internal_id"], payload)):
                        decision(conn, self.scope, effect["internal_id"], "DESTINATION", generation=generation)
                    if payload.get("_split_clocks") and not effect["audit"]:
                        decision(conn, self.scope, effect["internal_id"], "ITEM_CLOCKS", outcome="LINK_VERIFIED",
                                 operation=payload["operation"], generation=generation)
            if self.diagnostics:
                timing("effect.erp_verified", start, profile=self.profile, sale=effect["internal_id"], generation=generation)
            return result

    def effect_result(self, sequence, error=None, generation=None, observation=None, error_kind="TRANSIENT"):
        with self._db() as db:
            conn = db._get_conn()
            row = conn.execute("""SELECT E.internal_id,E.generation,O.effect_generation,O.cancellation,O.source_review,E.state,E.payload,E.operation,O.effect_authority,E.attempts,E.audit,O.projection_outcome,E.queued_at,O.projection_blocker
                FROM SyncEffects E JOIN SyncOrders O ON O.scope=E.scope AND O.internal_id=E.internal_id
                WHERE E.scope=? AND E.sequence=?""", (self.scope, sequence)).fetchone()
            if not row or generation is None or row[1] != generation or row[2] != generation or row[3] != "NONE" or row[4] is not None or row[5] != "PENDING":
                return False
            if not self._executable(row[0]):
                return False
            now = time.time()
            self._live_turns = 0 if row[10] else min(5, self._live_turns + 1)
            blocker = error_kind if error is not None else None
            if error is not None:
                if blocker == "HEADER":
                    farmax_reviews.require_proof(conn, self.scope, row[0])
                if row[13] != blocker or not row[9]:
                    decision(conn, self.scope, row[0], "BLOCKED", outcome=blocker, generation=generation,
                             operation=row[7], attempt=row[9] + 1)
                conn.execute("""UPDATE SyncOrders SET projection_since=CASE WHEN projection_blocker=?
                    THEN projection_since ELSE ? END,projection_blocker=? WHERE scope=? AND internal_id=?""",
                    (blocker, now, blocker, self.scope, row[0]))
                if not (row[10] and row[11] in ("PARTIAL", "RETURN_PRESERVED")):
                    conn.execute("UPDATE SyncOrders SET projection_outcome=?,projection_reason=? WHERE scope=? AND internal_id=?",
                                 ("CONFLICT" if error_kind == "SOURCE_CONFLICT" else "PENDING", error, self.scope, row[0]))
            if error is not None and error_kind == "SOURCE_CONFLICT":
                self._latch_source_review(conn, row[0], {"kind": error_kind, "message": error, "effect_sequence": sequence})
                conn.execute("UPDATE SyncOrders SET projection_outcome='CONFLICT',projection_reason=? WHERE scope=? AND internal_id=?",
                             (error, self.scope, row[0]))
                conn.execute("UPDATE SyncEffects SET last_error=? WHERE scope=? AND sequence=?", (error, self.scope, sequence))
                return True
            receipt = observation if isinstance(observation, dict) else None
            observation = receipt.get("observation") if receipt else observation
            if error is None and observation not in (
                    "COMPLETED_FIELDS_MATCH", "DEPARTURE_FIELDS_MATCH", "WAITING_FIELDS_MATCH", "RETURN_PRESERVED"):
                raise ValueError("A persisted-field observation is required for acknowledgement")
            if error is None:
                payload = json.loads(row[6])
                authority = json.loads(row[8] or "{}")
                if observation == "RETURN_PRESERVED" and not (
                        payload.get("authoritative_projection") and receipt and receipt.get("outcome") == observation):
                    return False
                if observation == "DEPARTURE_FIELDS_MATCH" and row[7] != "IN_ROUTE":
                    return False
                if observation == "WAITING_FIELDS_MATCH" and row[7] != "WAITING":
                    return False
                if observation == "COMPLETED_FIELDS_MATCH" and (not payload.get("completed_at") or authority.get("facts", {}).get("deliveryStatus") != "COMPLETED"):
                    return False
                mapping = conn.execute("SELECT local_id FROM DeliverymenMapping WHERE velide_id=?", (payload.get("courier"),)).fetchone()
                if row[7] != "WAITING" and (not mapping or payload.get("courier_local_id") is None or normalize_farmax_id(mapping[0]) != normalize_farmax_id(payload["courier_local_id"])):
                    self._latch_source_review(conn,row[0],{"kind":"SOURCE_CONFLICT","message":"Courier mapping changed during observation"})
                    return False
            delay = 30
            if blocker in ("MAPPING_MISSING", "CHECKOUT_PENDING", "WAITING_FOR_SOURCE") + farmax_reviews.READ_WAIT:
                delay = min(900, 30 * 2 ** min(row[9], 5))
            if blocker == "CHECKOUT_PENDING":
                # A split clock prevents cancellation correlation but must not
                # erase checkout evidence across a superseding route action.
                conn.execute("UPDATE SyncOrders SET presale_observed=1 WHERE scope=? AND internal_id=?",
                             (self.scope, row[0]))
                since = conn.execute("SELECT projection_since FROM SyncOrders WHERE scope=? AND internal_id=?",
                                     (self.scope, row[0])).fetchone()[0]
                until_warning = since + self.checkout_warning_minutes * 60 - now
                if until_warning > 0:
                    delay = min(delay, until_warning)
            if blocker == "RETURN_RECORDED":
                # Use the existing maximum source backoff as a fallback if a
                # Farmax change or a new remote target hasn't woken us first.
                delay = 900
            if blocker == "MAPPING_MISSING" and not json.loads(row[6]).get("courier_local_id"):
                # Mapping might have committed between the failed read and this callback.
                courier = json.loads(row[6]).get("courier")
                if conn.execute("SELECT 1 FROM DeliverymenMapping WHERE velide_id=?", (courier,)).fetchone():
                    delay = 0
            conn.execute("""UPDATE SyncEffects SET state=?,last_error=?, attempts=attempts+1,retry_at=?
                WHERE scope=? AND sequence=?""",
                         ("PENDING" if error else "ACKNOWLEDGED", error, now+delay if error else 0, self.scope, sequence))
            if error is None:
                conn.execute("UPDATE SyncEffects SET observation=?,observed_at=CURRENT_TIMESTAMP,verified_at=? WHERE scope=? AND sequence=?",
                             (observation, time.time(), self.scope, sequence))
                conn.execute("DELETE FROM SyncFarmaxReviews WHERE scope=? AND internal_id=? AND reason='READ'",
                             (self.scope, row[0]))
                outcome, reason = (receipt["outcome"], receipt.get("reason")) if receipt else ("MATCHED", None)
                remote = json.loads(conn.execute("SELECT remote_state FROM SyncOrders WHERE scope=? AND internal_id=?", (self.scope, row[0])).fetchone()[0] or "{}")
                if remote.get("heldAt") and observation != "RETURN_PRESERVED":
                    outcome, reason = "PARTIAL", "Farmax não representa o bloqueio de despacho do Velide."
                if not row[10] or (outcome != row[11] and {outcome, row[11]} & {"PARTIAL", "RETURN_PRESERVED"}):
                    decision(conn, self.scope, row[0], "PROJECTION", outcome=outcome, generation=generation,
                             operation=row[7], revision=payload.get("revision"), attempt=row[9] + 1,
                             age_ms=round(1000 * max(0, now-row[12])) if row[12] else None)
                conn.execute("""UPDATE SyncOrders SET projection_outcome=?,projection_reason=?,
                    projection_blocker=NULL,projection_since=NULL WHERE scope=? AND internal_id=?""",
                              (outcome, reason, self.scope, row[0]))
                if observation == "WAITING_FIELDS_MATCH":
                    conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?", (DeliveryStatus.ADDED.value, row[0]))
                if observation == "DEPARTURE_FIELDS_MATCH":
                    conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?", (DeliveryStatus.IN_PROGRESS.value, row[0]))
                if observation == "COMPLETED_FIELDS_MATCH":
                    conn.execute("UPDATE SyncEffects SET state='ACKNOWLEDGED',last_error=NULL,observation='COMPLETED_FIELDS_MATCH',observed_at=CURRENT_TIMESTAMP WHERE scope=? AND internal_id=? AND generation=? AND state='PENDING'",
                                 (self.scope, row[0], generation))
                if self._completion_observed(conn, row[0]):
                    conn.execute("UPDATE SyncOrders SET submission='TERMINAL' WHERE scope=? AND internal_id=?",
                                 (self.scope, row[0]))
                    conn.execute("UPDATE DeliveryMapping SET status=? WHERE internal_delivery_id=?",
                                 (DeliveryStatus.DELIVERED.value, row[0]))
            return True

    def retry_work(self, internal_id, from_table=False):
        if not self._executable(internal_id):
            raise ValueError("A sincronização deve usar a conexão proprietária e resolver a revisão do pedido.")
        with self._db() as db:
            conn = db._get_conn()
            rows = self._rows(conn, "SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?", (internal_id,))
            if not rows:
                raise ValueError("Unknown local order")
            row = rows[0]
            if from_table:
                from models.delivery_table_model import DeliveryRowStatus, sync_row_status
                if sync_row_status(row) != DeliveryRowStatus.RETRY_JOB:
                    raise ValueError("Esta entrega não permite uma nova tentativa manual.")
            if "|Farmax" in self.scope and address_cases.rejection(row):
                raise ValueError("Use Pendências para conferir o endereço antes de reenviar.")
            if row["source_review"]:
                raise ValueError("Resolve the source review explicitly before retrying synchronization")
            if row["dispatch_state"] in ("HISTORY", "RECONCILE") and not (row["external_id"] or row["job_id"]):
                raise ValueError("Confira a situação da venda e o histórico na conexão de origem antes de continuar.")
            if row["cancellation"] == "CONFLICT":
                if self._native_cds() and not self._cds_delete_ready(conn, row):
                    raise ValueError(
                        "Confira o cancelamento no Velide antes de tentar novamente."
                    )
                if self._refused_or_unsent_correction(conn, row):
                    raise ValueError("O envio foi recusado por endereço inválido. Confira o cancelamento no Velide antes de continuar.")
                conn.execute("UPDATE SyncOrders SET cancellation='REQUESTED',add_attempts=0,delete_attempts=0,retry_at=0 WHERE scope=? AND internal_id=?", (self.scope, internal_id))
                row["retry_operation"] = "LOCAL"
            elif row["external_id"]:
                conn.execute("UPDATE SyncEffects SET retry_at=0 WHERE scope=? AND internal_id=? AND state='PENDING'", (self.scope, internal_id))
                row["retry_operation"] = "LOCAL"
            elif row["job_id"]:
                row["retry_operation"] = "JOB"
            elif row["cancellation"] == "NONE":
                conn.execute("UPDATE SyncOrders SET submission='QUEUED',add_attempts=0,retry_at=0,last_error=NULL WHERE scope=? AND internal_id=?", (self.scope, internal_id))
                row["retry_operation"] = "LOCAL"
            else:
                raise ValueError("Cancellation is unresolved")
            return row

    def retry_is_current(self, internal, job_id, generation):
        with self._db() as db:
            rows = self._rows(db._get_conn(),"SELECT * FROM SyncOrders WHERE scope=? AND internal_id=?",(internal,))
            if not rows:
                return False
            row = rows[0]
            return (row["job_id"] == job_id and row["effect_generation"] == generation and row["source_review"] is None
                    and not ("|Farmax" in self.scope and address_cases.rejection(row))
                    and row["cancellation"] == "NONE" and row["external_id"] is None and row["submission"] != "TERMINAL")
