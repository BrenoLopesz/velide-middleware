"""Disposable Farmax, ownership and journal files. No external endpoint or ERP."""
import json
import sqlite3
from datetime import datetime
from itertools import product
from threading import Event

import httpx
import pytest
from sqlalchemy import text

from api.backend_ownership import BackendOwnership, ProfileOwnership
from api.farmax_dispatch import FarmaxDispatch
from api.sqlite_manager import SQLiteManager
from api.sync_journal import SyncJournal
from api.velide_gateway import VelideGateway
from config import ApiConfig, NativeApiConfig, TargetSystem
from connectors.farmax.cancellation import cancellation_progress
from connectors.farmax.errors import FarmaxEvidenceError, FarmaxReturnRecorded, FarmaxWaitingError
from connectors.farmax.farmax_mapper import FarmaxMapper
from connectors.farmax.farmax_repository import FarmaxRepository
from services.durable_delivery_dispatcher import DurableDeliveryDispatcher
from services.sync_journal_service import SyncJournalService


ZONE = "America/Sao_Paulo"
MERCHANT = "ff159cd7-4692-4327-be94-8c060ffa4baa"
CONNECTION = "7970ac66-1e58-43de-9a31-b7f0613d24a4"
CREATED = datetime.fromisoformat("2026-11-11T14:00:00+00:00").timestamp()
SCOPES = {"legacy": "https://legacy.invalid|Farmax",
          "native": f"https://native.invalid/graphql|Farmax|{MERCHANT}|{CONNECTION}"}


def sql(engine, *commands):
    with engine.begin() as conn:
        for command in commands:
            conn.execute(text(command))


@pytest.fixture
def erp(farmax_stack, monkeypatch):
    _, engine = farmax_stack
    clock = [CREATED + 10]
    monkeypatch.setattr("time.time", lambda: clock[0])
    sql(engine, "ALTER TABLE ENTREGAS ADD ENDERECO TEXT", "ALTER TABLE ENTREGAS ADD REFERENCIA TEXT",
        "ALTER TABLE VENDAS ADD TEMPBAIRRO TEXT", "UPDATE VENDAS SET TEMPBAIRRO='Centro'",
        "UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=NULL,HORA_SAIDA=NULL,ENDERECO='Rua A, 1',REFERENCIA='Near square'",
        "INSERT INTO DELIVERYLOG VALUES(1,123,'INSERT','2026-11-11 10:59:58')")
    return engine, clock


def bind(journal, engine):
    repo = FarmaxRepository(engine, journal)
    journal.farmax_dispatch = FarmaxDispatch(journal, repo)
    return journal


def opened(tmp_path, engine, name="legacy", registry=None):
    journal = SyncJournal(str(tmp_path / (name + ".db")), SCOPES[name], "physical", ZONE,
                          ProfileOwnership(registry, name) if registry else None)
    return bind(journal, engine)


def capture(journal):
    source, = journal.farmax_dispatch.repository.fetch_deliveries_by_id((123,))
    order = FarmaxMapper.to_order(source)
    payload = dict(order.model_dump(mode="json", by_alias=True), internal_id="123")
    assert "farmax_episode" not in payload
    return journal.accept("123", payload, episode=order.farmax_episode)


def reserve(journal):
    claim = journal.claim(len(journal.scope.split("|")) == 4)
    assert claim["operation"] == "ADD"
    return journal.freeze_request("123", {"idempotencyKey": "original"})


def registry_for(tmp_path, owner):
    ledger = BackendOwnership(tmp_path / "owners.db", "physical")
    for profile, scope in SCOPES.items():
        ledger.register(profile, scope)
    ledger.select(owner)
    return ledger


def recovered_state(journal, remote_state, **kwargs):
    payload = json.loads(journal.get_order("123")["payload"])
    return remote_state(
        source=dict(connectionId=CONNECTION, externalOrderId="123", customerName="Fixture",
                    sourceContext=payload["source_context"]),
        request=dict(createdAtIntent="2026-11-11T11:00:00-03:00", rawAddress=payload["address"]),
        **kwargs)


@pytest.mark.parametrize("owner,dual,first_pre,drain,frozen",
    list(product(SCOPES, (False, True), (False, True), (False, True), (False, True))))
def test_both_reader_orders_keep_one_immutable_receipt(tmp_path, erp, owner, dual, first_pre, drain, frozen):
    engine, _ = erp
    ledger = registry_for(tmp_path, owner)
    other = "native" if owner == "legacy" else "legacy"
    journal = opened(tmp_path, engine, owner, ledger)
    reader = opened(tmp_path, engine, other, ledger) if dual else journal
    pre = "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'"
    final = "UPDATE VENDAS SET STATUS='S',CONCLUIDO='S'"
    sql(engine, pre if first_pre else final)
    capture(reader)
    if drain:
        journal.restore()
    if frozen and (drain or not dual):
        journal.freeze_request("123", {"token": "fixed"})
    sql(engine, final if first_pre else pre)
    capture(journal)
    if frozen and dual and not drain:
        journal.freeze_request("123", {"token": "fixed"})
    # A third foreign observation of the old version must not change ownership.
    if dual:
        sql(engine, pre if first_pre else final)
        assert capture(reader)["skipped_backend"]
    ledger = BackendOwnership(ledger.path, "physical")
    reopened = opened(tmp_path, engine, owner, ledger)
    row, = reopened.restore()
    assert row["presale_observed"] and not row["source_review"]
    assert bool(json.loads(row["payload"])["source_context"].get("presale_observed")) == first_pre
    if not dual:
        assert row["source_receipt_raw"] == "2026-11-11T11:00:00"
    assert json.loads(row["request"] or "null") == ({"token": "fixed"} if frozen else None)
    assert ledger.can_execute(owner, "123") and not ledger.receipts(owner)
    assert not opened(tmp_path, engine, other, ledger).restore()


def test_foreign_conflict_drains_once_and_storage_failure_stops_claim(tmp_path, erp, monkeypatch):
    engine, _ = erp
    ledger = registry_for(tmp_path, "legacy")
    foreign = opened(tmp_path, engine, "native", ledger)
    owner = opened(tmp_path, engine, registry=ledger)
    capture(foreign)
    sql(engine, "UPDATE VENDAS SET ORDEM=4 WHERE ORDEM=1")
    capture(foreign)
    owner.accept("456", {"internal_id": "456", "address": "B"})
    with monkeypatch.context() as patch:
        def failed_ack(*args):
            raise sqlite3.OperationalError("disk full")
        patch.setattr(ledger, "recorded", failed_ack)
        with pytest.raises(sqlite3.OperationalError, match="disk full"):
            owner.claim()
    assert ledger.receipts("legacy")
    assert owner.get_order("456")["attempts"] == 0
    assert owner.claim()["internal_id"] == "456"
    row = owner.get_order("123")
    evidence = json.loads(row["source_review"])
    assert evidence["changes"] == ["source_context.item_keys"] and evidence["reader"] == "native"
    assert evidence["observed_at"] and evidence["observed_payload"] != json.loads(row["payload"])
    owner.source_review("123", {"message": "generic"})
    assert owner.get_order("123")["source_review"] == row["source_review"]
    assert not ledger.receipts("legacy")
    assert len(owner.restore()) == 2


@pytest.mark.parametrize("change", [
    "DELETE FROM ENTREGAS", "INSERT INTO ENTREGAS SELECT * FROM ENTREGAS",
    "UPDATE ENTREGAS SET HORA_SAIDA='11:30:00'", "UPDATE ENTREGAS SET HORA_CHEGADA='12:30:00'",
    "UPDATE ENTREGAS SET STATUS='X'", "UPDATE ENTREGAS SET CD_FILIAL=2",
    "UPDATE ENTREGAS SET CD_CLIENTE=9", "UPDATE ENTREGAS SET DATA='2026-11-12'",
    "UPDATE VENDAS SET DATA_CAIXA='2026-11-10'", "UPDATE VENDAS SET STATUS='C'",
    "UPDATE VENDAS SET ORDEM=-2 WHERE ORDEM=1", "DELETE FROM VENDAS WHERE ORDEM=2",
    "UPDATE ENTREGAS SET ENDERECO='Rua A, 2'",
    "INSERT INTO DELIVERYLOG VALUES(0,123,'DELETE','2026-11-11 11:00:00')",
    "INSERT INTO DELIVERYLOG VALUES(2,123,'INSERT','2026-11-11 11:00:00')",
])
def test_changed_snapshot_cannot_transmit_and_is_rechecked(tmp_path, erp, change):
    engine, _ = erp
    journal = opened(tmp_path, engine)
    original = capture(journal)
    row = reserve(journal)
    sql(engine, change)
    assert not journal.farmax_dispatch.preflight(row, lambda: True)
    held = journal.get_order("123")
    assert held["dispatch_state"] == "WAIT_READ" and held["dispatch_reason"]
    assert held["submission"] == "QUEUED" and not held["source_review"]
    assert held["payload"] == original["payload"] and held["request"] == row["request"]
    assert not held["dispatch_started_at"] and held["add_attempts"] == 0
    assert not opened(tmp_path, engine).claim()


@pytest.mark.parametrize("status", ["R", "V"])
@pytest.mark.parametrize("late", [False, True])
def test_closed_sales_require_a_new_pending_scan_and_full_preflight(tmp_path, erp, status, late):
    engine, _ = erp
    journal = opened(tmp_path, engine)
    journal.observe_source([("farmax:123", {"sale_id": "123"})], 1)
    if not late:
        capture(journal)
        row = reserve(journal)
    sql(engine, f"UPDATE ENTREGAS SET STATUS='{status}',HORA_SAIDA='11:20:00'")
    if late:
        assert journal.farmax_dispatch.repository.fetch_deliveries_by_id((123,)) == []
    else:
        assert not journal.farmax_dispatch.preflight(row, lambda: True)
        assert journal.get_order("123")["dispatch_state"] == "HISTORY"
    assert not journal.source_state()["pending"]
    assert not journal.claim()
    sql(engine, "UPDATE ENTREGAS SET STATUS='S',HORA_SAIDA=NULL")
    journal = opened(tmp_path, engine)
    observation = [("farmax:123", {"sale_id": "123"})]
    assert not journal.observe_source(observation, 1, True)
    assert not journal.claim()
    pending = journal.farmax_dispatch.repository.fetch_pending_ids()
    inserted = journal.observe_source(observation if late else [], None, True, pending)
    if late:
        assert inserted == observation
        capture(journal)
    assert journal.farmax_dispatch.preflight(reserve(journal), lambda: True)
    journal.imported("123", "remote")
    journal.observe_source([], None, True, pending)
    assert not journal.claim()


@pytest.mark.parametrize("name", SCOPES)
@pytest.mark.parametrize("status", ["P", "E", "S"])
def test_open_sales_and_original_timestamps_use_existing_intake_rules(tmp_path, erp, name, status):
    engine, clock = erp
    clock[0] = CREATED - 57
    journal = opened(tmp_path, engine, name)
    sql(engine, f"UPDATE VENDAS SET STATUS='{status}',CONCLUIDO='N'",
        "UPDATE ENTREGAS SET ENDERECO='Rua A, 10',BAIRRO='Outro',REFERENCIA='Nova'")
    original = capture(journal)
    assert json.loads(original["payload"])["address"] == "Rua A, 10"
    row = reserve(journal)
    sql(engine, "UPDATE VENDAS SET HORA='11:01:00'", "UPDATE ENTREGAS SET NOME='Updated'")
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    assert journal.get_order("123")["payload"] == original["payload"]


def test_transient_inconsistent_read_heals_without_support_or_a_new_request(tmp_path, erp):
    engine, clock = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    row = reserve(journal)
    sql(engine, "UPDATE VENDAS SET CD_CLIENTE=9 WHERE ORDEM=1")
    assert not journal.farmax_dispatch.preflight(row, lambda: True)
    assert not journal.claim()
    clock[0] += 31
    sql(engine, "UPDATE VENDAS SET CD_CLIENTE=10")
    journal = opened(tmp_path, engine)
    retry = journal.claim()
    assert retry["request"] == row["request"]
    assert journal.farmax_dispatch.preflight(retry, lambda: True)
    assert journal.get_order("123")["add_attempts"] == 1


@pytest.mark.parametrize("name", SCOPES)
@pytest.mark.parametrize("crash", ["reserved", "frozen", "sending", "timeout"])
def test_restart_distinguishes_reservation_and_transport(tmp_path, erp, remote_state, crash, name):
    engine, clock = erp
    journal = opened(tmp_path, engine, name)
    capture(journal)
    if crash == "reserved":
        journal.claim()
    else:
        row = reserve(journal)
        if crash != "frozen":
            assert journal.farmax_dispatch.preflight(row, lambda: True)
            assert not journal.farmax_dispatch.preflight(row, lambda: True)
            if crash == "timeout":
                journal.failed("123", "ADD", "timeout", row["attempts"], code="UNCERTAIN_RESPONSE")
    resumed = opened(tmp_path, engine, name)
    clock[0] += 60
    if crash in ("reserved", "frozen") or name == "native":
        retry = resumed.claim(name == "native")
        if crash == "reserved":
            retry = resumed.freeze_request("123", {"idempotencyKey": "original"})
        else:
            assert retry["request"] == row["request"]
        if crash in ("reserved", "frozen"):
            assert resumed.farmax_dispatch.preflight(retry, lambda: True)
            return
        # A native read overtaking the scheduled replay consumes the job.
        resumed.native_states([recovered_state(resumed, remote_state, status="PENDING", execution=None)])
        assert not resumed.farmax_dispatch.preflight(retry, lambda: True)
        current = resumed.get_order("123")
        assert current["job_id"] == "job" and current["external_id"] == "remote"
        assert current["dispatch_state"] == "CONFIRMED" and not resumed.claim(True)
        return
    assert not resumed.claim(name == "native")
    assert resumed.get_order("123")["dispatch_state"] == "RECONCILE"
    assert resumed.active_orders() == [{"internal_id": "123"}]
    with pytest.raises(ValueError):
        resumed.retry_work("123")


def test_native_cancel_after_lost_response_uses_original_request_id(tmp_path, erp):
    engine, _ = erp
    journal = opened(tmp_path, engine, "native")
    capture(journal)
    row = reserve(journal)
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    journal.failed("123", "ADD", "lost response", row["attempts"])
    intent = journal.cancel("123")
    deletion = journal.claim(True)
    assert deletion["operation"] == "DELETE" and deletion["external_id"] is None
    assert deletion["cancellation_request_id"] == intent["cancellation_request_id"]


@pytest.mark.parametrize("mismatch", ["items", "connection", "customer"])
def test_recovery_does_not_link_a_contradictory_identity(tmp_path, erp, remote_state, mismatch):
    engine, _ = erp
    journal = opened(tmp_path, engine, "native")
    capture(journal)
    row = reserve(journal)
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    journal.failed("123", "ADD", "lost response", row["attempts"])
    state = recovered_state(journal, remote_state)
    if mismatch == "items":
        state["source"]["sourceContext"]["item_keys"][0][1] = "-2"
    elif mismatch == "connection":
        state["source"]["connectionId"] = "other"
    else:
        state["source"]["sourceContext"]["customer_id"] = "other"
    journal.native_states([state])
    held = journal.get_order("123")
    assert json.loads(held["source_review"])["kind"] == "REMOTE_IDENTITY"
    assert not held["job_id"] and not held["external_id"] and not journal.next_effect()
    journal.cancel("123")
    assert not journal.claim(True)
    with SQLiteManager(journal.path) as db:
        assert not db.get_delivery_by_internal_id("123")


def test_native_recovery_accepts_old_optional_fields_and_normalized_keys(tmp_path, erp, remote_state):
    engine, _ = erp
    journal = opened(tmp_path, engine, "native")
    sql(engine, "DELETE FROM DELIVERYLOG")
    capture(journal)
    row = reserve(journal)
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    journal.failed("123", "ADD", "lost response", row["attempts"])
    state = recovered_state(journal, remote_state, status="PENDING", execution=None)
    context = state["source"]["sourceContext"]
    context.pop("sale_id")
    context["branch_id"] = 1.0
    context["item_keys"] = [[int(x), int(y)] for x, y in reversed(context["item_keys"])]
    state["request"]["rawAddress"] = "RUA A, 1"
    journal.native_states([state])
    recovered = journal.get_order("123")
    assert recovered["external_id"] == "remote" and not recovered["source_review"]
    assert not journal.claim(True)


@pytest.mark.parametrize("logs", ["unverified", "missing", "pruned"])
def test_current_sale_does_not_require_optional_insert_log(tmp_path, erp, logs):
    engine, _ = erp
    journal = opened(tmp_path, engine, registry=registry_for(tmp_path, "legacy"))
    repo = journal.farmax_dispatch.repository
    repo.capture_verified = logs != "unverified"
    repo.log_available = logs != "missing"
    sql(engine, "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'")
    capture(journal)
    sql(engine, "DELETE FROM DELIVERYLOG", "UPDATE VENDAS SET STATUS='S',CONCLUIDO='S'")
    assert capture(journal)["presale_observed"]
    assert journal.farmax_dispatch.preflight(reserve(journal), lambda: True)


def test_upgrade_preserves_ledger_hold_and_marker_without_inventing_episode(tmp_path):
    path = tmp_path / "owners.db"
    original = '{"source_context":{"presale_observed":true}}'
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE Installation(id INTEGER PRIMARY KEY,source TEXT,active TEXT,identity TEXT);
            INSERT INTO Installation VALUES(1,'physical','legacy','original');
            CREATE TABLE Profiles(name TEXT PRIMARY KEY,scope TEXT UNIQUE,principal TEXT,
                unverified_legacy INTEGER DEFAULT 0,adopted INTEGER DEFAULT 0,database_path TEXT);
            INSERT INTO Profiles(name,scope) VALUES('legacy','https://legacy.invalid|Farmax');
            CREATE TABLE Owners(internal_id TEXT PRIMARY KEY,profile TEXT,payload TEXT,source_file TEXT,
                recorded INTEGER DEFAULT 0,conflict TEXT);
            PRAGMA user_version=1;
        """)
        db.execute("INSERT INTO Owners VALUES('123','legacy',?,NULL,0,'original hold')", (original,))
    for _ in range(2):
        ledger = BackendOwnership(path, "physical")
        receipt, = ledger.receipts("legacy")
        assert receipt["payload"] == json.loads(original) and receipt["conflict"] == "original hold"
        assert receipt["presale_observed"] and not receipt["episode"] and not ledger.can_execute("legacy", "123")


def test_commit_failure_never_grants_transport_permission(tmp_path, erp, monkeypatch):
    engine, _ = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    row = reserve(journal)
    close = SQLiteManager.__exit__
    def fail_commit(db, kind, value, trace):
        if not kind and db._get_conn().execute(
                "SELECT 1 FROM SyncOrders WHERE dispatch_state='TRANSMITTING'").fetchone():
            failure = sqlite3.OperationalError("commit failed")
            close(db, type(failure), failure, None)
            raise failure
        return close(db, kind, value, trace)
    monkeypatch.setattr(SQLiteManager, "__exit__", fail_commit)
    with pytest.raises(sqlite3.OperationalError, match="commit failed"):
        journal.farmax_dispatch.preflight(row, lambda: True)
    restarted = opened(tmp_path, engine)
    assert restarted.claim()["request"] == row["request"]
    assert not restarted.get_order("123")["dispatch_started_at"]


def test_session_change_at_local_commit_can_resume_without_manual_review(tmp_path, erp, monkeypatch):
    engine, _ = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    row = reserve(journal)
    close = SQLiteManager.__exit__
    active = True

    def end_session(db, *args):
        nonlocal active
        sending = db._get_conn().execute("SELECT 1 FROM SyncOrders WHERE dispatch_state='TRANSMITTING'").fetchone()
        close(db, *args)
        if sending:
            active = False

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteManager, "__exit__", end_session)
        assert not journal.farmax_dispatch.preflight(row, lambda: active)
    retry = opened(tmp_path, engine).claim()
    assert retry["request"] == row["request"] and not retry["add_attempts"]
    assert not journal.farmax_dispatch.preflight(row, lambda: True)
    assert journal.farmax_dispatch.preflight(retry, lambda: True)


@pytest.mark.parametrize("name", SCOPES)
def test_retry_budget_applies_only_to_network_and_rechecks_return(tmp_path, erp, name):
    engine, clock = erp
    journal = opened(tmp_path, engine, name)
    capture(journal)
    row = reserve(journal)
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    assert journal.failed("123", "ADD", "temporarily unavailable", row["attempts"], 3, 4, 2, "HTTP_429")
    assert journal.get_order("123")["retry_at"] == clock[0] + 4
    assert not journal.claim()
    clock[0] += 5
    sql(engine, "UPDATE ENTREGAS SET STATUS='R'")
    retry = journal.claim()
    assert not journal.farmax_dispatch.preflight(retry, lambda: True)
    assert journal.get_order("123")["dispatch_state"] == "RECONCILE"
    assert journal.get_order("123")["add_attempts"] == 1


@pytest.mark.parametrize("change", ["none", "recreated", "return", "split"])
def test_guarded_address_correction_is_an_explicit_new_read(tmp_path, erp, change):
    engine, _ = erp
    journal = opened(tmp_path, engine)
    repo = journal.farmax_dispatch.repository
    capture(journal)
    claim = journal.claim()
    row = journal.freeze_request("123", dict(metadata=dict(integrationName="Farmax", customerName="Fixture"),
        address="Rua A, 1", timestamp=1794405600000, idempotencyKey="123"))
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    journal.needs_review("123", "ADD", "no match", claim["attempts"], "INVALID_ADDRESS")
    sql(engine, "UPDATE ENTREGAS SET ENDERECO='Rua B, 2'")
    preview = journal.reread_address("123", 1, repo)
    if change == "recreated":
        sql(engine, "INSERT INTO DELIVERYLOG VALUES(2,123,'DELETE','2026-11-11 11:20:00')")
        with pytest.raises(ValueError, match="histórico"):
            journal.reread_address("123", 1, repo, preview)
        assert not journal.claim()
    else:
        journal.reread_address("123", 1, repo, preview)
        corrected = journal.claim()
        assert json.loads(corrected["request"])["address"] == "Rua B, 2"
        if change == "return":
            sql(engine, "UPDATE ENTREGAS SET STATUS='V'")
        elif change == "split":
            sql(engine, "UPDATE VENDAS SET TEMPBAIRRO='Other'")
        assert journal.farmax_dispatch.preflight(corrected, lambda: True) == (change != "return")
    original = journal.get_order("123")
    assert (original["payload"], original["request"]) == (row["payload"], row["request"])


def test_cancellation_during_read_wins(tmp_path, erp, monkeypatch):
    engine, _ = erp
    ledger = registry_for(tmp_path, "legacy")
    journal = opened(tmp_path, engine, registry=ledger)
    capture(journal)
    row = reserve(journal)
    guard = journal.farmax_dispatch
    read = guard.repository.dispatch_snapshot
    def simultaneous(internal):
        result = read(internal)
        journal.cancel(internal)
        return result
    monkeypatch.setattr(guard.repository, "dispatch_snapshot", simultaneous)
    assert not guard.preflight(row, lambda: True)
    assert journal.get_order("123")["cancellation"] == "ACKNOWLEDGED"
    assert not journal.claim()


def test_foreign_scanner_cannot_permanently_ban_a_sale_number(tmp_path, erp):
    engine, _ = erp
    ledger = registry_for(tmp_path, "legacy")
    journal = opened(tmp_path, engine, registry=ledger)
    foreign = opened(tmp_path, engine, "native", ledger)
    capture(journal)
    row = reserve(journal)
    sql(engine, "UPDATE ENTREGAS SET STATUS='R'")
    assert not foreign.farmax_dispatch.repository.fetch_deliveries_by_id((123,))
    sql(engine, "UPDATE ENTREGAS SET STATUS='S'")
    assert journal.farmax_dispatch.preflight(row, lambda: True)
    assert ledger.owner("123") == "legacy"


def test_batch_keeps_each_transition_and_barrier_and_reports_bad_sale(tmp_path, erp, qtbot, caplog):
    import logging
    engine, _ = erp
    service = SyncJournalService(str(tmp_path / "batch.db"), SCOPES["legacy"], "physical", ZONE)
    journal = bind(service.journal, engine)
    journal.diagnostics = True
    repo = journal.farmax_dispatch.repository
    sql(engine, "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'")
    capture(journal)
    first = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    sql(engine, "UPDATE VENDAS SET STATUS='S',CONCLUIDO='S'")
    second = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    sql(engine, "UPDATE VENDAS SET STATUS='C'")
    cancelled = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    results, release = [], Event()
    caplog.set_level(logging.INFO, logger="utils.sync_timing")
    service.submit(lambda: release.wait(10))
    def committed(value):
        with sqlite3.connect(journal.path) as db:
            assert db.execute("SELECT COUNT(*) FROM SyncFarmaxEvents").fetchone()[0] >= 2
        results.append(value["decision"] if value["changed"] else "unchanged")
    for key, data in (("123", first), ("invalid", first), ("123", first), ("123", second)):
        service.submit("record_farmax_progress", key, data, success=committed,
                       failure=lambda _: results.append("invalid"))
    service.submit("get_order", "123", success=lambda row: results.append(row["cancellation"]))
    service.submit("record_farmax_progress", "123", cancelled, success=committed)
    release.set()
    qtbot.waitUntil(lambda: not service._callbacks)
    assert results == ["ACTIVE", "invalid", "unchanged", "ACTIVE", "NONE", "CANCEL"]
    assert journal.get_order("123")["cancellation"] == "ACKNOWLEDGED"
    assert "size=4" in caplog.text and "stage=callback.end" in caplog.text
    assert "Rua A" not in caplog.text


def test_scoped_handoff_retries_same_command_only_while_pending(tmp_path, erp):
    import asyncio
    from api.import_delivery import ImportDelivery
    from services.integration_recovery import RecoveryStore

    engine, _ = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    row = journal.claim()
    store = RecoveryStore(journal.path, "merchant", "Farmax", "1", ZONE)
    store.farmax_dispatch = journal.farmax_dispatch
    store.modern_import_intent("123", {"createdAtIntent": "2026-11-11T14:00:00Z"},
                               journal_claim=(journal.scope, row["attempts"]))
    api = ImportDelivery(None, store, lambda: True)
    requests = []
    async def lost(*args):
        requests.append(args)
        raise httpx.ReadTimeout("lost response")
    api.query = lost
    assert asyncio.run(api.resume_pending())[1]
    assert asyncio.run(api.resume_pending())[1]
    assert requests[0] == requests[1]
    sql(engine, "UPDATE ENTREGAS SET STATUS='V'")
    assert asyncio.run(api.resume_pending()) == ([], [])
    assert len(requests) == 2
    assert journal.get_order("123")["dispatch_state"] == "RECONCILE"


def test_untransmitted_scoped_job_reopens_via_original_handoff(tmp_path, erp):
    from services.integration_recovery import RecoveryStore

    engine, _ = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    claim = journal.claim()
    store = RecoveryStore(journal.path, "merchant", "Farmax", "1", ZONE)
    store.farmax_dispatch = journal.farmax_dispatch
    frozen, _ = store.modern_import_intent("123", {"createdAtIntent": "2026-11-11T14:00:00Z"},
                                          journal_claim=(journal.scope, claim["attempts"]))
    sql(engine, "UPDATE ENTREGAS SET STATUS='R'")
    assert not journal.farmax_dispatch.staged_preflight("123", frozen, lambda: True)
    assert journal.get_order("123")["dispatch_state"] == "HISTORY"
    sql(engine, "UPDATE ENTREGAS SET STATUS='S'")
    journal.observe_source([], None, True, [123])
    assert not journal.claim()
    assert journal.farmax_dispatch.staged_preflight("123", frozen, lambda: True)


def test_scoped_job_restarts_by_job_id_and_checks_preexisting_intent(tmp_path, erp):
    import asyncio
    from api.import_delivery import ImportDelivery
    from services.integration_recovery import RecoveryBlocked, RecoveryStore

    engine, _ = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    claim = journal.claim()
    store = RecoveryStore(journal.path, "merchant", "Farmax", "1", ZONE)
    store.farmax_dispatch = journal.farmax_dispatch
    request = {"createdAtIntent": "2026-11-11T14:00:00Z"}
    frozen, _ = store.modern_import_intent("123", request, journal_claim=(journal.scope, claim["attempts"]))
    api = ImportDelivery(None, store, lambda: True)
    calls = []
    async def reply(document, variables, field):
        calls.append(field)
        if field == "importDelivery":
            return {"jobId": "job", "idempotencyKey": frozen["input"]["idempotencyKey"]}
        assert variables == {"jobId": "job"}
        return {"job": dict(id="job", merchantId="merchant", status="PENDING", payload=frozen["input"])}
    api.query = reply
    assert asyncio.run(api.resume_pending()) == ([], [])
    store.farmax_dispatch = opened(tmp_path, engine).farmax_dispatch
    row = journal.get_order("123")
    assert row["job_id"] == "job" and row["dispatch_state"] == "CONFIRMED"
    assert asyncio.run(api.resume_pending()) == ([], [])
    assert calls == ["importDelivery", "getJobStatus", "getJobStatus"]

    # An intent without its matching atomic handoff predates the guard.
    old, _ = store.modern_import_intent("456", request)
    journal.accept("456", dict(json.loads(row["payload"]), internal_id="456"))
    claim = journal.claim()
    with pytest.raises(RecoveryBlocked, match="reconciliation"):
        store.modern_import_intent("456", dict(request, rawAddress="Other"),
                                   journal_claim=(journal.scope, claim["attempts"]))
    assert journal.get_order("456")["request"] is None
    resumed, _ = store.modern_import_intent("456", request, journal_claim=(journal.scope, claim["attempts"]))
    assert resumed == old and journal.get_order("456")["dispatch_state"] == "REPLAY"


def test_deleted_wrong_date_precedes_courier_link_and_survives_restart(tmp_path, erp, remote_state):
    engine, clock = erp
    journal = opened(tmp_path, engine, "native")
    capture(journal)
    journal.native_states([recovered_state(journal, remote_state)])
    effect = journal.next_effect()
    journal.effect_result(effect["sequence"], "missing", effect["generation"], error_kind="MAPPING_MISSING")
    clock[0] += 3600
    assert not journal.next_effect()
    sql(engine, "DELETE FROM ENTREGAS", "UPDATE VENDAS SET STATUS='C',DATA_CAIXA='2026-11-10'")
    result = journal.record_farmax_progress("123", cancellation_progress(
        journal.farmax_dispatch.repository.fetch_sales_statuses_by_id((123,))))
    assert not result["accepted"] and not result["request_cancel"]
    journal = opened(tmp_path, engine, "native")
    with SQLiteManager(journal.path) as db:
        db.add_mapping("courier", "5")
    journal.wake_mapped_effects()
    journal.native_states([remote_state(revision="2")])
    assert not journal.next_effect()
    assert json.loads(journal.get_order("123")["source_review"])["mismatch"] == "sale_date"


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("recreated", [False, True])
def test_linked_sale_rejects_recreated_episode_or_renumbered_exchange(
        tmp_path, erp, remote_state, native, recreated):
    engine, _ = erp
    journal = opened(tmp_path, engine, "native" if native else "legacy")
    sql(engine, "UPDATE VENDAS SET ORDEM=-2 WHERE ORDEM=1")
    first = capture(journal)
    repo = journal.farmax_dispatch.repository
    with SQLiteManager(journal.path) as db:
        db.add_mapping("courier", "5")
    if native:
        journal.native_states([recovered_state(journal, remote_state)])
    else:
        journal.imported("123", "remote")
        journal.enqueue_effect("123", "start", "IN_ROUTE", dict(
            execution_id="trip", occurred_at="2026-11-11T15:00:00Z", courier="courier"))
    effect = journal.next_effect()
    if recreated:
        sql(engine, "INSERT INTO DELIVERYLOG VALUES(2,123,'DELETE','2026-11-11 11:20:00')",
            "INSERT INTO DELIVERYLOG VALUES(3,123,'INSERT','2026-11-11 11:21:00')")
        with pytest.raises(FarmaxEvidenceError, match="histórico"):
            journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    else:
        sql(engine, "UPDATE VENDAS SET ORDEM=CASE WHEN ORDEM=-2 THEN 1 ELSE 4 END")
        progress = journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
        assert progress["decision"] == "UNRESOLVED" and progress["unknown_items"] == 2
        assert not journal.get_order("123")["source_review"]
        with pytest.raises(FarmaxWaitingError, match="itens"):
            journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    current = journal.get_order("123")
    assert current["payload"] == first["payload"] and current["external_id"] == "remote"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "S"


def test_unchanged_legacy_departure_sleeps_until_completion(tmp_path, erp):
    engine, _ = erp
    journal = opened(tmp_path, engine)
    capture(journal)
    journal.imported("123", "remote")
    with SQLiteManager(journal.path) as db:
        db.add_mapping("courier", "5")
    sql(engine, "UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='13:10:00',HORA_SAIDA='12:00:00'")
    data = dict(execution_id="trip", started_at="2026-11-11T15:00:00Z",
                occurred_at="2026-11-11T15:00:00Z", courier="courier")
    journal.enqueue_effect("123", "start", "IN_ROUTE", data)
    effect = journal.next_effect()
    with pytest.raises(FarmaxReturnRecorded) as error:
        journal.apply_effect(effect["sequence"], effect["generation"], journal.farmax_dispatch.repository, ZONE, lambda: True)
    journal.effect_result(effect["sequence"], str(error.value), effect["generation"], error_kind=error.value.kind)
    reopened = opened(tmp_path, engine)
    reopened.enqueue_effect("123", "start", "IN_ROUTE", data)
    assert not reopened.next_effect()
    reopened.retry_work("123")
    assert reopened.next_effect()["operation"] == "IN_ROUTE"
    reopened.enqueue_effect("123", "end", "DONE", dict(data, occurred_at="2026-11-11T16:10:00Z"))
    assert reopened.next_effect()["operation"] == "DONE"


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("outcome", ["connect", "timeout", "malformed", "returned"])
@pytest.mark.usefixtures("worker_policy")
def test_qt_worker_checks_after_freeze_before_http(tmp_path, erp, qtbot, monkeypatch, remote_state,
                                                  native, outcome):
    engine, _ = erp
    name = "native" if native else "legacy"
    service = SyncJournalService(str(tmp_path / "qt.db"), SCOPES[name], "physical", ZONE)
    journal = bind(service.journal, engine)
    capture(journal)
    gateway = VelideGateway(ApiConfig(
        velide_server=SCOPES[name].split("|")[0], velide_websockets_server=f"wss://{name}.invalid/graphql",
        source_timezone=ZONE, native=NativeApiConfig(merchant_id=MERCHANT, connection_id=CONNECTION,
                                                   timezone=ZONE) if native else None), TargetSystem.FARMAX)
    gateway.update_token("test")
    calls = []
    async def lost_response(client, url, **kwargs):
        calls.append(kwargs["json"])
        if outcome == "connect":
            raise httpx.ConnectError("not connected")
        if outcome == "malformed":
            return httpx.Response(200, json={"data": {}})
        raise httpx.ReadTimeout("response lost")
    monkeypatch.setattr(httpx.AsyncClient, "post", lost_response)
    dispatcher = DurableDeliveryDispatcher(gateway, service)
    dispatcher._running = dispatcher._authorized = True
    dispatcher._authorized_epoch = gateway.generation
    if outcome == "returned":
        sql(engine, "UPDATE ENTREGAS SET STATUS='V'")
    dispatcher._pump()
    qtbot.waitUntil(lambda: not dispatcher._busy and not service._callbacks, timeout=10000)
    dispatcher.stop()
    service.pool.waitForDone()
    row = journal.get_order("123")
    if outcome == "returned":
        assert row["dispatch_state"] == "HISTORY" and not calls
    elif not native and outcome in ("timeout", "malformed"):
        assert row["dispatch_state"] == "RECONCILE"
    else:
        assert row["submission"] == "RETRY"
    assert len(calls) == row["add_attempts"] == int(outcome != "returned")
    assert not journal.claim(native)
    if outcome == "connect":
        # A request frozen before the connection failed can still be withdrawn
        # locally. The cancellation must not create a delivery just to delete it.
        assert journal.cancel("123")["cancellation"] == "ACKNOWLEDGED"
        assert not journal.claim(native)
    if native and outcome == "timeout":
        from models.delivery_table_model import DeliveryRowStatus
        from services.native_reconciliation_service import NativeReconciliationService
        from test_native_change_feed import page

        reconciliation = NativeReconciliationService(gateway, service, TargetSystem.FARMAX)
        statuses, updates = [], []
        reconciliation.order_restored.connect(lambda order, _: statuses.append(order.ui_status_hint))
        reconciliation.order_state.connect(updates.append)
        absent = [{"externalOrderId": "123", "found": False}]
        reconciliation._publish(absent, journal.native_states(absent))
        assert statuses == [DeliveryRowStatus.RETRY] and not updates

        # Simulate the change feed after a lost response, using exactly the
        # nested metadata and original instant intercepted at the HTTP boundary.
        frozen = calls[0]["variables"]["input"]
        journal.accept_change_page(page())
        pending = remote_state(status="PENDING", execution=None, source=frozen["integration"],
                               request=frozen, revision="10")
        journal.native_states([pending], dirty_claim=journal.claim_dirty_orders())
        journal.native_states([pending])
        assert not journal.dirty_orders() and not journal.claim(True)
        assert journal.get_order("123")["external_id"] == "remote"
        with SQLiteManager(journal.path) as db:
            assert len(db.get_all_deliveries()) == len(calls) == 1
