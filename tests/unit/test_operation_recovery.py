import asyncio
import json
import sqlite3
from copy import deepcopy
from unittest.mock import Mock

import pytest

from api.sqlite_manager import DeliveryStatus, SQLiteManager
from services.integration_recovery import JointRecovery, RecoveryBlocked, RecoveryStore
from utils.velide_status_to_local import map_velide_status_to_local


def state(delivery="d", status="COMPLETED", provenance=None):
    return dict(deliveryId=delivery, status=status,
                outcomeReconciliationId=provenance, fulfilledByCourierId=None,
                execution={"routeId": "new-route", "executionId": "new-execution"})


def event(number, delivery="d", administrative=False, effect_type=None):
    return dict(
        eventId="event-" + str(number), deliveryId=delivery,
        sourceKind="DELIVERY" if administrative else "ROUTE",
        publication=str(number), archiveSequence=str(number),
        origin="ADMINISTRATIVE" if administrative else "CONVENTIONAL",
        action="REOPENED" if administrative else effect_type,
        before={}, after={}, routeId=None if administrative else "new-route",
        executionId=None if administrative else "new-execution", effectOrder=number,
        effects=[] if not effect_type else [
            dict(type=effect_type, occurredAt="2026-10-01T14:35:00-03:00",
                 courierId="courier-new" if effect_type == "START_ROUTE" else None)
        ],
    )


def page(items, cursor="end", exhausted=True, frontier="10", current=None):
    value = dict(archiveInstallationId="installation", snapshotSequence=frontier,
                 coverageComplete=True, exhausted=exhausted, nextCursor=cursor,
                 items=deepcopy(items))
    if current is not None:
        value["state"] = deepcopy(current)
    return value


class Source:
    def __init__(self):
        self.admin = [page([event(1, administrative=True)], "a1", False),
                      page([event(2, administrative=True)], "a2")]
        self.history = {
            "d": [
                page([event(3, effect_type="START_ROUTE")], "c3", False, current=state()),
                page([event(4, effect_type="COMPLETE_DELIVERY")], "c4", current=state()),
            ]
        }
        self.calls = []

    async def reconciliation_changes(self, cursor, frontier, limit):
        self.calls.append(("admin", cursor, frontier))
        return self.admin.pop(0)

    async def history_entity_events(self, delivery, cursor, frontier, limit):
        self.calls.append((delivery, cursor, frontier))
        return self.history[delivery].pop(0)


def setup(tmp_path, deliveries=("d",), baseline=True):
    path = str(tmp_path / "tracking.db")
    store = RecoveryStore(path, "merchant", "Farmax", "branch")
    with SQLiteManager(path) as db:
        for index, delivery in enumerate(deliveries):
            db.add_delivery_mapping(delivery, str(index + 1), DeliveryStatus.DELIVERED)
    if baseline:
        for delivery in deliveries:
            store.establish_execution_checkpoint(delivery, None, "fixture:no-prior-effects")
    return store


def test_offline_reconcile_reopen_new_execution_all_archived_mappings(tmp_path):
    store = setup(tmp_path, ("d", "unchanged-admin"))
    source = Source()
    source.history["unchanged-admin"] = [
        page([event(5, "unchanged-admin", effect_type="COMPLETE_DELIVERY")],
             "u5", current=state("unchanged-admin"))
    ]
    assert asyncio.run(JointRecovery(store, source).run()) == 2
    assert all(call[2] == "10" for call in source.calls[1:])
    assert ("unchanged-admin", None, "10") in source.calls
    assert [item["type"] for item in store.pending()] == [
        "START_ROUTE", "COMPLETE_DELIVERY", "COMPLETE_DELIVERY"
    ]
    with SQLiteManager(store.path) as db:
        assert db.get_active_deliveries() == []
        assert len(db.get_all_deliveries()) == 2
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM IntegrationEvent").fetchone()[0] == 5
    assert store.head() == ("installation", "a2", "10")
    assert store.execution_cursor("d") == "c4"


def test_effect_recovery_is_independent_of_newer_projection(tmp_path):
    store = setup(tmp_path)
    newer = state(status="IN_TRANSIT")
    with store.transaction() as db:
        store.bind_installation(db, "installation")
        store.apply_projection(db, "installation", "9007199254740995", newer)
    asyncio.run(JointRecovery(store, Source()).run())
    assert len(store.pending()) == 2
    with store.transaction() as db:
        row = db.execute("SELECT frontier,state FROM IntegrationProjection").fetchone()
        assert row == ("9007199254740995", json.dumps(newer, sort_keys=True, separators=(",", ":")))
    with SQLiteManager(store.path) as db:
        assert db.get_delivery_by_external_id("d")[1] == DeliveryStatus.IN_PROGRESS


def test_checkout_wait_blocks_only_the_same_sale(tmp_path):
    from services.integration_recovery import RecoveryDeferred

    store = setup(tmp_path)
    asyncio.run(JointRecovery(store, Source()).run())
    first, second = store.pending()
    with store.transaction() as db:
        store.save_effect(db, "installation", "999", dict(
            eventId="next", sourceKind="ROUTE", deliveryId="other", origin="CONVENTIONAL",
            routeId="route", executionId="execution", archiveSequence="99", effectOrder=1
        ), dict(type="START_ROUTE", occurredAt="2026-10-01T14:35:00-03:00", courierId="courier"))
    connector = Mock()
    connector.apply_effect.side_effect = [RecoveryDeferred("wait"), None]
    store.dispatch(connector)
    assert store.pending() == [first, second]
    assert [call.args[0]["deliveryId"] for call in connector.apply_effect.call_args_list] == ["d", "other"]


def test_crash_after_persistence_resumes_same_effects_and_confirmed_not_repeated(tmp_path):
    store = setup(tmp_path)
    asyncio.run(JointRecovery(store, Source()).run())
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    receipts, writes = set(), []

    class Connector:
        fail = True

        def apply_effect(self, effect):
            key = effect["effectKey"]
            if key not in receipts:
                receipts.add(key)
                writes.append((key, effect["occurredAt"]))
            if self.fail:
                self.fail = False
                raise OSError("reply lost after ERP commit")

    connector = Connector()
    with pytest.raises(OSError):
        restarted.dispatch(connector)
    assert len(restarted.pending()) == 2
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    restarted.dispatch(connector)
    restarted.dispatch(connector)
    assert len(writes) == 2 and restarted.pending() == []
    assert {time for _, time in writes} == {"2026-10-01T14:35:00-03:00"}


def test_repeated_catchup_deduplicates_confirmed_effects_separately_from_state(tmp_path):
    store = setup(tmp_path)
    connector = Mock()
    asyncio.run(JointRecovery(store, Source()).run())
    store.dispatch(connector)
    asyncio.run(JointRecovery(store, Source()).run())
    store.dispatch(connector)
    assert connector.apply_effect.call_count == 2
    assert store.pending() == []
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM IntegrationEvent").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM IntegrationEffect").fetchone()[0] == 2


def test_erp_failure_still_refreshes_committed_tracking_without_claiming_sync(tmp_path, qtbot):
    from config import ApiConfig, ReconciliationConfig, TargetSystem
    from services.reconciliation_service import ReconciliationService
    tracking = Mock()
    tracking._sqlite.db_path = str(tmp_path / "tracking.db")
    service = ReconciliationService(
        Mock(), tracking,
        ApiConfig(velide_server="https://example.invalid",
                  velide_websockets_server="wss://example.invalid"),
        TargetSystem.FARMAX,
        ReconciliationConfig(merchant_id="merchant", branch_id="branch"),
    )
    finished = Mock()
    changed = Mock()
    service.sync_finished.connect(finished)
    service.projection_changed.connect(changed)
    service._handle_error("ERP unavailable after persistence")
    tracking.reload_committed.assert_called_once()
    changed.assert_called_once()
    finished.assert_not_called()


def test_checkpoint_does_not_advance_over_missing_page_or_index_coverage(tmp_path):
    store = setup(tmp_path)
    source = Source()
    source.history["d"][1]["coverageComplete"] = False
    with pytest.raises(RecoveryBlocked, match="coverage"):
        asyncio.run(JointRecovery(store, source).run())
    assert store.head() == (None, None, None)
    assert store.execution_cursor("d") is None
    assert store.pending() == []


@pytest.mark.parametrize("mutation", [
    lambda source: source.admin[1].update(snapshotSequence="11"),
    lambda source: source.admin[1].update(archiveInstallationId="other"),
    lambda source: source.admin[0].update(nextCursor=None),
    lambda source: source.history["d"][1].update(state=None),
])
def test_incomplete_or_incomparable_sources_fail_closed(tmp_path, mutation):
    store = setup(tmp_path)
    source = Source()
    mutation(source)
    with pytest.raises(RecoveryBlocked):
        asyncio.run(JointRecovery(store, source).run())
    assert store.head() == (None, None, None)
    assert store.pending() == []


def test_unproven_bootstrap_does_not_mark_history_processed(tmp_path):
    store = setup(tmp_path, baseline=False)
    with pytest.raises(RecoveryBlocked, match="baseline"):
        asyncio.run(JointRecovery(store, Source()).run())
    assert store.head() == (None, None, None)
    assert store.pending() == []


def test_restart_between_deliveries_preserves_distinct_checkpoints(tmp_path):
    store = setup(tmp_path, ("d", "other"))
    source = Source()
    source.history["other"] = [page([], current=state("other"))]
    source.history["other"][0]["coverageComplete"] = False
    with pytest.raises(RecoveryBlocked):
        asyncio.run(JointRecovery(store, source).run())
    assert store.execution_cursor("d") == "c4"
    assert store.execution_cursor("other") is None
    assert store.head()[1] is None
    assert len(store.pending()) == 2


def test_installation_and_tenant_rebinding_rejected(tmp_path):
    store = setup(tmp_path)
    asyncio.run(JointRecovery(store, Source()).run())
    with pytest.raises(RecoveryBlocked, match="scope"):
        RecoveryStore(store.path, "other-merchant", "Farmax", "branch")
    source = Source()
    source.admin[0]["archiveInstallationId"] = "new-installation"
    with pytest.raises(RecoveryBlocked, match="installation"):
        asyncio.run(JointRecovery(store, source).run())


def test_administrative_effects_never_commit_or_emit(tmp_path):
    store = setup(tmp_path)
    source = Source()
    source.history["d"][0]["items"][0]["origin"] = "ADMINISTRATIVE"
    with pytest.raises(RecoveryBlocked, match="Administrative"):
        asyncio.run(JointRecovery(store, source).run())
    assert store.pending() == []
    assert store.execution_cursor("d") is None


def test_reopen_reactivates_same_mapping_and_old_reopen_cannot_regress(tmp_path, qtbot):
    from services.sqlite_service import SQLiteService
    from services.tracking_persistence_service import TrackingPersistenceService
    store = setup(tmp_path)
    tracking = TrackingPersistenceService(SQLiteService(store.path))
    tracking.recovery_store = store
    with store.transaction() as db:
        store.bind_installation(db, "installation")
        store.apply_projection(db, "installation", "20", state(status="PENDING"))
    tracking.reload_committed()
    assert tracking.get_tracked_ids() == [1.0]
    assert tracking.get_external_id(1) == "d"
    assert not tracking.reserve_id(1)
    with store.transaction() as db:
        store.apply_projection(db, "installation", "30", state())
        store.apply_projection(db, "installation", "20", state(status="PENDING"))
    tracking.reload_committed()
    assert tracking.get_tracked_ids() == []
    assert tracking.is_tracked(1)
    assert tracking.get_external_id(1) == "d"


def test_soft_delete_after_reopen_survives_restart_until_explicit_restoration(tmp_path, qtbot):
    from models.delivery_table_model import DeliveryRowStatus, map_db_status_to_ui
    from services.sqlite_service import SQLiteService
    from services.tracking_persistence_service import TrackingPersistenceService

    store = setup(tmp_path)
    connector = Mock()
    asyncio.run(JointRecovery(store, Source()).run())
    store.dispatch(connector)

    def recover(frontier, current, events=()):
        source = Source()
        source.admin = [page([], "a" + frontier, frontier=frontier)]
        source.history["d"] = [page(list(events), "c" + frontier, frontier=frontier, current=current)]
        return asyncio.run(JointRecovery(store, source).run())

    pending = dict(state(status="PENDING"), execution=None, deletedAt=None)
    assert recover("20", pending, [event(20, administrative=True)]) == 1
    with SQLiteManager(store.path) as db:
        assert db.get_active_deliveries() == [("d", "1", DeliveryStatus.ADDED)]
    deleted = dict(pending, deletedAt="2026-10-03T15:45:00Z")
    assert recover("30", deleted) == 1
    store = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    tracking = TrackingPersistenceService(SQLiteService(store.path))
    tracking.recovery_store = store
    tracking.initialize()
    assert tracking.get_external_id(1) == "d" and not tracking.reserve_id(1)
    assert tracking.get_active_monitored_ids() == tracking.get_tracked_ids() == []
    assert tracking.history_display_ids() == [1]
    assert map_db_status_to_ui(tracking.get_current_status(1)) == DeliveryRowStatus.REMOVED
    with SQLiteManager(store.path) as db:
        assert db.get_active_deliveries() == []
        assert db.get_all_deliveries() == [("d", "1", DeliveryStatus.REMOVED)]
    with store.transaction() as db:
        store.apply_projection(db, "installation", "20", pending)
        assert json.loads(db.execute("SELECT state FROM IntegrationProjection").fetchone()[0]) == deleted
    with pytest.raises(RecoveryBlocked, match="Conflicting state"):
        recover("30", pending)
    with pytest.raises(RecoveryBlocked, match="deletedAt"):
        recover("40", state(status="PENDING"))
    assert store.head() == ("installation", "a30", "30")
    assert store.execution_cursor("d") == "c30"
    tracking.reload_committed()
    assert tracking.is_archived(1)
    assert recover("40", pending) == 1
    tracking.reload_committed()
    assert tracking.get_active_cache_snapshot() == [("1", "d", DeliveryStatus.ADDED)]
    assert not tracking.reserve_id(1)
    assert recover("50", dict(pending, status="CANCELLED")) == 1
    tracking.reload_committed()
    assert tracking.is_archived(1)
    assert map_db_status_to_ui(tracking.get_current_status(1)) == DeliveryRowStatus.CANCELLED
    assert store.mappings() == [("d", "1")]
    assert store.execution_cursor("d") == "c50"
    with store.transaction() as db:
        assert db.execute("SELECT proof FROM IntegrationExecution").fetchone() == ("fixture:no-prior-effects",)
        assert db.execute("SELECT count(*) FROM IntegrationEvent").fetchone() == (5,)
        assert db.execute("SELECT count(*) FROM IntegrationEffect WHERE state='confirmed'").fetchone() == (2,)
    store.dispatch(connector)
    assert connector.apply_effect.call_count == 2


def test_previous_scoped_schema_repairs_existing_deleted_projection_offline(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE DeliveryMapping(
                external_delivery_id TEXT PRIMARY KEY, internal_delivery_id TEXT UNIQUE,
                status TEXT CHECK(status IN ('ADICIONADO','INDETERMINADO')),
                deliveryman_id TEXT, create_at TIMESTAMP, updated_at TIMESTAMP);
            INSERT INTO DeliveryMapping VALUES('d','1.0','ADICIONADO',NULL,'2000','2001');
            INSERT INTO DeliveryMapping VALUES('live','2','ADICIONADO',NULL,'2000','2001');
            CREATE TABLE IntegrationProjection(delivery_id TEXT PRIMARY KEY, installation TEXT,
                                               frontier TEXT, state TEXT);
            CREATE TABLE IntegrationExecution(delivery_id TEXT PRIMARY KEY, cursor TEXT, proof TEXT);
            INSERT INTO IntegrationExecution VALUES('d','checkpoint','proof');
        """)
        for delivery, deleted in (("d", "2026-10-02T13:00:00Z"), ("live", None)):
            current = dict(state(delivery, "PENDING"), deletedAt=deleted, execution=None)
            db.execute("INSERT INTO IntegrationProjection VALUES(?,'installation','30',?)",
                       (delivery, json.dumps(current)))
    store = RecoveryStore(path, "merchant", "Farmax", "branch")
    with SQLiteManager(path) as manager:
        assert manager.get_active_deliveries() == [("live", "2", DeliveryStatus.ADDED)]
        assert manager.get_delivery_by_external_id("d") == ("1.0", DeliveryStatus.REMOVED)
    assert store.execution_cursor("d") == "checkpoint"


def test_board_absence_and_notifications_have_no_commercial_effect(qtbot):
    from services.velide_action_handler import VelideActionHandler
    handler = VelideActionHandler(Mock())
    commercial = Mock()
    recovery = Mock()
    handler.delivery_delivered.connect(commercial)
    handler.delivery_in_route.connect(commercial)
    handler.recovery_requested.connect(recovery)
    for name in ("END_ROUTE", "ROUTE_RECONCILED", "DELIVERY_REOPENED"):
        handler.handle_action(Mock(action_type=name))
    assert recovery.call_count == 3
    commercial.assert_not_called()


@pytest.mark.parametrize("status,provenance,expected", [
    ("INDETERMINATE", "r", DeliveryStatus.INDETERMINATE),
    ("COMPLETED", "r", DeliveryStatus.RECONCILED_COMPLETED),
    ("COMPLETED", None, DeliveryStatus.DELIVERED),
    ("PENDING", None, DeliveryStatus.ADDED),
    ("IN_TRANSIT", None, DeliveryStatus.IN_PROGRESS),
    ("CANCELLED", None, DeliveryStatus.CANCELLED),
])
def test_explicit_status_and_provenance(status, provenance, expected):
    assert map_velide_status_to_local(status, provenance) == expected


@pytest.mark.parametrize("status,provenance,author", [
    ("UNKNOWN", None, None), ("INDETERMINATE", None, None),
    ("PENDING", "r", None), ("COMPLETED", None, "courier"),
])
def test_unknown_or_inconsistent_state_never_falls_back(status, provenance, author):
    with pytest.raises(ValueError):
        map_velide_status_to_local(status, provenance, author)


def test_old_sqlite_schema_migrates_and_never_prunes_identity(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as db:
        db.execute("""
            CREATE TABLE DeliveryMapping(
                external_delivery_id TEXT PRIMARY KEY, internal_delivery_id TEXT UNIQUE,
                status TEXT CHECK(status IN ('ENTREGUE')), deliveryman_id TEXT,
                create_at TIMESTAMP, updated_at TIMESTAMP)
        """)
        db.execute("INSERT INTO DeliveryMapping VALUES('d','1','ENTREGUE',NULL,'2000','2000')")
    with SQLiteManager(path) as db:
        assert db.prune_old_deliveries(1) == 0
        assert db.update_delivery_status("d", DeliveryStatus.INDETERMINATE)
        assert db.get_delivery_by_internal_id("1") == ("d", DeliveryStatus.INDETERMINATE)


def test_persisted_effects_resume_even_when_history_server_is_unavailable(tmp_path, qtbot):
    from unittest.mock import AsyncMock
    from services.reconciliation_service import RecoveryWorker

    store = setup(tmp_path)
    asyncio.run(JointRecovery(store, Source()).run())
    connector = Mock()
    # The previous process persisted everything and died before dispatch.
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    gateway = Mock()
    client = gateway.get_client.return_value
    client.__aenter__ = AsyncMock(side_effect=OSError("server offline"))
    client.__aexit__ = AsyncMock()
    with pytest.raises(OSError, match="server offline"):
        asyncio.run(RecoveryWorker(gateway, restarted, connector).recover())
    assert connector.apply_effect.call_count == 2
    assert restarted.pending() == []


def test_scheduler_resumes_committed_outbox_without_authentication(tmp_path, qtbot, monkeypatch):
    from config import ApiConfig, ReconciliationConfig, TargetSystem
    from services.reconciliation_service import ReconciliationService

    store = setup(tmp_path)
    asyncio.run(JointRecovery(store, Source()).run())
    gateway, tracking, connector = Mock(), Mock(), Mock()
    gateway.is_ready.return_value = False
    gateway.get_client.return_value = None
    tracking._sqlite.db_path = store.path
    service = ReconciliationService(
        gateway, tracking,
        ApiConfig(velide_server="https://example.invalid",
                  velide_websockets_server="wss://example.invalid"),
        TargetSystem.FARMAX,
        ReconciliationConfig(enabled=True, merchant_id="merchant", branch_id="branch"),
    )
    service.connector = connector
    pool = Mock()
    pool.start.side_effect = lambda worker: worker.run()
    monkeypatch.setattr(
        "services.reconciliation_service.QThreadPool.globalInstance", lambda: pool,
    )
    finished, failed = Mock(), Mock()
    service.sync_finished.connect(finished)
    service.sync_error.connect(failed)
    service.trigger_reconciliation()
    assert store.pending() == []
    assert connector.apply_effect.call_count == 2
    failed.assert_called_once()
    finished.assert_not_called()  # ERP delivery does not certify server catch-up.


def test_erp_outage_does_not_prevent_new_authoritative_catchup(tmp_path, qtbot, monkeypatch):
    from unittest.mock import AsyncMock
    from services.reconciliation_service import RecoveryWorker

    store = setup(tmp_path)
    asyncio.run(JointRecovery(store, Source()).run())
    source = Source()
    source.admin = [page([], cursor="a20", frontier="20")]
    source.history["d"] = [
        page([], cursor="c20", frontier="20", current=state(status="PENDING")),
    ]
    monkeypatch.setattr("services.reconciliation_service.IntegrationHistory",
                        lambda *args, **kwargs: source)
    gateway, connector = Mock(), Mock()
    gateway.get_client.return_value.__aenter__ = AsyncMock()
    gateway.get_client.return_value.__aexit__ = AsyncMock()
    connector.apply_effect.side_effect = OSError("ERP offline")
    with pytest.raises(OSError, match="ERP offline"):
        asyncio.run(RecoveryWorker(gateway, store, connector).recover())
    with SQLiteManager(store.path) as db:
        assert db.get_delivery_by_external_id("d")[1] == DeliveryStatus.ADDED
    assert store.head() == ("installation", "a20", "20")
    assert len(store.pending()) == 2


@pytest.mark.parametrize("later_state", ["confirmed", "inflight"])
@pytest.mark.parametrize("earlier_type", ["START_ROUTE", "COMPLETE_DELIVERY"])
def test_existing_outbox_never_writes_older_effect_over_later_applied_effect(
    tmp_path, later_state, earlier_type,
):
    store = setup(tmp_path)
    with store.transaction() as db:
        earlier = event(3, effect_type=earlier_type)
        key = store.save_effect(db, "installation", "1.0", earlier, earlier["effects"][0])
        later = event(4, effect_type="START_ROUTE")
        later.update(routeId="next-route", executionId="next-execution")
        later_key = store.save_effect(db, "installation", "1", later, later["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state=? WHERE effect_key=?", (later_state, later_key))
    connector = Mock()
    connector.verify_effect.return_value = None
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    with pytest.raises(RecoveryBlocked, match="Unsafe ERP effect order"):
        restarted.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert restarted.pending()[0]["effectKey"] == key


def test_older_effect_with_matching_receipt_can_be_confirmed_without_replaying(tmp_path):
    store = setup(tmp_path)
    with store.transaction() as db:
        for number, kind in [(3, "START_ROUTE"), (4, "COMPLETE_DELIVERY")]:
            item = event(number, effect_type=kind)
            key = store.save_effect(db, "installation", "1", item, item["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (key,))
    connector = Mock()
    connector.verify_effect.return_value = True
    store.dispatch(connector)
    connector.apply_effect.assert_not_called()
    connector.verify_effect.assert_called_once()
    assert store.pending() == []


def test_confirmed_effect_for_another_erp_order_does_not_block_pending_write(tmp_path):
    store = setup(tmp_path, ("d", "other"))
    with store.transaction() as db:
        earlier = event(3, effect_type="START_ROUTE")
        store.save_effect(db, "installation", "1", earlier, earlier["effects"][0])
        later = event(4, delivery="other", effect_type="COMPLETE_DELIVERY")
        key = store.save_effect(db, "installation", "2", later, later["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (key,))
    connector = Mock()
    store.dispatch(connector)
    connector.apply_effect.assert_called_once()
    connector.verify_effect.assert_not_called()
    assert store.pending() == []


def test_ambiguous_effect_order_cannot_use_effect_hash_to_choose_destructive_writes(tmp_path):
    store = setup(tmp_path)
    with store.transaction() as db:
        for kind in ("START_ROUTE", "COMPLETE_DELIVERY"):
            item = event(3, effect_type=kind)
            store.save_effect(db, "installation", "1", item, item["effects"][0])
    connector = Mock()
    connector.verify_effect.return_value = None
    with pytest.raises(RecoveryBlocked, match="Unsafe ERP effect order"):
        store.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert len(store.pending()) == 2
