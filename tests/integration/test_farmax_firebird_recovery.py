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
            schema = Path(__file__).parents[1] / "fixtures/farmax_observer.sql"
            statements = [s.strip() for s in schema.read_text().split(";") if s.strip()]
            for statement in statements:
                if statement.startswith("CREATE"):
                    db.execute(text(statement))
            db.execute(text("CREATE TABLE TEST_WRITES (SALE_ID INTEGER)"))
        with engine.begin() as db:
            for statement in statements:
                if statement.startswith("INSERT"):
                    db.execute(text(statement))
            db.execute(text("INSERT INTO VENDEDORES VALUES(42,1,'Active courier','E','A')"))
            db.execute(text("UPDATE ENTREGAS SET CD_VENDA=1"))
            db.execute(text("UPDATE VENDAS SET CD_VENDA=1"))
            db.execute(text(
                "CREATE TRIGGER TEST_DELIVERY_WRITE FOR ENTREGAS ACTIVE AFTER UPDATE "
                "AS BEGIN INSERT INTO TEST_WRITES VALUES(NEW.CD_VENDA); END"
            ))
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
        source_context=dict(sale_id="1", branch_id="1", customer_id="10",
                            delivery_date="2026-11-11", sale_date="2026-11-11",
                            address="Rua A, 1", item_keys=[["101", "1"], ["102", "2"]]),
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
            ("S", "V", time(11, 5)), ("S", "V", time(11, 5)),
        ]


@pytest.mark.parametrize("with_start", [False, True])
def test_scoped_finish_uses_verified_facts_once(firebird, with_start):
    request = dict(effect(), occurredAt="2026-11-11T13:00:00-03:00")
    if with_start:
        request.update(startedAt="2026-11-11T12:00:00-03:00", courierId="courier")
    with firebird._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='V',CD_ENTREGADOR=42,HORA_SAIDA='11:45:00',HORA_CHEGADA='12:55:00'"))
        db.execute(text("UPDATE VENDAS SET STATUS='V'"))
        db.execute(text("DELETE FROM TEST_WRITES"))
    driver = 5 if with_start else None
    firebird.apply_integration_effect(request, driver)
    assert firebird.verify_integration_effect(request) is True
    with firebird._engine.begin() as db:
        assert db.execute(text("SELECT STATUS,CD_ENTREGADOR,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).one() == (
            "V", 5 if with_start else 42, time(12) if with_start else time(11, 45), time(13))
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1
        db.execute(text("UPDATE ENTREGAS SET HORA_CHEGADA='13:20:00'"))
    with pytest.raises(RecoveryBlocked, match="diverge"):
        firebird.apply_integration_effect(request, driver)
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT HORA_CHEGADA FROM ENTREGAS")).scalar() == time(13, 20)
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 2
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1


def test_scoped_cheque_trigger_rolls_back_all_items_delivery_and_receipt(firebird):
    with firebird._engine.begin() as db:
        db.execute(text("CREATE TRIGGER VENDAS_BIU0 FOR VENDAS ACTIVE BEFORE INSERT OR UPDATE POSITION 0 "
                        "AS BEGIN NEW.CHEQUE=''; END"))
        before = db.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all()
    with pytest.raises(RecoveryBlocked, match=r"VENDAS\.CHEQUE"):
        firebird.apply_integration_effect(effect())
    assert firebird.verify_integration_effect(effect()) is None
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all() == before
        assert db.execute(text("SELECT STATUS,HORA_CHEGADA FROM ENTREGAS")).one() == ("R", None)
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 0


def test_firebird_dispatch_restart_confirms_receipt_without_current_courier(firebird, tmp_path, monkeypatch):
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import RecoveryStore

    path = str(tmp_path / "tracking.db")
    store = RecoveryStore(path, "merchant", "Farmax", "1")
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
    # Fail the actual business commit, after installation of the item ledger.
    from connectors.farmax.projection_ledger import ProjectionLedger
    ProjectionLedger(engine).ensure()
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
    restarted = RecoveryStore(path, "merchant", "Farmax", "1")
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
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "R"


def test_corrections_after_ack_use_original_times_and_preserve_commercial_fields(tmp_path, firebird):
    import asyncio
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import JointRecovery, RecoveryStore

    path = str(tmp_path / "correct.db")
    store = RecoveryStore(path, "merchant", "Farmax", "1")
    with SQLiteManager(path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.ADDED)
        db.add_mapping("courier", "42")
    store.establish_execution_checkpoint("delivery", None, "fixture:no-prior-effects")
    engine = firebird._engine
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=NULL,HORA_SAIDA=NULL"))
        db.execute(text("DELETE FROM TEST_WRITES"))
    start = "2026-11-11T12:00:00-03:00"
    end = "2026-11-11T13:00:00-03:00"

    class Snapshot:
        def __init__(self, number, status, direction=None, event=None):
            self.head = str(number)
            self.state = dict(deliveryId="delivery", status=status, outcomeReconciliationId=None,
                              fulfilledByCourierId=None, execution=None)
            if status != "PENDING":
                finished = status == "COMPLETED"
                self.state["execution"] = dict(
                    executionId="start", routeId="route", courierId="courier",
                    action="ROUTE_COMPLETED" if finished else "ROUTE_STARTED",
                    eventId="end" if finished else "start", archiveSequence="4" if finished else "1",
                    startedAt=start, occurredAt=end if finished else start)
            if direction:
                self.state["logisticsCorrection"] = dict(
                    sequence=self.head, direction=direction, status=status, current=True,
                    routeId=None if direction == "REOPEN" else "route")
            self.events = []
            if event:
                facts = self.state["execution"]
                change = dict(type=event, occurredAt=facts["occurredAt"], courierId="courier")
                if status == "COMPLETED":
                    change["startedAt"] = start
                self.events.append(dict(eventId=facts["eventId"], deliveryId="delivery", sourceKind="ROUTE",
                                        origin="CONVENTIONAL", routeId="route", executionId="start",
                                        publication=self.head, archiveSequence=self.head, effectOrder=number,
                                        effects=[change]))

        async def reconciliation_changes(self, *args):
            return dict(archiveInstallationId="install", snapshotSequence=self.head, coverageComplete=True,
                        exhausted=True, nextCursor=self.head, items=[])

        async def history_entity_events(self, delivery, cursor, frontier, limit):
            return dict(await self.reconciliation_changes(), state=self.state,
                        items=[] if cursor == self.head else self.events)

    def recover(snapshot, expected, count):
        for _ in range(2):
            restarted = RecoveryStore(path, "merchant", "Farmax", "1")
            asyncio.run(JointRecovery(restarted, snapshot).run())
            restarted.dispatch(FarmaxDeliveryUpdater(firebird, None, path))
            assert not restarted.pending()
            with engine.connect() as db:
                assert db.execute(text("SELECT STATUS,CD_ENTREGADOR,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).one() == expected
                assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == count
                assert db.execute(text("SELECT STATUS,CHEQUE,CONCLUIDO,PRECO_TOTAL FROM VENDAS ORDER BY ORDEM")).all() == [
                    ("V" if expected[0] == "V" else "S", "retained", "S", price) for price in (10, 20)]

    transit, pending = ("R", 42, time(12), None), ("S", None, None, None)
    done = ("V", 42, time(12), time(13))
    recover(Snapshot(1, "IN_TRANSIT", event="START_ROUTE"), transit, 1)
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='12:55:00',CD_ENTREGADOR=5"))
    recover(Snapshot(2, "PENDING", "UNDO"), pending, 2)
    recover(Snapshot(3, "IN_TRANSIT", "REDO"), transit, 3)
    recover(Snapshot(4, "COMPLETED", event="COMPLETE_DELIVERY"), done, 4)
    recover(Snapshot(5, "IN_TRANSIT", "UNDO"), transit, 5)
    recover(Snapshot(6, "COMPLETED", "REDO"), done, 6)
    recover(Snapshot(7, "PENDING", "REOPEN"), pending, 7)
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 8


def test_scoped_reopen_preserves_unowned_items_and_reports_partial_after_lost_ack(tmp_path, firebird):
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from models.delivery_table_model import DeliveryRowStatus, scoped_effect_status
    from services.integration_recovery import RecoveryStore

    path = str(tmp_path / "partial.db")
    store = RecoveryStore(path, "merchant", "Farmax", "1")
    with SQLiteManager(path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.ADDED)
    with firebird._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='12:55:00'"))
        db.execute(text("UPDATE VENDAS SET STATUS='V'"))
        db.execute(text("DELETE FROM TEST_WRITES"))
    with store.transaction() as db:
        store.correct_execution(db, "install", "6", dict(
            deliveryId="delivery", status="PENDING", execution=None, logisticsCorrection=dict(
                direction="REOPEN", sequence="6", routeId=None, status="PENDING", current=True)), "1")
    updater = FarmaxDeliveryUpdater(firebird, None, path)
    request, = store.pending()
    assert updater.apply_effect(request) == "PARTIAL"  # Lose the SQLite acknowledgment.
    restarted = RecoveryStore(path, *store.scope)
    restarted.dispatch(FarmaxDeliveryUpdater(firebird, None, path))
    assert not restarted.pending()
    wait = restarted.outstanding_sales()["1"]
    assert scoped_effect_status("1", DeliveryRowStatus.ADDED, wait, 30)[0] == DeliveryRowStatus.PARTIAL
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT STATUS,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).one() == ("S", None, None)
        assert db.execute(text("SELECT STATUS,CHEQUE FROM VENDAS")).all() == [("V", "retained")] * 2
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 1


@pytest.mark.parametrize("status", ["E", "P"])
def test_checkout_wait_restarts_and_resumes_once(firebird, tmp_path, status):
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import RecoveryStore

    path = str(tmp_path / "wait.db")
    store = RecoveryStore(path, "merchant", "Farmax", "1")
    updater = FarmaxDeliveryUpdater(firebird, None, path)
    with SQLiteManager(path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.ADDED)
        db.add_mapping("courier", "42")
    with firebird._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='S',HORA_SAIDA=NULL,CD_ENTREGADOR=NULL"))
        db.execute(text("DELETE FROM TEST_WRITES"))
        db.execute(text("UPDATE VENDAS SET STATUS=:status,CONCLUIDO='N',HORAFINAL=NULL"), {"status": status})
    with store.transaction() as db:
        for i, kind in enumerate(["START_ROUTE", "COMPLETE_DELIVERY"], 1):
            event_row = dict(eventId=str(i), sourceKind="ROUTE", deliveryId="delivery",
                             origin="CONVENTIONAL", routeId="route", executionId="execution",
                             archiveSequence=str(i), effectOrder=i)
            store.save_effect(db, "installation", "1", event_row, dict(
                type=kind, occurredAt=f"2026-11-11T1{i}:00:00-03:00", courierId="courier"))
    store.dispatch(updater)
    assert [row["type"] for row in store.pending()] == ["COMPLETE_DELIVERY"]
    with firebird._engine.begin() as db:
        assert db.execute(text("SELECT STATUS,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).one() == ("R", time(11), None)
        assert db.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).all() == [(status, "N", None)] * 2
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1
        db.execute(text("UPDATE VENDAS SET STATUS='S'"))
        db.execute(text("UPDATE VENDAS SET CONCLUIDO='S',HORAFINAL='14:00:00' WHERE ID_PRODUTO=101"))
    store = RecoveryStore(path, "merchant", "Farmax", "1")
    store.dispatch(updater)
    assert len(store.pending()) == 1
    with firebird._engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET CONCLUIDO='S',HORAFINAL='14:00:00'"))
    store.dispatch(updater)
    store.dispatch(updater)
    assert not store.pending()
    with firebird._engine.connect() as db:
        assert db.execute(text("SELECT STATUS,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).one() == ("V", time(11), time(12))
        assert db.execute(text("SELECT CONCLUIDO,HORAFINAL FROM VENDAS")).all() == [("S", time(14))] * 2
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 2
        assert db.execute(text("SELECT COUNT(*) FROM TEST_WRITES")).scalar() == 2


def test_scoped_worker_checkout_wait_other_sale_and_lost_return_receipt(
        firebird, tmp_path, qtbot, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from api.sqlite_manager import DeliveryStatus, SQLiteManager
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    from services.integration_recovery import RecoveryStore
    from services.reconciliation_service import RecoveryWorker

    path = str(tmp_path / "worker.db")
    store = RecoveryStore(path, "merchant", "Farmax", "1")
    with SQLiteManager(path) as db:
        assert db.add_delivery_mapping("first", "1.0", DeliveryStatus.IN_PROGRESS)
        assert db.add_delivery_mapping("second", "2", DeliveryStatus.IN_PROGRESS)
    for delivery in ("first", "second"):
        store.establish_execution_checkpoint(delivery, "departure", "12:00 confirmed")
    engine = firebird._engine
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO ENTREGAS SELECT 2,CD_FILIAL,CD_CLIENTE,NOME,BAIRRO,DATA,STATUS,
                CD_ENTREGADOR,HORA_SAIDA,HORA_CHEGADA,ENVIADO,ID_OPERADOR_CAIXA_ORIGINAL
            FROM ENTREGAS WHERE CD_VENDA=1
        """))
        db.execute(text("""
            INSERT INTO VENDAS SELECT 2,CD_FILIAL,CD_CLIENTE,ID_PRODUTO,ORDEM,CD_PRODUTO,ID_VENDA,
                DATA_CAIXA,HORA,TEMPENDERECO,TEMPREFERENCIA,STATUS,CONCLUIDO,ENTREGA,TIPO_VENDA,
                TROCA,PRECO_TOTAL,HORAFINAL,CHEQUE FROM VENDAS WHERE CD_VENDA=1
        """))
        db.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N',HORAFINAL=NULL WHERE CD_VENDA=1"))
        db.execute(text("UPDATE CAIXA SET CD_VENDA=1"))

    class History:
        async def reconciliation_changes(self, *args):
            return dict(archiveInstallationId="i", snapshotSequence="10", nextCursor="admin",
                        exhausted=True, coverageComplete=True, items=[])

        async def history_entity_events(self, delivery, cursor, frontier, limit):
            page = await self.reconciliation_changes()
            page.update(nextCursor="returned", state=dict(
                deliveryId=delivery, status="COMPLETED", deletedAt=None,
                outcomeReconciliationId=None, fulfilledByCourierId=None,
            ))
            if cursor == "departure":
                sequence = "3" if delivery == "first" else "4"
                page["items"].append(dict(
                    eventId=delivery, sourceKind="ROUTE", deliveryId=delivery, origin="CONVENTIONAL",
                    routeId="route", executionId="execution", archiveSequence=sequence,
                    effectOrder=int(sequence), publication=sequence, effects=[
                        dict(type="COMPLETE_DELIVERY", occurredAt="2026-11-11T13:00:00-03:00"),
                    ],
                ))
            return page

    monkeypatch.setattr("services.reconciliation_service.IntegrationHistory", lambda *a, **kw: History())
    gateway = Mock()
    gateway.get_client.return_value.__aenter__ = AsyncMock()
    gateway.get_client.return_value.__aexit__ = AsyncMock(return_value=False)
    done, partial, errors = [], [], []

    def run():
        worker = RecoveryWorker(gateway, store, FarmaxDeliveryUpdater(firebird, None, path))
        worker.signals.done.connect(done.append)
        worker.signals.partial.connect(lambda count, waiting: partial.append((count, waiting)))
        worker.signals.error.connect(errors.append)
        worker.run()
        return worker

    worker = run()
    assert not worker.write_failed and worker.pending_sales == 1
    assert partial == [(2, 1)] and not done and not errors
    assert store.head() == ("i", "admin", "10")
    assert store.execution_cursor("first") == "returned"
    with SQLiteManager(path) as db:
        assert db.get_delivery_by_external_id("first") == ("1.0", DeliveryStatus.DELIVERED)
        assert db.get_active_deliveries() == []
    original, = store.pending()
    assert original["type"] == "COMPLETE_DELIVERY" and original["deliveryId"] == "first"
    wait = store.outstanding_sales()["1"]
    assert wait["kind"] == "CHECKOUT_PENDING" and "caixa" in wait["reason"]
    assert wait["since"] > 0
    with engine.connect() as db:
        assert db.execute(text("SELECT STATUS,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS ORDER BY CD_VENDA")).all() == [
            ("R", time(12), None), ("V", time(12), time(13)),
        ]
        assert db.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS WHERE CD_VENDA=1")).all() == [
            ("E", "N", None),
        ] * 2
        assert db.execute(text("SELECT SALE_ID FROM TEST_WRITES")).all() == [(2,)]
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1

    store = RecoveryStore(path, "merchant", "Farmax", "1")
    run()
    assert partial == [(2, 1)] * 2 and not done and not errors
    assert store.outstanding_sales() == {"1": wait}
    assert store.pending() == [original]
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET STATUS='S',CONCLUIDO='S',HORAFINAL='14:00:00' WHERE CD_VENDA=1"))
    real_commit = engine.dialect.do_commit

    def lose_reply(connection):
        real_commit(connection)
        raise OSError("lost return receipt")

    with monkeypatch.context() as fault:
        fault.setattr(engine.dialect, "do_commit", lose_reply)
        assert run().write_failed
    assert errors == ["lost return receipt"] and not done
    assert store.outstanding_sales() == {"1": dict(wait, state="inflight")}
    assert store.pending() == [original]
    store = RecoveryStore(path, "merchant", "Farmax", "1")
    run()
    run()
    assert done == [2, 2] and partial == [(2, 1)] * 2
    assert store.outstanding_sales() == {} and not store.pending()
    with store.transaction() as db:
        assert not db.execute("SELECT * FROM IntegrationEffectWait").fetchall()
    with engine.connect() as db:
        assert db.execute(text("SELECT SALE_ID FROM TEST_WRITES ORDER BY SALE_ID")).all() == [(1,), (2,)]
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 2
        assert db.execute(text(
            "SELECT STATUS,HORA_SAIDA,HORA_CHEGADA,ID_OPERADOR_CAIXA_ORIGINAL FROM ENTREGAS WHERE CD_VENDA=1"
        )).one() == ("V", time(12), time(13), 90)
        assert db.execute(text(
            "SELECT CONCLUIDO,HORAFINAL,CHEQUE FROM VENDAS WHERE CD_VENDA=1"
        )).all() == [("S", time(14), "retained")] * 2
        assert db.execute(text("SELECT ID_OPERADORCAIXA,VALOR FROM CAIXA WHERE CD_VENDA=1")).one() == (90, 30)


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
