"""Opt-in real Firebird tests; always CREATE/DROP a new disposable database.

Set VELIDE_TEST_FIREBIRD_CLIENT to fbclient.dll (or libfbclient.so).
Optional VELIDE_TEST_FIREBIRD_HOST/USER/PASSWORD select the test server.
No existing ERP database is opened.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import time
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError

from connectors.farmax.farmax_repository import FarmaxRepository
from services.integration_recovery import RecoveryBlocked, digest


@pytest.fixture
def firebird(tmp_path):
    client = os.environ.get("VELIDE_TEST_FIREBIRD_CLIENT")
    if not client:
        pytest.skip("Set VELIDE_TEST_FIREBIRD_CLIENT for disposable Firebird qualification")
    import fdb

    fdb.load_api(client)
    database = str(tmp_path / "recovery.fdb")
    host = os.environ.get("VELIDE_TEST_FIREBIRD_HOST", "localhost")
    user = os.environ.get("VELIDE_TEST_FIREBIRD_USER", "SYSDBA")
    password = os.environ.get("VELIDE_TEST_FIREBIRD_PASSWORD", "masterkey")
    created = fdb.create_database(
        host=host, database=database, user=user, password=password,
    )
    created.close()
    engine = create_engine(URL.create(
        "firebird+fdb", username=user, password=password, host=host, database=database,
    ))
    try:
        with engine.begin() as db:
            ddl = (Path(__file__).parents[2] / "docs/farmax-recovery-receipts.sql").read_text()
            db.execute(text("\n".join(
                line for line in ddl.splitlines() if not line.startswith("--")
            ).rstrip().rstrip(";")))
            db.execute(text(
                "CREATE TABLE ENTREGAS (CD_VENDA INTEGER PRIMARY KEY, CD_ENTREGADOR INTEGER,"
                "HORA_SAIDA TIME,HORA_CHEGADA TIME,STATUS CHAR(1),CD_FILIAL INTEGER DEFAULT 1)"
            ))
            db.execute(text(
                "CREATE TABLE VENDAS (CD_VENDA INTEGER,CONCLUIDO CHAR(1),"
                "STATUS CHAR(1),HORAFINAL TIME,CD_FILIAL INTEGER DEFAULT 1)"
            ))
            db.execute(text("CREATE TABLE TEST_WRITES (SALE_ID INTEGER)"))
            db.execute(text("CREATE TABLE PARAMETROS (CD_FILIAL INTEGER)"))
            db.execute(text("CREATE TABLE VENDEDORES (CD_VENDEDOR INTEGER,CD_FILIAL INTEGER,"
                            "TIPO_FUNCIONARIO CHAR(1),STATUS CHAR(1),VENDEOUTRALOJA CHAR(1))"))
        with engine.begin() as db:
            db.execute(text("INSERT INTO PARAMETROS VALUES(1)"))
            db.execute(text("INSERT INTO VENDEDORES VALUES(42,2,'E','A','S')"))
            db.execute(text(
                "CREATE TRIGGER TEST_DELIVERY_WRITE FOR ENTREGAS ACTIVE AFTER UPDATE "
                "AS BEGIN INSERT INTO TEST_WRITES VALUES(NEW.CD_VENDA); END"
            ))
            db.execute(text("INSERT INTO ENTREGAS(CD_VENDA) VALUES(1)"))
            for _ in range(2):
                db.execute(text("INSERT INTO VENDAS(CD_VENDA) VALUES(1)"))
        yield FarmaxRepository(engine)
    finally:
        engine.dispose()
        cleanup = fdb.connect(host=host, database=database, user=user, password=password)
        cleanup.drop_database()


def effect(kind="COMPLETE_DELIVERY"):
    return dict(
        origin="CONVENTIONAL", type=kind, effectKey=digest(kind),
        sourceEventId="source", deliveryId="delivery", internalId="1",
        routeId="route", executionId="execution",
        occurredAt="2026-10-01T14:35:00-03:00",
    )


def test_firebird_atomic_receipt_multiple_sale_rows_and_lost_commit_reply(firebird, monkeypatch):
    engine = firebird._engine
    real_commit = engine.dialect.do_commit

    def lost_reply(connection):
        real_commit(connection)
        raise OSError("ERP committed but reply lost")

    monkeypatch.setattr(engine.dialect, "do_commit", lost_reply)
    with pytest.raises(OSError, match="reply lost"):
        firebird.apply_integration_effect(effect())
    monkeypatch.setattr(engine.dialect, "do_commit", real_commit)
    firebird.apply_integration_effect(effect())
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1
        assert db.execute(text("SELECT HORA_CHEGADA,STATUS FROM ENTREGAS")).fetchone() == (
            time(14, 35), "V",
        )
        assert db.execute(text("SELECT CONCLUIDO,STATUS,HORAFINAL FROM VENDAS")).fetchall() == [
            ("S", "V", time(14, 35)), ("S", "V", time(14, 35)),
        ]


def test_firebird_dispatch_restart_confirms_receipt_without_current_courier(firebird, tmp_path, monkeypatch):
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import RecoveryStore

    path = str(tmp_path / "tracking.db")
    store = RecoveryStore(path, "merchant", "Farmax", "branch")
    with SQLiteManager(path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.ADDED)
        db.add_mapping("courier", "42")
    dispatch = dict(effect("START_ROUTE"), courierId="courier")
    source_event = dict(
        eventId="source", sourceKind="ROUTE", deliveryId="delivery",
        origin="CONVENTIONAL", routeId="route", executionId="execution",
        archiveSequence="1", effectOrder=1,
    )
    with store.transaction() as db:
        store.save_effect(db, "installation", "1", source_event, dispatch)
    engine = firebird._engine
    real_commit = engine.dialect.do_commit

    def lost_reply(connection):
        real_commit(connection)
        raise OSError("lost commit reply")

    monkeypatch.setattr(engine.dialect, "do_commit", lost_reply)
    with pytest.raises(OSError, match="lost commit reply"):
        store.dispatch(FarmaxDeliveryUpdater(firebird, None, path))
    monkeypatch.setattr(engine.dialect, "do_commit", real_commit)
    with SQLiteManager(path) as db:
        db.delete_mapping_by_velide_id("courier")
    restarted = RecoveryStore(path, "merchant", "Farmax", "branch")
    restarted.dispatch(FarmaxDeliveryUpdater(firebird, None, path))
    assert restarted.pending() == []
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1
        assert db.execute(text(
            "SELECT CD_ENTREGADOR,HORA_SAIDA,STATUS FROM ENTREGAS"
        )).fetchone() == (42, time(14, 35), "R")


def test_firebird_rollback_removes_receipt_and_business_writes(firebird):
    with firebird._engine.begin() as db:
        db.execute(text("DELETE FROM VENDAS"))
    with pytest.raises(RecoveryBlocked, match="VENDAS"):
        firebird.apply_integration_effect(effect())
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 0
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 0
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() is None


def test_firebird_concurrent_duplicate_receipt_before_business_writes(firebird):
    barrier = Barrier(2)

    def before_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO VELIDE_EFFECT_RECEIPTS"):
            barrier.wait(timeout=10)  # Both transactions observed no receipt.

    engine = firebird._engine
    event.listen(engine, "before_cursor_execute", before_insert)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(firebird.apply_integration_effect, effect()) for _ in range(2)]
            results = []
            for future in futures:
                try:
                    future.result(timeout=20)
                    results.append("committed")
                except DBAPIError:
                    results.append("retry")
        assert sorted(results) == ["committed", "retry"]
    finally:
        event.remove(engine, "before_cursor_execute", before_insert)
    firebird.apply_integration_effect(effect())
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1
    with pytest.raises(RecoveryBlocked, match="mismatch"):
        firebird.apply_integration_effect(dict(effect(), occurredAt="2026-10-01T15:00:00-03:00"))


def test_firebird_legacy_pending_dispatch_cannot_regress_confirmed_completion(firebird, tmp_path):
    import asyncio
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import RecoveryStore
    from services.legacy_upgrade import LegacyUpgrade, plan

    store = RecoveryStore(str(tmp_path / "legacy.db"), "merchant", "Farmax", "branch")
    with SQLiteManager(store.path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.DELIVERED)
        db.add_mapping("courier", "42")
    evidence = dict(reviewer="Operator", reviewedAt="2026-10-01T17:00:00Z",
                    reference="reviewed-erp-export", sha256="a" * 64)

    def legacy_event(number, kind):
        return dict(
            eventId="event-" + str(number), sourceKind="ROUTE", deliveryId="delivery",
            publication=str(number), archiveSequence=str(number), effectOrder=number,
            origin="CONVENTIONAL", action=kind, before={}, after={},
            routeId="route", executionId="execution",
            effects=[dict(type=kind, occurredAt="2026-10-01T14:35:00-03:00",
                          courierId="courier" if kind == "START_ROUTE" else None)],
        )

    start = legacy_event(3, "START_ROUTE")
    completion = legacy_event(4, "COMPLETE_DELIVERY")
    value = plan(store, "unsafe-legacy-order")
    value["installationId"] = "installation"
    value["mappings"][0].update(
        baselineSequence="4", coverage="COMPLETE_THROUGH_BASELINE", evidence=evidence,
        legacyEvents=[
            dict(event=start, disposition="PENDING", evidence=evidence),
            dict(event=completion, disposition="CONFIRMED", evidence=evidence),
        ],
    )

    class Source:
        baselines = {}

        async def reconciliation_changes(self, *args):
            return dict(archiveInstallationId="installation", snapshotSequence="4",
                        coverageComplete=True, exhausted=True, nextCursor="admin-end", items=[])

        async def history_entity_events(self, *args):
            result = await self.reconciliation_changes()
            result.update(nextCursor="execution-end", state=dict(
                deliveryId="delivery", status="COMPLETED",
                outcomeReconciliationId=None, fulfilledByCourierId=None,
            ))
            return result

    # A legacy writer really completed the sale, with no modern receipt for start.
    firebird.apply_integration_effect(effect())
    rejected = False
    try:
        asyncio.run(LegacyUpgrade(store, Source()).apply(value))
        store.dispatch(FarmaxDeliveryUpdater(firebird, None, store.path))
    except RecoveryBlocked as exc:
        assert "Unsafe ERP effect order" in str(exc)
        rejected = True
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "V"
        assert db.execute(text("SELECT CONCLUIDO,STATUS FROM VENDAS")).fetchall() == [
            ("S", "V"), ("S", "V"),
        ]
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1
    assert rejected
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM IntegrationUpgrade").fetchone()[0] == 0

    # Also protect files already upgraded by the vulnerable release.
    with store.transaction() as db:
        pending_key = store.save_effect(db, "installation", "1", start, start["effects"][0])
        completed_key = store.save_effect(
            db, "installation", "1", completion, completion["effects"][0],
        )
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (completed_key,))
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    with pytest.raises(RecoveryBlocked, match="Unsafe ERP effect order"):
        restarted.dispatch(FarmaxDeliveryUpdater(firebird, None, store.path))
    assert [item["effectKey"] for item in restarted.pending()] == [pending_key]
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "V"
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1


def test_firebird_older_dispatch_receipt_confirms_without_regressing_later_completion(firebird, tmp_path):
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import RecoveryStore

    store = RecoveryStore(str(tmp_path / "receipts.db"), "merchant", "Farmax", "branch")
    with store.transaction() as db:
        for number, kind in [(3, "START_ROUTE"), (4, "COMPLETE_DELIVERY")]:
            source_event = dict(
                eventId="source-" + str(number), sourceKind="ROUTE", deliveryId="delivery",
                origin="CONVENTIONAL", routeId="route", executionId="execution",
                archiveSequence=str(number), effectOrder=number,
            )
            key = store.save_effect(
                db, "installation", "1", source_event, dict(effect(kind), courierId="courier"),
            )
    start, completion = store.pending()
    firebird.apply_integration_effect(start, 42)
    firebird.apply_integration_effect(completion)
    with store.transaction() as db:
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (key,))
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    restarted.dispatch(FarmaxDeliveryUpdater(firebird, None, store.path))
    assert restarted.pending() == []
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "V"
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 2
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 2
