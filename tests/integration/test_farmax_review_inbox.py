"""Isolated operational review, source proof and recovery. No live endpoints."""
import json
import sqlite3
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import text

from api.address_cases import COVERAGE, correction_link
from api.native_velide import NativeApiError
from api.sqlite_manager import SQLiteManager
from api.sync_journal import SyncJournal
from connectors.farmax.cancellation import cancellation_progress
from connectors.farmax.errors import FarmaxEvidenceError, FarmaxWaitingError
from models.delivery_table_model import DeliveryRowStatus, sync_row_status
from test_address_cases import NATIVE, SCOPE, link_inbox, payload, rejected  # noqa: F401
from test_farmax_batch_reads import seed_sales
from test_farmax_guarded_dispatch import capture, erp, opened, registry_for, reserve, sql  # noqa: F401
from test_farmax_undo_redo import ZONE, apply, delivery, set_pending
from test_native_sync import client
from test_firebird_dialect import benign_firebird, firebird  # noqa: F401
from test_restored_write_fences import seeded
from visual.components.address_cases import explanation


@pytest.mark.parametrize("preflight", [False, True])
@pytest.mark.parametrize("status", ["R", "V"])
def test_late_discovery_survives_restart_and_review_never_authorizes_dispatch(tmp_path, erp, preflight, status):
    engine, clock = erp
    journal = opened(tmp_path, engine)
    journal.scan_completed()
    clock[0] += 1800
    journal.observe_source([("farmax:123", {"sale_id": "123"})], 1)
    if preflight:
        capture(journal)
        row = reserve(journal)
    sql(engine, f"UPDATE ENTREGAS SET STATUS='{status}',HORA_SAIDA='11:22:00'")
    if preflight:
        assert not journal.farmax_dispatch.preflight(row, lambda: True)
    else:
        for _ in range(2):
            assert not journal.farmax_dispatch.repository.fetch_deliveries_by_id((123,))
    journal = opened(tmp_path, engine)
    case, = journal.review_inbox()
    assert case["reason"] == "HISTORY" and case["case_state"] == "PENDING"
    data = json.loads(case["evidence"])
    assert data["status"] == status and data["previous_scan"] == clock[0]-1800
    assert data["departure"] == "11:22:00"
    assert "Não reenvie" in explanation(case, False)
    journal.mark_review("123", "HISTORY", 1, True)
    assert opened(tmp_path, engine).review_inbox()[0]["case_state"] == "REVIEWED"
    with pytest.raises(ValueError):
        journal.mark_review("123", "HISTORY", 1, True)
    assert not journal.claim() and not journal.next_effect()
    assert delivery(engine)[0] == status


def test_unowned_history_is_shown_once_without_assigning_an_owner(tmp_path, erp):
    engine, _ = erp
    registry = registry_for(tmp_path, "legacy")
    journals = [opened(tmp_path, engine, name, registry) for name in ("legacy", "native")]
    for journal in journals:
        journal.remember_history("123", "V")
    row, = journals[0].review_inbox()
    assert row["owner"] == "unknown" and not journals[1].review_inbox()
    assert registry.owner("123") is None
    registry.seed("native", ["123"])
    assert not journals[0].review_inbox()
    assert journals[1].review_inbox()[0]["owner"] == "native"
    with pytest.raises(ValueError):
        journals[0].mark_review("123", "HISTORY", 1, True)


def test_later_return_keeps_original_discovery_and_review(tmp_path, erp):
    engine, _ = erp
    j = opened(tmp_path, engine)
    j.remember_history("123", "R", episode="original", departure="11:22:00")
    j.mark_review("123", "HISTORY", 1, True)
    j.remember_history("123", "V", episode="original", arrival="12:00:00")
    case, = j.review_inbox()
    assert case["case_state"] == "REVIEWED" and not j.claim()
    detail = explanation(case, False)
    assert "em rota" in detail and "11:22:00" in detail and "12:00:00" in detail


def test_v12_history_backfill_coalesces_repeated_decisions_without_creating_orders(tmp_path, erp):
    engine, _ = erp
    j = opened(tmp_path, engine)
    j.remember_history("123", "R")
    with sqlite3.connect(j.path) as db:
        db.executescript("""DROP TABLE SyncFarmaxReviews;
            DROP TABLE SyncFarmaxScans;
            INSERT INTO SyncFarmaxDecisions(scope,internal_id,decision,evidence)
                SELECT scope,internal_id,decision,evidence FROM SyncFarmaxDecisions WHERE decision='HISTORY';
            PRAGMA user_version=12;""")
    row, = opened(tmp_path, engine).review_inbox()
    assert json.loads(row["evidence"])["status"] == "R"
    assert not j.get_order("123") and not j.claim() and not j.source_state()["pending"]


def test_mixed_downtime_only_real_pending_scan_can_revive_a_never_sent_sale(tmp_path, farmax_stack):
    from test_farmax_guarded_dispatch import bind
    from connectors.farmax.farmax_mapper import FarmaxMapper
    _, engine = farmax_stack
    ids = seed_sales(engine, 3)
    sql(engine, "UPDATE ENTREGAS SET STATUS='R' WHERE CD_VENDA=124",
        "UPDATE ENTREGAS SET STATUS='V' WHERE CD_VENDA=125")
    j = bind(SyncJournal(str(tmp_path/"mixed.db"), SCOPE, source_timezone=ZONE), engine)
    source = [("farmax:"+str(i), {"sale_id": str(i)}) for i in ids]
    j.observe_source(source, 3, True)
    repo = j.farmax_dispatch.repository
    sale, = repo.fetch_deliveries_by_id(ids)
    assert sale.sale_id == 123
    capture(j)
    assert j.farmax_dispatch.preflight(reserve(j), lambda: True)
    assert j.imported("123", "d1")
    assert not j.observe_source(source, 3, True) and not j.claim(True)
    assert {r["internal_id"] for r in j.review_inbox()} == {"124", "125"}
    sql(engine, "UPDATE ENTREGAS SET STATUS='S' WHERE CD_VENDA=124")
    assert not j.observe_source(source, 3, True)
    assert j.observe_source(source, 3, True, repo.fetch_pending_ids()) == [source[1]]
    order = FarmaxMapper.to_order(repo.fetch_deliveries_by_id((124,))[0])
    j.accept("124", dict(order.model_dump(mode="json", by_alias=True), internal_id="124"))
    assert j.claim(True)["internal_id"] == "124"
    assert j.farmax_dispatch.preflight(j.freeze_request("124", {"original": True}), lambda: True)
    assert not j.get_order("125")


def test_coverage_backfill_and_later_remote_link(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    set_pending(engine)
    j = SyncJournal(str(tmp_path/"area.db"), SCOPE, source_timezone=ZONE)
    j.accept("123", payload(repo))
    failed = remote_state(None, execution=None, deliveryId=None, importStatus="FAILED", code=COVERAGE, retryable=False)
    j.native_states([failed])
    with sqlite3.connect(j.path) as db:
        db.executescript("DELETE FROM SyncAddressCases; DELETE FROM SyncAddressEvents; PRAGMA user_version=12;")
    j = SyncJournal(j.path, SCOPE, source_timezone=ZONE)
    row, = j.review_inbox()
    assert sync_row_status(row) == DeliveryRowStatus.COVERAGE
    assert "ponto no mapa" in explanation(row, True) and not correction_link(NATIVE, row)
    assert not j.check_delivery_link(row, repo)
    with pytest.raises(ValueError):
        j.retry_work("123")
    j.review_address("123", row["version"], True)
    j.native_states([failed])
    assert j.review_inbox()[0]["case_state"] == "REVIEWED"
    j.native_states([remote_state("PENDING", execution=None, revision="2")])
    assert j.review_inbox()[0]["case_state"] == "LINKED"
    assert not j.claim(native=True)


def test_uncertain_response_is_not_a_coverage_refusal_and_cancel_never_retries_add(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    set_pending(engine)
    j = SyncJournal(str(tmp_path/"uncertain.db"), SCOPE, source_timezone=ZONE)
    j.accept("123", payload(repo))
    j.claim(True)
    j.needs_review("123", "ADD", "timeout", code=COVERAGE)
    assert not j.review_inbox()
    state = remote_state(None, execution=None, deliveryId=None, code=COVERAGE, importStatus="FAILED")
    j.native_states([state])
    case, = j.review_inbox()
    assert not j.retry_is_current("123", "job", case["effect_generation"])
    sql(engine, "UPDATE ENTREGAS SET STATUS='R'")
    with pytest.raises(ValueError):
        j.reread_address("123", case["version"], repo)
    assert not j.check_delivery_link(case, repo, "unrelated")
    j.cancel("123")
    assert j.review_inbox()[0]["case_state"] == "CONFLICT"
    assert j.claim(native=True)["operation"] == "DELETE"
    assert not j.next_effect()


def test_tray_groups_new_cases_and_coverage_cannot_open_link_picker(link_inbox, qtbot):
    f = link_inbox
    tray = f.inbox.parent().window().tray_icon = Mock()
    f.store.journal.native_states([dict(f.refusal, revision="2", code=COVERAGE)])
    f.store.journal.remember_history("456", "V")
    f.inbox.refresh()
    qtbot.waitUntil(lambda: not f.inbox.busy and f.inbox.list.count() == 2)
    assert not f.inbox.link.isVisible() and not f.inbox.correct.isVisible()
    assert "Fora da área de entrega" in f.inbox.details.toPlainText()
    f.inbox.notify()
    f.inbox.loaded(f.store.journal.review_inbox())
    f.inbox.notify()
    tray.showMessage.assert_called_once()
    assert "2 pedidos" in tray.showMessage.call_args.args[1] and not f.requests
    qtbot.waitUntil(lambda: not f.store._callbacks)
    f.inbox._notified = None
    f.inbox._known.clear()
    f.inbox.loaded(*SyncJournal(f.store.journal.path, f.store.journal.scope).review_snapshot())
    f.inbox.notify()
    tray.showMessage.assert_called_once()


def test_hidden_session_reports_late_scan_once_then_shows_gap(link_inbox, qtbot, monkeypatch):
    f = link_inbox
    tray = f.inbox.parent().window().tray_icon = Mock()
    j = f.store.journal
    clock = [f.inbox._started + 1]
    monkeypatch.setattr("time.time", lambda: clock[0])
    j.scan_completed()
    clock[0] += 180
    f.inbox.loaded(*j.review_snapshot())
    assert "Consulta atrasada" in f.inbox.scan.text()
    f.inbox.notify()
    f.inbox.loaded(*j.review_snapshot())
    f.inbox.notify()
    tray.showMessage.assert_called_once()
    j.scan_completed()
    f.inbox.loaded(*j.review_snapshot())
    assert "Intervalo sem consulta" in f.inbox.scan.text() and "atrasada" not in f.inbox.pending.text()


@pytest.mark.parametrize("backend", ["farmax_stack", "benign_firebird"])
@pytest.mark.parametrize("change,warning", [
    ("UPDATE VENDAS SET HORA='11:00:25' WHERE ORDEM=2", False),
    ("UPDATE VENDAS SET HORA='11:00:25'", False),
    ("UPDATE VENDAS SET TEMPENDERECO='Rua B, 1'", True),
    ("UPDATE VENDAS SET TEMPENDERECO='  RUA A   1 '", False),
])
def test_link_only_relaxes_logistics_not_cancellation(tmp_path, request, remote_state, backend, change, warning):
    repo, engine = request.getfixturevalue(backend)
    set_pending(engine)
    j = seeded(tmp_path, repo, SCOPE)
    original = j.get_order("123")["payload"]
    j.native_states([remote_state("PENDING", execution=None)])
    apply(j, repo)
    sql(engine, change)
    progress = j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    assert not progress["accepted"] and not progress["request_cancel"]
    j.native_states([remote_state("IN_TRANSIT", revision="2")])
    assert apply(j, repo)["outcome"] == "MATCHED"
    assert delivery(engine)[0] == "R" and j.get_order("123")["payload"] == original
    j = SyncJournal(j.path, SCOPE, source_timezone=ZONE)
    assert [r["reason"] for r in j.review_inbox()] == (["DESTINATION"] if warning else [])
    if warning:
        j.mark_review("123", "DESTINATION", 1, True)
    j.native_states([remote_state(revision="3")])
    assert apply(j, repo)["outcome"] == "MATCHED"
    if warning:
        assert j.review_inbox()[0]["case_state"] == "REVIEWED"
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM VENDAS WHERE STATUS='V' AND CHEQUE='retained'")).scalar() == 2


@pytest.mark.parametrize("change,reason", [
    ("DELETE FROM ENTREGAS", "HEADER"),
    ("UPDATE VENDAS SET TEMPENDERECO='Rua B' WHERE ORDEM=1", "DETAILS"),
    ("UPDATE VENDAS SET HORA='12:00:30',ORDEM=7 WHERE ORDEM=2", "ITEMS"),
])
def test_unverified_sale_waits_then_recovers_current_action(tmp_path, farmax_stack, remote_state, change, reason):
    repo, engine = farmax_stack
    set_pending(engine)
    j = seeded(tmp_path, repo, SCOPE)
    j.native_states([remote_state("IN_TRANSIT")])
    sql(engine, "CREATE TABLE backup AS SELECT * FROM ENTREGAS", change)
    effect = j.next_effect()
    with pytest.raises(FarmaxWaitingError) as error:
        j.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert error.value.kind == reason
    j.effect_result(effect["sequence"], str(error.value), effect["generation"], error_kind=reason)
    assert not j.next_effect() and j.review_inbox()[0]["reason"] == reason
    assert not j.claim(native=True)
    sql(engine, "INSERT INTO ENTREGAS SELECT * FROM backup WHERE NOT EXISTS(SELECT 1 FROM ENTREGAS)",
        "UPDATE VENDAS SET TEMPENDERECO='Rua A, 1',HORA='11:00:00', ORDEM=ID_PRODUTO-100")
    j = SyncJournal(j.path, SCOPE, source_timezone=ZONE)
    j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    assert apply(j, repo)["outcome"] == "MATCHED" and not j.review_inbox()


@pytest.mark.parametrize("recreated", [False, True])
def test_old_clock_hold_requires_same_episode_and_fresh_remote_state(tmp_path, erp, remote_state, recreated):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    with SQLiteManager(j.path) as db:
        db.add_mapping("courier", "5")
    state = remote_state("IN_TRANSIT")
    j.native_states([state])
    effect = j.next_effect()
    j.effect_result(effect["sequence"], "Conflicting item address/reference/time values",
                    effect["generation"], error_kind="SOURCE_CONFLICT")
    sql(engine, "UPDATE VENDAS SET HORA='11:00:25' WHERE ORDEM=2")
    if recreated:
        sql(engine, "INSERT INTO DELIVERYLOG VALUES(2,123,'DELETE','2026-11-11 11:10:00')")
    j = opened(tmp_path, engine, "native")
    j.scan_completed()
    assert not j.next_effect()
    j.native_states([state])
    if recreated:
        assert not j.next_effect() and j.get_order("123")["source_review"]
        assert delivery(engine)[0] == "S"
    else:
        # A response from a pass started before the fresh verification cannot
        # authorize a write, even if its revision matches the last receipt.
        assert not j.next_effect()
        j = opened(tmp_path, engine, "native")
        claim, = j.claim_dirty_orders()
        assert claim["invalidation"].startswith("recheck:")
        j.native_states([state], dirty_claim=[claim])
        assert apply(j, j.farmax_dispatch.repository)["outcome"] == "MATCHED"
        assert delivery(engine)[0] == "R"


@pytest.mark.parametrize("found,delivery_id", [(False, None), (True, "other")])
def test_unconfirmed_remote_after_recheck_holds_only_the_affected_sale(tmp_path, erp, remote_state, found, delivery_id):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    j.native_states([remote_state("PENDING", execution=None)])
    effect = j.next_effect()
    j.effect_result(effect["sequence"], "Nenhuma entrega encontrada para esta venda no Farmax.",
                    effect["generation"], error_kind="SOURCE_CONFLICT")
    j.scan_completed()
    dirty = j.claim_dirty_orders()
    assert len(dirty) == 1
    j.native_states([remote_state("PENDING", revision="2", execution=None, found=found, deliveryId=delivery_id),
                     remote_state("PENDING", externalOrderId="124", execution=None, jobId="j2", deliveryId="d2")],
                    dirty_claim=dirty)
    assert not j.dirty_orders() and j.next_effect()["internal_id"] == "124"
    assert json.loads(j.get_order("123")["source_review"])["kind"] == "REMOTE_IDENTITY"
    j.native_states([remote_state("PENDING", revision="3", execution=None, found=found, deliveryId=delivery_id),
                     remote_state("PENDING", revision="3", externalOrderId="124", execution=None, jobId="j2", deliveryId="d2")])
    assert j.get_order("124")["remote_revision"] == "3"
    assert j.get_order("123")["external_id"] == "remote" and delivery(engine)[0] == "S"


def test_missing_header_does_not_replace_original_date_or_block_another_stop(tmp_path, farmax_stack, remote_state):
    from connectors.farmax.farmax_mapper import FarmaxMapper
    repo, engine = farmax_stack
    seed_sales(engine, 2)
    j = seeded(tmp_path, repo, SCOPE)
    other = FarmaxMapper.to_order(repo.fetch_deliveries_by_id((124,))[0])
    j.accept("124", dict(other.model_dump(mode="json", by_alias=True), internal_id="124"))
    j.native_states([remote_state("IN_TRANSIT"), remote_state("IN_TRANSIT", externalOrderId="124", deliveryId="d2", jobId="j2")])
    sql(engine, "CREATE TABLE backup AS SELECT * FROM ENTREGAS WHERE CD_VENDA=123",
        "DELETE FROM ENTREGAS WHERE CD_VENDA=123")
    effect = j.next_effect()
    assert effect["internal_id"] == "123"
    with pytest.raises(FarmaxWaitingError) as exc:
        j.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    j.effect_result(effect["sequence"], str(exc.value), effect["generation"], error_kind=exc.value.kind)
    assert j.next_effect()["internal_id"] == "124" and apply(j, repo)["outcome"] == "MATCHED"
    sql(engine, "UPDATE backup SET DATA='2026-11-12'", "INSERT INTO ENTREGAS SELECT * FROM backup")
    proof = j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    assert proof["mismatch"] == "delivery_date" and not proof["request_cancel"]
    j.retry_work("123")
    with pytest.raises(FarmaxEvidenceError, match="delivery_date"):
        apply(j, repo)
    with engine.connect() as db:
        assert db.execute(text("SELECT STATUS FROM ENTREGAS ORDER BY CD_VENDA")).fetchall() == [("S",), ("R",)]


@pytest.mark.parametrize("field,reason", [("DATA_CAIXA='2026-11-12'", "DATE"), ("CD_CLIENTE=20", "CUSTOMER"),
                                          ("CD_FILIAL=2", "BRANCH")])
def test_split_clocks_cannot_override_a_contradictory_identity(tmp_path, erp, remote_state, field, reason):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    with SQLiteManager(j.path) as db:
        db.add_mapping("courier", "5")
    j.native_states([remote_state("IN_TRANSIT")])
    sql(engine, f"UPDATE VENDAS SET {field}", "UPDATE VENDAS SET HORA='11:00:25' WHERE ORDEM=2")
    effect = j.next_effect()
    with pytest.raises(FarmaxEvidenceError) as exc:
        apply(j, j.farmax_dispatch.repository)
    assert exc.value.kind == "SOURCE_CONFLICT"
    j.effect_result(effect["sequence"], str(exc.value), effect["generation"], error_kind=exc.value.kind)
    j.scan_completed()
    assert [r["reason"] for r in j.review_inbox()] == [reason]
    assert not j.next_effect() and delivery(engine)[0] == "S"


def test_unanchored_clock_split_needs_original_clock_and_exact_receipt(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    set_pending(engine)
    j = seeded(tmp_path, repo, SCOPE)
    j.native_states([remote_state("IN_TRANSIT")])
    sql(engine, "UPDATE VENDAS SET HORA=CASE WHEN ORDEM=1 THEN '11:00:20' ELSE '11:00:25' END")
    with pytest.raises(FarmaxWaitingError) as exc:
        apply(j, repo)
    assert exc.value.kind == "CLOCKS"
    sql(engine, "UPDATE VENDAS SET HORA='11:00:00' WHERE ORDEM=1")
    with sqlite3.connect(j.path) as db:
        db.execute("DELETE FROM DeliveryMapping")
    with pytest.raises(FarmaxWaitingError) as exc:
        apply(j, repo)
    assert exc.value.kind == "CLOCKS" and delivery(engine)[0] == "S"


def test_meaningful_header_edits_reopen_review_without_changing_either_destination(tmp_path, erp, remote_state):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    original = capture(j)["payload"]
    with SQLiteManager(j.path) as db:
        db.add_mapping("courier", "5")
    repo = j.farmax_dispatch.repository
    sql(engine, "UPDATE ENTREGAS SET ENDERECO='Rua A, 10'")
    j.native_states([remote_state("IN_TRANSIT")])
    assert apply(j, repo)["outcome"] == "MATCHED"
    j.mark_review("123", "DESTINATION", 1, True)
    sql(engine, "UPDATE ENTREGAS SET ENDERECO='Rua A, 100'")
    j.native_states([remote_state(revision="2")])
    assert apply(j, repo)["outcome"] == "MATCHED"
    case, = j.review_inbox()
    assert case["case_state"] == "PENDING" and case["version"] == 3
    assert "Rua" not in case["evidence"] and j.get_order("123")["payload"] == original
    with engine.connect() as db:
        assert db.execute(text("SELECT ENDERECO FROM ENTREGAS")).scalar() == "Rua A, 100"


def test_split_clocks_do_not_bypass_checkout_after_an_open_presale(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    set_pending(engine)
    j = seeded(tmp_path, repo, SCOPE)
    sql(engine, "UPDATE VENDAS SET HORA='11:00:25' WHERE ORDEM=2", "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'")
    j.native_states([remote_state("IN_TRANSIT")])
    assert apply(j, repo)["outcome"] == "MATCHED" and j.get_order("123")["presale_observed"]
    sql(engine, "UPDATE VENDAS SET STATUS='S'")
    j.native_states([remote_state(revision="2")])
    with pytest.raises(FarmaxWaitingError) as exc:
        apply(j, repo)
    assert exc.value.kind == "CHECKOUT_PENDING" and delivery(engine)[0] == "R"


@pytest.mark.asyncio
async def test_current_destination_is_optional_and_only_street_and_number_are_retained():
    api = client()
    current = {"street": "Rua A", "houseNumber": "25"}
    queries = []
    unsupported = 'Cannot query field "currentAddress" on type "IntegrationOrderState".'
    older = 'Cannot query field "logisticsRevision" on type "IntegrationOrderState".'
    responses = iter([
        (200, {"errors": [{"message": unsupported}]}),
        (400, {"errors": [{"message": older, "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}),
        (200, {"data": {"integrationOrderStates": [{"externalOrderId": "123"}]}}),
        (200, {"data": {"integrationOrderStates": [{"externalOrderId": "123",
                                                    "currentAddress": dict(current, geometry="private")}]}}),
        (200, {"errors": [{"message": unsupported, "extensions": {"code": "UNAUTHENTICATED"}}]}),
    ])

    def handle(request):
        queries.append(json.loads(request.content)["query"])
        status, body = next(responses)
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as api._client:
        assert await api.order_states(["123"]) == [{"externalOrderId": "123"}]
        first, second, third = queries
        assert "currentAddress" in first and "currentAddress" not in second and "logisticsRevision" not in third
        assert (await api.order_states(["123"]))[0]["currentAddress"] == current
        with pytest.raises(NativeApiError) as error:
            await api.order_states(["123"])
        assert error.value.code == "UNAUTHENTICATED" and len(queries) == 5


@pytest.mark.parametrize("street,number,warning", [("R. Á", "1", False), ("Rua A", "10", True), ("Rua B", "1", True)])
def test_structured_destination_is_advisory_and_never_a_route_action(tmp_path, erp, remote_state, street, number, warning):
    engine, clock = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    repo = j.farmax_dispatch.repository
    j.native_states([remote_state("PENDING", execution=None)])
    apply(j, repo)
    clock[0] += 61
    j.native_states([remote_state("PENDING", execution=None, revision="2",
                                  currentAddress={"street": street, "houseNumber": number})])
    assert j.next_effect()["audit"] and not json.loads(j.next_effect()["payload"]).get("route_action")
    apply(j, repo)
    assert [r["reason"] for r in j.review_inbox()] == (["DESTINATION"] if warning else [])
    assert delivery(engine)[0] == "S" and not j.claim(native=True)


def test_restore_missing_header_is_deduplicated_before_any_projection(tmp_path, erp, remote_state):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    j.native_states([remote_state("PENDING", execution=None)])
    repo = j.farmax_dispatch.repository
    j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    sql(engine, "CREATE TABLE backup AS SELECT * FROM ENTREGAS", "DELETE FROM ENTREGAS")
    for _ in range(2):
        j = opened(tmp_path, engine, "native")
        repo = j.farmax_dispatch.repository
        assert not repo.fetch_deliveries_by_id((123,), pending_only=False)
    row, = j.review_inbox()
    assert row["reason"] == "HEADER" and row["observations"] == 2 and row["case_state"] == "BLOCKED"
    sql(engine, "INSERT INTO ENTREGAS SELECT * FROM backup")
    j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    assert not j.review_inbox()


def test_a_missing_header_does_not_hide_removal_evidence_or_cancel_an_open_sale(tmp_path, erp, remote_state):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    j.native_states([remote_state("PENDING", execution=None)])
    sql(engine, "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'", "DELETE FROM ENTREGAS",
        "INSERT INTO DELIVERYLOG VALUES(2,123,'DELETE','2026-11-11 11:02:00')")
    effect = j.next_effect()
    with pytest.raises(FarmaxWaitingError) as error:
        apply(j, j.farmax_dispatch.repository)
    assert error.value.kind == "HEADER"
    j.effect_result(effect["sequence"], str(error.value), effect["generation"], error_kind=error.value.kind)
    j = opened(tmp_path, engine, "native")
    assert not j.farmax_dispatch.repository.fetch_deliveries_by_id((123,), pending_only=False)
    row, = j.review_inbox()
    assert row["reason"] == "REMOVED" and "Exclusão registrada" in explanation(row, True)
    assert j.get_order("123")["cancellation"] == "NONE" and not j.claim(True)


@pytest.mark.parametrize("kind,flag", [("HEADER", "farmax_reverify"), ("CHECKOUT_PENDING", "presale_observed")])
def test_locked_read_protects_next_route_even_when_callback_is_obsolete(tmp_path, erp, remote_state, kind, flag):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    with SQLiteManager(j.path) as db:
        db.add_mapping("courier", "5")
    j.native_states([remote_state("COMPLETED")])
    effect = j.next_effect()
    repo = j.farmax_dispatch.repository
    original = repo.apply_delivery_effect

    def after_poll(*args, **kwargs):
        assert not j.get_order("123")[flag]
        sql(engine, "DELETE FROM ENTREGAS" if kind == "HEADER" else "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'")
        return original(*args, **kwargs)

    repo.apply_delivery_effect = after_poll
    with pytest.raises(FarmaxWaitingError) as error:
        apply(j, repo)
    assert error.value.kind == kind
    j.native_states([remote_state("IN_TRANSIT", revision="2")])
    assert not j.effect_result(effect["sequence"], str(error.value), effect["generation"], error_kind=kind)
    assert opened(tmp_path, engine, "native").get_order("123")[flag]


def test_replaced_action_still_needs_original_episode_after_header_disappearance(tmp_path, erp, remote_state):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    with SQLiteManager(j.path) as db:
        db.add_mapping("courier", "5")
    j.native_states([remote_state("PENDING", execution=None)])
    sql(engine, "CREATE TABLE backup AS SELECT * FROM ENTREGAS", "DELETE FROM ENTREGAS")
    repo = j.farmax_dispatch.repository
    j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    sql(engine, "INSERT INTO ENTREGAS SELECT * FROM backup", "DELETE FROM DELIVERYLOG")
    j = opened(tmp_path, engine, "native")
    j.native_states([remote_state("IN_TRANSIT", revision="2")])
    with pytest.raises(FarmaxWaitingError, match="origem"):
        apply(j, repo)
    assert delivery(engine)[0] == "S" and j.get_order("123")["farmax_reverify"]
    sql(engine, "INSERT INTO DELIVERYLOG VALUES(1,123,'INSERT','2026-11-11 10:59:58')")
    assert apply(j, repo)["outcome"] == "MATCHED" and not j.get_order("123")["farmax_reverify"]


def test_clock_exception_never_relies_on_a_contradictory_remote_source(tmp_path, erp, remote_state):
    from test_farmax_guarded_dispatch import recovered_state
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    state = recovered_state(j, remote_state, deliveryStatus="PENDING", execution=None)
    j.native_states([state])
    repo = j.farmax_dispatch.repository
    apply(j, repo)
    with SQLiteManager(j.path) as db:
        db.add_mapping("courier", "5")
    sql(engine, "UPDATE VENDAS SET HORA='11:00:25' WHERE ORDEM=2")
    state["source"]["sourceContext"]["customer_id"] = "99"
    j.native_states([remote_state("IN_TRANSIT", revision="2", source=state["source"])])
    assert not j.next_effect() and delivery(engine)[0] == "S"
    assert json.loads(j.get_order("123")["source_review"])["kind"] == "REMOTE_IDENTITY"
    assert j.review_inbox()[0]["reason"] == "IDENTITY"


def test_clock_split_during_poll_cannot_lose_open_checkout_on_restart(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    set_pending(engine)
    j = seeded(tmp_path, repo, SCOPE)
    j.native_states([remote_state("PENDING", execution=None)])
    sql(engine, "UPDATE VENDAS SET HORA='11:00:25' WHERE ORDEM=2", "UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'")
    evidence = j.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    assert not evidence["accepted"] and not evidence["request_cancel"]
    sql(engine, "UPDATE VENDAS SET STATUS='S'")
    j = SyncJournal(j.path, SCOPE, source_timezone=ZONE)
    j.native_states([remote_state(revision="2")])
    with pytest.raises(FarmaxWaitingError) as exc:
        apply(j, repo)
    assert exc.value.kind == "CHECKOUT_PENDING" and delivery(engine)[0] == "S"


def test_destination_convergence_requires_comparable_data_then_archives_and_can_recur(tmp_path, erp, remote_state):
    engine, clock = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    repo = j.farmax_dispatch.repository
    for revision, number, status in [(1, "25", "PENDING"), (2, None, "PENDING"),
                                     (3, "1", "MATCHED"), (4, "25", "PENDING")]:
        clock[0] += 61
        address = {"street": "Rua A", "houseNumber": number} if number else None
        j.native_states([remote_state("PENDING", execution=None, revision=str(revision), currentAddress=address)])
        apply(j, repo)
        case, = j.review_inbox()
        assert case["case_state"] == status
        if status == "MATCHED":
            assert not j.review_snapshot(False)[0] and "resolvida" in explanation(case, True)
            with pytest.raises(ValueError):
                j.mark_review("123", "DESTINATION", case["version"], False)
    assert case["version"] == 3 and not j.claim(True)


def test_old_hold_reread_yields_to_live_work_and_limits_repeated_erp_reads(tmp_path, erp, remote_state):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    j.native_states([remote_state("PENDING", execution=None)])
    effect = j.next_effect()
    j.effect_result(effect["sequence"], "Conflicting item address/reference/time values",
                    effect["generation"], error_kind="SOURCE_CONFLICT")
    verify = j.farmax_dispatch.repository.verify_linked_sale = Mock(return_value=False)
    j.native_states([remote_state("PENDING", externalOrderId="124", deliveryId="d2", jobId="j2", execution=None)])
    j.scan_completed()
    verify.assert_not_called()
    live = j.next_effect()
    assert live["internal_id"] == "124"
    j.effect_result(live["sequence"], generation=live["generation"], observation="WAITING_FIELDS_MATCH")
    for _ in range(8):
        j.scan_completed()
    verify.assert_called_once()
    assert j.get_order("123")["source_review"] and not j.next_effect()


@pytest.mark.parametrize("interruption", ["cancel", "conflict", "superseded"])
def test_concurrent_change_during_old_hold_recheck_never_releases_a_stale_action(tmp_path, erp, remote_state, interruption):
    engine, _ = erp
    j = opened(tmp_path, engine, "native")
    capture(j)
    j.native_states([remote_state("PENDING", execution=None)])
    effect = j.next_effect()
    j.effect_result(effect["sequence"], "Falha ao executar 'observe' no Farmax: Source identity changed since intake: address",
                    effect["generation"], error_kind="SOURCE_CONFLICT")
    repo = j.farmax_dispatch.repository
    original = repo.verify_linked_sale

    def while_reading(internal, proof):
        assert original(internal, proof)
        if interruption == "cancel":
            j.cancel(internal, "remote")
        elif interruption == "conflict":
            j.source_review(internal, {"kind": "SOURCE_CONFLICT", "message": "customer mismatch"})
        else:
            j.native_states([remote_state("IN_TRANSIT", revision="2")])
        return True

    repo.verify_linked_sale = while_reading
    j.scan_completed()
    assert j.get_order("123")["source_review"] and not j.next_effect()
    assert delivery(engine)[0] == "S"


@pytest.mark.parametrize("started,interactive,tray,hide", [(True, False, True, True), (False, False, True, False),
                                                            (True, True, True, False), (True, False, False, False)])
def test_only_unattended_success_with_tray_hides_once(started, interactive, tray, hide):
    from presenters.app_presenter import AppPresenter
    presenter = AppPresenter.__new__(AppPresenter)
    from PyQt5.QtCore import QObject
    QObject.__init__(presenter)
    presenter._view = Mock()
    presenter._view.tray_icon.has_tray_access.return_value = tray
    presenter._machine = Mock()
    presenter._connect_actions = Mock()
    presenter._dashboard_presenter = Mock(_is_started=started)
    presenter.run()
    if interactive:
        presenter._view.initial_screen.on_request_device_flow_start.connect.call_args.args[0]()
    signal = presenter._machine.logged_in_state.dashboard_state.entered
    if signal.connect.called:
        signal.connect.call_args.args[0]()
        signal.connect.call_args.args[0]()
    assert presenter._view.hide.call_count == int(hide)
