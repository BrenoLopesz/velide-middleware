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
                "HORA_SAIDA TIME,HORA_CHEGADA TIME,STATUS CHAR(1))"
            ))
            db.execute(text(
                "CREATE TABLE VENDAS (CD_VENDA INTEGER,CONCLUIDO CHAR(1),"
                "STATUS CHAR(1),HORAFINAL TIME)"
            ))
            db.execute(text("CREATE TABLE TEST_WRITES (SALE_ID INTEGER)"))
        with engine.begin() as db:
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
