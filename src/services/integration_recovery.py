"""Durable joint recovery. No Qt, ERP connections, or wall-clock inference.

Publication cursors are opaque. Only (archive installation, transaction frontier)
orders projections. Event/effect deduplication is independent of that ordering.
"""
import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation

from api.sqlite_manager import SQLiteManager
from utils.velide_status_to_local import map_velide_status_to_local


class RecoveryBlocked(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def internal_identity(value):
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

    def __init__(self, path, merchant_id, source, branch):
        if not all((merchant_id, source, branch)):
            raise RecoveryBlocked("Explicit merchant/source/branch binding required")
        self.path = path
        self.scope = [merchant_id, source, branch]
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
                CREATE TABLE IF NOT EXISTS IntegrationImportIntent (
                    internal_id TEXT PRIMARY KEY, variables TEXT NOT NULL,
                    response TEXT
                );
            """)
            db.execute(
                "INSERT OR IGNORE INTO IntegrationScope(id,scope) VALUES(1,?)",
                (canonical(self.scope),),
            )
            if db.execute("SELECT scope FROM IntegrationScope").fetchone()[0] != canonical(self.scope):
                raise RecoveryBlocked("SQLite file belongs to another integration scope")

    @contextmanager
    def transaction(self):
        with SQLiteManager(self.path) as manager:
            db = manager._get_conn()
            db.execute("BEGIN IMMEDIATE")
            yield db

    def mappings(self):
        with self.transaction() as db:
            return db.execute(
                "SELECT external_delivery_id,internal_delivery_id FROM DeliveryMapping"
            ).fetchall()

    def import_intent(self, internal_id, variables):
        """Freeze the complete command before its first request, including offset."""
        internal_id = internal_identity(internal_id)
        variables = dict(
            variables, idempotencyKey="import:" + digest(self.scope + [internal_id])
        )
        with self.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO IntegrationImportIntent VALUES(?,?,NULL)",
                (internal_id, canonical(variables)),
            )
            row = db.execute(
                "SELECT variables,response FROM IntegrationImportIntent WHERE internal_id=?",
                (internal_id,),
            ).fetchone()
            mapping = db.execute(
                "SELECT external_delivery_id FROM DeliveryMapping WHERE internal_delivery_id=?",
                (internal_id,),
            ).fetchone()
            if mapping and row[1] is None:
                raise RecoveryBlocked("Existing mapping forbids another import")
            return json.loads(row[0]), json.loads(row[1]) if row[1] else None

    def save_import_response(self, internal_id, response):
        with self.transaction() as db:
            db.execute(
                "UPDATE IntegrationImportIntent SET response=? WHERE internal_id=?",
                (canonical(response), internal_identity(internal_id)),
            )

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

    def head(self):
        with self.transaction() as db:
            return db.execute(
                "SELECT installation,admin_cursor,frontier FROM IntegrationScope"
            ).fetchone()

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
                if previous[2] != canonical(state):
                    raise RecoveryBlocked("Conflicting state at the same archive frontier")
                return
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

    def save_effect(self, db, installation, internal_id, event, effect):
        if event["origin"] != "CONVENTIONAL":
            raise RecoveryBlocked("Administrative event cannot produce commercial effects")
        if effect["type"] not in ("START_ROUTE", "COMPLETE_DELIVERY"):
            raise RecoveryBlocked("Unsupported commercial effect")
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
            effect, effectKey=key, origin="CONVENTIONAL", sourceEventId=event["eventId"],
            sourceKind=event["sourceKind"],
            deliveryId=event["deliveryId"], internalId=internal_id,
            installationId=installation, archiveSequence=event["archiveSequence"],
            routeId=event["routeId"], executionId=event["executionId"],
        )
        serialized = canonical(payload)
        previous = db.execute(
            "SELECT payload FROM IntegrationEffect WHERE effect_key=?", (key,)
        ).fetchone()
        if previous and previous[0] != serialized:
            raise RecoveryBlocked("Canonical effect identity changed")
        db.execute(
            "INSERT OR IGNORE INTO IntegrationEffect VALUES(?,?,?,?,?,'pending')",
            (key, event["deliveryId"], event["archiveSequence"],
             event["effectOrder"], serialized),
        )

    def pending(self):
        with self.transaction() as db:
            rows = db.execute(
                "SELECT effect_key,frontier,ordinal,payload FROM IntegrationEffect "
                "WHERE state <> 'confirmed'"
            ).fetchall()
        return [json.loads(row[3]) for row in sorted(
            rows, key=lambda row: (sequence(row[1]), row[2], row[0])
        )]

    def dispatch(self, connector):
        # Connector must atomically record key+payload hash with the ERP writes.
        # A crash after ERP commit retries the SAME identity and verifies its receipt.
        for effect in self.pending():
            with self.transaction() as db:
                db.execute(
                    "UPDATE IntegrationEffect SET state='inflight' "
                    "WHERE effect_key=? AND state<>'confirmed'", (effect["effectKey"],)
                )
            connector.apply_effect(effect)
            with self.transaction() as db:
                db.execute(
                    "UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?",
                    (effect["effectKey"],),
                )


class JointRecovery:
    def __init__(self, store, source, limit=200):
        self.store, self.source, self.limit = store, source, limit

    def validate_page(self, page, installation, frontier):
        if page.get("coverageComplete") is not True:
            raise RecoveryBlocked("Journal/index coverage is incomplete")
        if page.get("archiveInstallationId") != installation:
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
            if cursor and not next_cursor:
                raise RecoveryBlocked("Publication checkpoint cannot be discarded")
            if not page["exhausted"] and (not next_cursor or next_cursor == cursor or next_cursor in seen):
                raise RecoveryBlocked("Publication pagination did not advance")
            if page["exhausted"]:
                return items, next_cursor, state
            seen.add(next_cursor)
            cursor = next_cursor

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
        mappings = self.store.mappings()  # Includes EVERY archived mapping.
        for delivery_id, internal_id in mappings:
            cursor = self.store.execution_cursor(delivery_id)

            async def execution_fetch(after, cut):
                return await self.source.history_entity_events(
                    delivery_id, after, cut, self.limit
                )

            events, execution_end, state = await self.pages(
                execution_fetch, cursor, current_installation, frontier
            )
            if not state or state.get("deliveryId") != delivery_id:
                raise RecoveryBlocked("Missing authoritative identity at H")
            with self.store.transaction() as db:
                self.store.bind_installation(db, current_installation)
                for event in events:
                    if event["deliveryId"] != delivery_id:
                        raise RecoveryBlocked("History returned a different delivery")
                    self.store.save_event(db, current_installation, event)
                    if event["origin"] != "CONVENTIONAL" and event.get("effects"):
                        raise RecoveryBlocked("Administrative commercial effect rejected")
                    for effect in event["effects"]:
                        self.store.save_effect(db, current_installation, internal_id, event, effect)
                self.store.apply_projection(db, current_installation, frontier, state)
                db.execute(
                    "UPDATE IntegrationExecution SET cursor=? WHERE delivery_id=?",
                    (execution_end, delivery_id),
                )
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
                if event.get("origin") != "ADMINISTRATIVE" or event.get("effects"):
                    raise RecoveryBlocked("Invalid administrative feed")
                self.store.save_event(db, current_installation, event)
            db.execute(
                "UPDATE IntegrationScope SET admin_cursor=?,frontier=?",
                (admin_end, frontier),
            )
        return len(mappings)
