"""Two real Farmax pollers, one disposable Firebird, separate desktop journals.

Only the rollout server and remote delivery responses are synthetic. No
credentials, merchant data or installed configuration are used.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

import httpx
import pytest
from PyQt5.QtCore import QThreadPool
from sqlalchemy import text

from api.sqlite_manager import SQLiteManager
from backend_profiles import ownership_for, prepare_profile_state, select_backend
from connectors.farmax.cancellation import cancellation_progress
from connectors.farmax.errors import FarmaxWaitingError
from connectors.farmax.farmax_delivery_ingestor import FarmaxDeliveryIngestor
from connectors.farmax.farmax_repository import FarmaxRepository
from local_upgrade import upgrade_installation
from main import build_services
from test_farmax_end_to_end import (CONNECTION, COURIER, MERCHANT, NativeHttp, Session, native_state,
                                   worker_event_loop_policy as worker_event_loop_policy)
from test_firebird_dialect import firebird as firebird
from test_middleware_rollout import rollout as rollout


def insert_sale(engine, sale, day, presale=None):
    with engine.begin() as conn:
        values = {"sale": sale, "day": day, "reference": "test-" + str(sale)}
        conn.execute(text("""INSERT INTO VENDAS
            (CD_VENDA, CD_FILIAL, CD_CLIENTE, ID_PRODUTO, ORDEM, CD_PRODUTO,
             ID_VENDA, DATA_CAIXA, HORA, TEMPENDERECO, STATUS, CONCLUIDO, ENTREGA, TIPO_VENDA)
            VALUES (:sale,1,10,101,1,'A00001',:reference,:day,'11:00:00','Rua A, 1','S','S','S','V')"""), values)
        conn.execute(text("""INSERT INTO ENTREGAS
            (CD_VENDA, CD_FILIAL, CD_CLIENTE, NOME, BAIRRO, DATA, STATUS)
            VALUES (:sale,1,10,'TESTE','Centro',:day,'S')"""), values)
        if presale:
            conn.execute(text("UPDATE VENDAS SET STATUS=:status,CONCLUIDO='N' WHERE CD_VENDA=:sale"),
                         {"status": presale, "sale": sale})


@contextmanager
def desktop(qtbot, config, root, engine):
    upgrade = upgrade_installation(config, root)
    registry, profiles = prepare_profile_state(upgrade.settings, root)
    services, journals, pollers, errors = {}, {}, {}, []
    try:
        for name, profile in profiles.items():
            services[name] = build_services(profile, upgrade, ownership_for(registry, name))
            tracking = services[name].tracking_persistence
            journals[name] = tracking.journal.journal
            tracking.journal.error.connect(errors.append)
            with qtbot.waitSignal(tracking.hydrated, timeout=10000):
                tracking.initialize()
            tracking._cleanup_service.stop_routine()
            repo = FarmaxRepository(engine, journal=journals[name])
            pollers[name] = FarmaxDeliveryIngestor(repo, tracking)
            pollers[name].error_occurred.connect(errors.append)

        def scan(*names):
            for name in names:
                pollers[name].start()
            qtbot.waitUntil(lambda: all(not pollers[n]._is_processing_cycle for n in names), timeout=15000)
            for name in names:
                pollers[name].stop()
            assert not errors

        yield registry, journals, scan
    finally:
        for poller in pollers.values():
            poller.stop()
        for service in services.values():
            service.deliveries.stop_listening()
            service.tracking_persistence._cleanup_service.stop_routine()
            service.tracking_persistence.journal.pool.waitForDone()
        QThreadPool.globalInstance().waitForDone()


@pytest.mark.parametrize("presale", [None, "P", "E"])
def test_pilot_two_pollers_restart_switch_back_and_route_original_owner(
        rollout, firebird, qtbot, presale):  # noqa: F811 - imported pytest fixtures
    coordinator, server, _, bundle, _ = rollout
    config, root = coordinator.config_path, coordinator.bundle_dir
    _, engine = firebird
    server.future_only = True
    coordinator.discover()
    coordinator.prepare(bundle)
    assert coordinator.begin()["state"] == "READY"
    result = coordinator.poll()
    assert result.settings.active_backend == "legacy"
    _, profiles = prepare_profile_state(result.settings, root)
    # Age only the disposable installation timestamps. A fresh INSERT log
    # for an old commercial sale must not bypass either intake cutoff.
    now = datetime.utcnow()
    for profile in profiles.values():
        with sqlite3.connect(profile.sqlite_path) as db:
            db.execute("UPDATE UpgradeInstallation SET adopted_at=?", (now - timedelta(days=2),))
    day = (now - timedelta(days=1)).date()
    insert_sale(engine, 120, day - timedelta(days=10), presale)
    insert_sale(engine, 124, day, presale)
    with desktop(qtbot, config, root, engine) as (registry, journals, scan):
        scan("native", "legacy")
        assert registry.owner("120") is None
        assert registry.owner("124") == "legacy"
        assert journals["legacy"].claim()["internal_id"] == "124"
        assert journals["legacy"].imported("124", "legacy-124")
        assert journals["native"].claim(native=True) is None
        select_backend(config, root, "native", registry)
        insert_sale(engine, 125, day, presale)
        # The non-owner sees it first and the application exits before
        # the selected connection has a chance to drain the receipt.
        scan("legacy")
        assert registry.owner("125") == "native"
        assert journals["legacy"].claim() is None
        select_backend(config, root, "legacy", registry)

    insert_sale(engine, 126, day)
    with desktop(qtbot, config, root, engine) as (registry, journals, scan):
        scan("legacy", "native")
        legacy, native = journals["legacy"], journals["native"]
        assert registry.selected() == "legacy"
        assert registry.owned_ids("legacy") == {"123", "124", "126"}
        assert registry.owned_ids("native") == {"125"}
        assert legacy.claim()["internal_id"] == "126"
        assert legacy.imported("126", "legacy-126")
        assert native.claim(native=True)["internal_id"] == "125"
        assert native.accepted_job("125", "job-125")
        with SQLiteManager(native.path) as db:
            assert db.add_mapping(COURIER, "5")
        with SQLiteManager(legacy.path) as db:
            assert db.get_local_id("old-courier") == "5"
            assert not db.get_local_id(COURIER)
        repo = FarmaxRepository(engine, journal=native)
        for revision, status, expected in (("1", "IN_TRANSIT", "R"), ("2", "COMPLETED", "V")):
            state = native_state(125, status, revision, completed="2026-11-11T16:00:00Z" if expected == "V" else None)
            native.native_states([state])
            effect = native.next_effect()
            if presale and status == "COMPLETED":
                with pytest.raises(FarmaxWaitingError, match="pré-venda"):
                    native.apply_effect(effect["sequence"], effect["generation"], repo, "America/Sao_Paulo", lambda: True)
                with engine.begin() as conn:
                    assert conn.execute(text("SELECT STATUS FROM ENTREGAS WHERE CD_VENDA=125")).scalar() == "R"
                    assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS WHERE CD_VENDA=125")).one() == (presale, "N", None)
                    # Only the cashier changes the commercial sale. Neither
                    # connection may rediscover it as a second delivery.
                    conn.execute(text("UPDATE VENDAS SET STATUS='S',CONCLUIDO='S' WHERE CD_VENDA IN (124,125)"))
            receipt = native.apply_effect(effect["sequence"], effect["generation"], repo, "America/Sao_Paulo", lambda: True)
            assert native.effect_result(effect["sequence"], generation=effect["generation"], observation=receipt)
            native.native_states([state])
            assert not native.next_effect()
            with engine.connect() as conn:
                assert conn.execute(text("SELECT STATUS,CD_ENTREGADOR FROM ENTREGAS WHERE CD_VENDA=125")).one() == (expected, 5)
        scan("native", "legacy")
        assert legacy.claim() is None and native.claim(native=True) is None
        assert not legacy.get_order("125") and not native.get_order("126")
        assert not native.get_order("124") and not native.get_order("120") and not legacy.get_order("120")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG WHERE ACTION='UPDATE'")).scalar() == 2
            assert conn.execute(text("SELECT COUNT(*) FROM ENTREGAS WHERE STATUS='S'")).scalar() == 3


@pytest.mark.parametrize("retain_delivery", [False, True])
def test_delivery_presale_reaches_native_api_once_before_checkout_and_can_be_removed(
        firebird, tmp_path, monkeypatch, qtbot, worker_event_loop_policy, retain_delivery):  # noqa: F811
    repo, engine = firebird
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE ENTREGAS ADD ENDERECO VARCHAR(200)"))
        conn.execute(text("ALTER TABLE ENTREGAS ADD REFERENCIA VARCHAR(100)"))
        conn.execute(text("ALTER TABLE VENDAS ADD TEMPBAIRRO VARCHAR(100)"))
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM CAIXA"))
        conn.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N',TIPO_VENDA='V',HORAFINAL=NULL,TEMPBAIRRO='Centro'"))
        conn.execute(text("""UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=NULL,HORA_SAIDA=NULL,
            ENDERECO='Rua A, 1',REFERENCIA='Near square'"""))
        # The fixture header predates its triggers.
        conn.execute(text("INSERT INTO DELIVERYLOG(CD_VENDA,ACTION) VALUES(123,'INSERT')"))
    server, imports = NativeHttp(), []

    def handle(request):
        body = json.loads(request.content)
        if "importIntegrationOrder" not in body["query"]:
            return server.handle(request)
        data = body["variables"]["input"]
        assert request.headers["X-Merchant-ID"] == data["merchantId"] == MERCHANT
        assert data["integration"]["externalOrderId"] == "123"
        assert data["integration"]["connectionId"] == CONNECTION
        assert data["integration"]["sourceContext"]["branch_id"] == "1"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).all() == [("E", "N", None)] * 2
            assert not conn.execute(text("SELECT 1 FROM CAIXA")).all()
        imports.append(data)
        return httpx.Response(200, json={"data": {"importIntegrationOrder": {"success": True, "jobId": "job-123"}}})

    client = httpx.AsyncClient

    def http(*args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handle), trust_env=False)
        return client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", http)
    session = Session(qtbot, engine, tmp_path / "native.db", server)
    session.journal.farmax_dispatch.config.allow_presale_dispatch = True
    poller = FarmaxDeliveryIngestor(session.repo, session.persistence)
    poller.error_occurred.connect(session.errors.append)

    def enqueue(orders):
        for order in orders:
            session.dispatcher.queue_add(order.internal_id, order)

    poller.orders_received.connect(enqueue)
    try:
        session.start()
        poller.start()
        session.wait(lambda: imports and session.journal.get_order("123")["job_id"] == "job-123"
                     and not poller._is_processing_cycle)
        poller.stop()
        session.journal.native_states([native_state(123)])
        assert session.journal.get_order("123")["submission"] == "IMPORTED"
        poller.start()
        session.wait(lambda: not poller._is_processing_cycle and not session.dispatcher._busy)
        poller.stop()
        assert len(imports) == 1
        opened = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
        assert session.journal.record_farmax_progress("123", opened)["decision"] == "ACTIVE"
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET STATUS='I',CONCLUIDO='S'"))
            if not retain_delivery:
                conn.execute(text("DELETE FROM ENTREGAS"))
        evidence = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
        assert evidence["decision"] == ("UNRESOLVED" if retain_delivery else "CANCEL")
        session.strategy._source_progress("123", evidence)
        session.assert_cancel_waiting_for_server()
        session.release_and_assert_ack()
        assert len(imports) == len(server.cancellations) == 1
        with engine.connect() as conn:
            assert conn.execute(text("SELECT STATUS FROM ENTREGAS")).all() == ([("S",)] if retain_delivery else [])
            assert not conn.execute(text("SELECT 1 FROM CAIXA")).all()
    finally:
        poller.stop()
        session.close()
