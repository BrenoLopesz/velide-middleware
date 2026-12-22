"""Open Farmax sales: intake, checkout boundaries, cancellation and recovery."""
import logging
import sqlite3
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from api.sqlite_manager import SQLiteManager
from api.sync_journal import SyncJournal
from connectors.farmax.cancellation import cancellation_progress
from connectors.farmax.errors import FarmaxEvidenceError, FarmaxWaitingError
from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
from connectors.farmax.farmax_repository import FarmaxRepository
from services.sync_journal_service import SyncJournalService
from test_farmax_delivery_repairs import payload, pending
from test_restored_write_fences import seeded


@pytest.fixture(params=["P", "E"])
def presale(farmax_stack, request):
    repo, engine = farmax_stack
    pending(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS=:code,CONCLUIDO='N',HORAFINAL=NULL"), {"code": request.param})
        conn.execute(text("DELETE FROM CAIXA"))
    return repo, engine


@pytest.mark.parametrize("legacy", [False, True])
def test_checkout_wait_ages_across_restart_and_resumes_on_change(
        tmp_path, presale, remote_state, monkeypatch, legacy):
    from connectors.farmax.errors import FarmaxCheckoutPending
    from models.delivery_table_model import DeliveryRowStatus as Status, sync_row_status, projection_details
    from test_farmax_undo_redo import apply, delivery

    repo, engine = presale
    journal = seeded(tmp_path, repo, "legacy|Farmax" if legacy else "review")
    now = [1000.]
    monkeypatch.setattr("api.sync_journal.time.time", lambda: now[0])
    if legacy:
        assert journal.claim() and journal.imported("123", "remote")
        data = dict(execution_id="run", started_at="2026-11-11T15:00:00Z",
                    occurred_at="2026-11-11T16:00:00Z", courier="courier")
        assert journal.enqueue_effect("123", "run:done", "DONE", data)
    else:
        journal.native_states([remote_state("COMPLETED")])
    assert sync_row_status(journal.get_order("123")) == Status.WRITE_PENDING
    for attempt in range(2):
        effect = journal.next_effect()
        with pytest.raises(FarmaxCheckoutPending) as wait:
            apply(journal, repo)
        assert journal.effect_result(effect["sequence"], str(wait.value), effect["generation"],
                                     error_kind=wait.value.kind)
        journal = SyncJournal(journal.path, journal.scope, source_timezone="America/Sao_Paulo")
        row = journal.get_order("123")
        assert row["projection_since"] == 1000
        assert sync_row_status(row) == Status.CHECKOUT
        assert "13:00" in projection_details(row)
        assert not journal.next_effect()
        now[0] += 31
    journal.checkout_warning_minutes = 1
    assert sync_row_status(journal.get_order("123")) == Status.CHECK_PRESALE
    assert delivery(engine) == ("S", None, None, None)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='S',CONCLUIDO='S',HORAFINAL='13:15:00'"))
    journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    apply(journal, repo)
    assert not journal.next_effect()
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
    assert sync_row_status(journal.get_order("123")) == Status.DELIVERED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT DISTINCT HORAFINAL FROM VENDAS")).scalar() == "13:15:00"


@pytest.mark.parametrize("legacy", [False, True])
def test_presale_status_change_alone_does_not_confirm_checkout(tmp_path, presale, remote_state, legacy):
    from connectors.farmax.errors import FarmaxCheckoutPending
    from test_farmax_undo_redo import apply, delivery

    repo, engine = presale
    journal = seeded(tmp_path, repo, "legacy|Farmax" if legacy else "review")
    if legacy:
        assert journal.claim() and journal.imported("123", "remote")
        assert journal.enqueue_effect("123", "run:done", "DONE", dict(
            execution_id="run", started_at="2026-11-11T15:00:00Z",
            occurred_at="2026-11-11T16:00:00Z", courier="courier"))
    else:
        journal.native_states([remote_state("COMPLETED")])
    # The first poll after intake already sees an ordinary status. The second
    # active item is still unfinished even though neither is labelled P/E.
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='S'"))
        conn.execute(text("UPDATE VENDAS SET CONCLUIDO='S' WHERE ORDEM=1"))
    journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    resumed = SyncJournal(journal.path, journal.scope, source_timezone="America/Sao_Paulo")
    with pytest.raises(FarmaxCheckoutPending):
        apply(resumed, repo)
    assert delivery(engine) == ("S", None, None, None)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM VENDAS WHERE STATUS='S'")).scalar() == 2
        conn.execute(text("UPDATE VENDAS SET CONCLUIDO='S' WHERE ORDEM=2"))
    apply(resumed, repo)
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
    assert not resumed.next_effect()


def test_ordinary_sale_without_presale_evidence_keeps_its_projection_rules(farmax_stack):
    repo, engine = farmax_stack
    pending(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET CONCLUIDO='N',HORAFINAL=NULL"))
    assert repo.apply_delivery_effect(123, payload(repo), "America/Sao_Paulo") == "COMPLETED_FIELDS_MATCH"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT DISTINCT CONCLUIDO,HORAFINAL FROM VENDAS")).all() == [("N", None)]


def test_open_presale_legacy_departure_and_early_completion_do_not_check_out(presale):
    repo, engine = presale
    assert repo.fetch_pending_ids() == [123]
    assert len(repo.fetch_deliveries_by_id((123,))) == 1
    with engine.connect() as conn:
        original = conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).all()
    zone = "America/Sao_Paulo"
    assert repo.apply_delivery_effect(123, payload(repo, "IN_ROUTE"), zone) == "DEPARTURE_FIELDS_MATCH"
    done = payload(repo)
    with pytest.raises(FarmaxWaitingError, match="pré-venda"):
        repo.apply_delivery_effect(123, done, zone)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).all() == original
        assert conn.execute(text("SELECT STATUS,HORA_CHEGADA FROM ENTREGAS")).one() == ("R", None)
        assert not conn.execute(text("SELECT * FROM CAIXA")).all()
        conn.execute(text("UPDATE VENDAS SET STATUS='S',CONCLUIDO='S',HORAFINAL='11:30:00'"))
    assert repo.apply_delivery_effect(123, done, zone) == "COMPLETED_FIELDS_MATCH"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).all() == [("V", "S", "11:30:00")] * 2


@pytest.mark.parametrize("condition", ["STATUS='X'", "STATUS=NULL", "CONCLUIDO='S'", "CONCLUIDO=NULL",
                                        "TIPO_VENDA='D'", "TIPO_VENDA='T'", "TIPO_VENDA=NULL"])
def test_unsupported_item_never_hidden_by_eligible_presale(presale, condition):
    repo, engine = presale
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET " + condition + " WHERE ORDEM=2"))
    with pytest.raises(FarmaxEvidenceError, match="STATUS=.*CONCLUIDO=.*TIPO_VENDA="):
        repo.fetch_deliveries_by_id((123,))
    progress = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    assert progress["decision"] == "UNRESOLVED" and progress["unknown_items"] == 1


@pytest.mark.parametrize("sale_type", ["P", "R", "M"])
def test_delivery_presale_does_not_inherit_other_open_sale_types(farmax_stack, sale_type):
    repo, engine = farmax_stack
    pending(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='P',CONCLUIDO='N',TIPO_VENDA=:kind"), {"kind": sale_type})
    assert repo.fetch_deliveries_by_id((123,))
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='E' WHERE ORDEM=2"))
    with pytest.raises(FarmaxEvidenceError, match="STATUS='E'"):
        repo.fetch_deliveries_by_id((123,))
    assert cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))["decision"] == "UNRESOLVED"


def test_repeated_rejections_are_one_run_and_never_cancellation_evidence(tmp_path, farmax_stack, caplog):
    repo, engine = farmax_stack
    pending(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'"))
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    assert journal.claim()["operation"] == "ADD" and journal.imported("123", "remote")

    def observe():
        return journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))

    assert observe()["accepted"]
    accepted = journal.get_order("123")["farmax_progress"]
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='private address'"))
    assert observe()["mismatch"] == "address"
    for _ in range(4):
        journal = SyncJournal(journal.path, journal.scope)
        assert not observe()["changed"]
    assert journal.get_order("123")["farmax_progress"] == accepted
    assert caplog.text.count("divergência de endereço") == 1
    assert "private address" not in caplog.text
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT repeats,last_seen IS NOT NULL FROM SyncFarmaxEvents ORDER BY sequence").fetchall() == [
            (0, 0), (4, 1)]
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='Rua A, 1',HORA='11:00:01'"))
    clock = observe()
    assert clock["mismatch"] == "sale_time" and "bloqueada" not in clock["reason"]
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET HORA='11:00:00'"))
    assert observe()["changed"]  # restored accepted snapshot ends the rejection run
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='private address'"))
    assert observe()["changed"]
    assert caplog.text.count("divergência de endereço") == 2
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='Rua A, 1',STATUS='I',CONCLUIDO='S'"))
    assert not observe()["request_cancel"]  # rejection still breaks E -> I adjacency


@pytest.mark.parametrize("sent", [False, True])
def test_open_presale_partial_then_full_cancellation(tmp_path, presale, sent):
    repo, engine = presale
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    if sent:
        assert journal.claim()["operation"] == "ADD"
        assert journal.imported("123", "remote")

    def observe():
        return journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))

    initial = observe()
    assert initial["decision"] == "ACTIVE" and initial["active_items"] == 2
    assert initial["accepted"] and initial["unknown_items"] == 0
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='C' WHERE ORDEM=2"))
    assert repo.fetch_deliveries_by_id((123,))
    partial = observe()
    assert partial["decision"] == "ACTIVE" and partial["percentage"] == 50 and not partial["unknown_items"]
    assert not partial["request_cancel"]
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='C'"))
    cancelled = observe()
    assert cancelled["decision"] == "CANCEL" and cancelled["request_cancel"]
    assert cancelled["cancellation_request_id"] == observe()["cancellation_request_id"]
    if sent:
        assert journal.claim()["operation"] == "DELETE"
    else:
        assert journal.claim() is None and journal.get_order("123")["cancellation"] == "ACKNOWLEDGED"


def test_presale_removal_requires_correlated_delete_and_final_item_evidence(tmp_path, presale):
    repo, engine = presale
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    assert journal.claim()["operation"] == "ADD" and journal.imported("123", "remote")

    def observe():
        return journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))

    assert observe()["decision"] == "ACTIVE"
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM ENTREGAS"))
        conn.execute(text("INSERT INTO DELIVERYLOG VALUES(100,123,'DELETE','2026-11-11 11:02:00')"))
    assert observe()["decision"] == "REMOVAL_CANDIDATE"
    assert journal.claim() is None
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='I',CONCLUIDO='S'"))
    assert observe()["request_cancel"]
    assert journal.claim()["operation"] == "DELETE"


@pytest.mark.parametrize("upgrade", [False, True])
def test_retained_pending_delivery_needs_same_open_e_presale_through_restart(tmp_path, presale, upgrade):
    repo, engine = presale
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    assert journal.claim()["operation"] == "ADD" and journal.imported("123", "remote")

    def observe(old=False):
        evidence = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
        if old:
            for item in evidence["items"]:
                del item["pending_delivery"]
        return journal.record_farmax_progress("123", evidence)

    opened = observe(upgrade)
    assert opened["decision"] == "ACTIVE"
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='I',CONCLUIDO='S'"))
    if upgrade:
        assert observe(True)["decision"] == "UNRESOLVED"
        assert journal.claim() is None
    journal = SyncJournal(journal.path, journal.scope)
    result = observe()
    if opened["ledger"][0]["status"] == "P":
        assert result["decision"] == "UNRESOLVED" and journal.claim() is None
        return
    assert result["request_cancel"] and result["presale_void"]
    assert not observe()["changed"]
    claim = journal.claim()
    assert (claim["operation"], claim["external_id"]) == ("DELETE", "remote")
    assert journal.cancelled("123", claim["attempts"], claim["cancellation_request_id"])
    assert not observe()["request_cancel"] and journal.claim() is None
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM ENTREGAS")).one() == ("S",)
        assert not conn.execute(text("SELECT * FROM CAIXA")).all()


@pytest.mark.parametrize("change", [
    "UPDATE VENDAS SET STATUS='S',CONCLUIDO='S'",
    "UPDATE VENDAS SET ID_PRODUTO=999 WHERE ORDEM=2",
    "DELETE FROM VENDAS WHERE ORDEM=1",
    "UPDATE VENDAS SET CD_FILIAL=2",
    "UPDATE VENDAS SET ENTREGA='N' WHERE ORDEM=2",
    "UPDATE VENDAS SET TIPO_VENDA='P'",
    "UPDATE ENTREGAS SET STATUS='R'",
    "UPDATE ENTREGAS SET HORA_SAIDA='11:01:00'",
    "UPDATE ENTREGAS SET HORA_CHEGADA='11:02:00'",
    "INSERT INTO ENTREGAS SELECT * FROM ENTREGAS",
    "DELETE FROM ENTREGAS",
    None,
])
def test_inactive_items_cannot_cancel_from_ambiguous_evidence(tmp_path, farmax_stack, change):
    repo, engine = farmax_stack
    pending(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'"))
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    assert journal.claim()["operation"] == "ADD" and journal.imported("123", "remote")

    def observe():
        return journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))

    if change:
        assert observe()["decision"] == "ACTIVE"
        with engine.begin() as conn:
            conn.execute(text(change))
        if "STATUS='S'" in change:
            assert observe()["decision"] == "ACTIVE"
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='I',CONCLUIDO='S'"))
    for _ in range(2):
        assert not observe()["request_cancel"]
        assert journal.claim() is None


@pytest.mark.parametrize("barrier", ["departure", "identity", "rejected", "review", "historical", "partial"])
def test_retained_delivery_void_does_not_override_conflicting_history(tmp_path, farmax_stack, barrier):
    repo, engine = farmax_stack
    pending(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N'"))
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    assert journal.claim()["operation"] == "ADD" and journal.imported("123", "remote")

    def observe():
        return journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))

    assert observe()["decision"] == "ACTIVE"
    if barrier == "departure":
        assert journal.enqueue_effect("123", "route", "IN_ROUTE", dict(
            execution_id="route", occurred_at="2026-11-11T15:00:00Z", courier="courier"))
    elif barrier == "historical":
        journal._farmax_holds.add("123")
    elif barrier == "review":
        journal.source_review("123", {"message": "review"})
    elif barrier == "rejected":
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET CD_FILIAL=2"))
        assert not observe()["accepted"]
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET CD_FILIAL=1"))
    elif barrier == "identity":
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET HORA='11:00:01'"))
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='I',CONCLUIDO='S'"))
        if barrier == "partial":
            conn.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N' WHERE ORDEM=2"))
    assert not observe()["request_cancel"]
    assert journal.get_order("123")["cancellation"] == "NONE"


def test_missing_delivery_rechecks_without_confusing_it_with_duplicate_or_cancellation(tmp_path, presale, caplog):
    _, engine = presale
    journal = SyncJournal(str(tmp_path / "source.db"), "legacy|Farmax")
    repo = FarmaxRepository(engine, journal=journal)
    journal.observe_source([("farmax:123", {"sale_id": "123"})], 5, True)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM ENTREGAS"))
        conn.execute(text("UPDATE VENDAS SET ENTREGA='N'"))
    with caplog.at_level(logging.INFO):
        assert not repo.fetch_pending_ids()
        assert not repo.fetch_deliveries_by_id((123,))
        assert "Nenhuma entrega encontrada" in caplog.text and "ERROR" not in caplog.text
    assert cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))["decision"] != "CANCEL"
    assert journal.claim() is None
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET ENTREGA='S'"))
        conn.execute(text("INSERT INTO ENTREGAS(CD_VENDA,CD_FILIAL,CD_CLIENTE,NOME,DATA,STATUS) VALUES(123,1,10,'TESTE','2026-11-11','S')"))
        conn.execute(text("INSERT INTO ENTREGAS SELECT * FROM ENTREGAS"))
    assert not repo.fetch_deliveries_by_id((123,))
    assert "Mais de uma entrega" in caplog.text
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT resolved FROM SyncSource WHERE source_id='farmax:123'").fetchone() == (0,)


def test_existing_rc5_rejection_retries_after_backoff_without_replaying_insert(tmp_path, presale, monkeypatch):
    _, engine = presale
    path = str(tmp_path / "source.db")
    now = [1000.]
    monkeypatch.setattr("api.sync_journal.time.time", lambda: now[0])
    journal = SyncJournal(path, "legacy|Farmax")
    journal.observe_source([("farmax:123", {"sale_id": "123"})], 5, True)
    journal.resolve_source("farmax:123", "Unknown sale item status")
    restarted = SyncJournal(path, journal.scope)
    assert not restarted.source_state()["pending"]
    now[0] += 31
    state = restarted.source_state()
    assert state["cursor"] == 5 and [row["source_id"] for row in state["pending"]] == ["farmax:123"]
    repo = FarmaxRepository(engine, journal=restarted)
    assert repo.fetch_deliveries_by_id((123,))[0].sale_id == 123


def test_existing_return_waits_quietly_then_accepts_velide_completion(tmp_path, farmax_stack, qtbot, caplog):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo, scope="legacy|Farmax")
    service = SyncJournalService(journal.path, journal.scope, source_timezone="America/Sao_Paulo")
    updater = FarmaxDeliveryUpdater(repo, MagicMock(), service)
    errors, successes = [], []
    updater.update_failed.connect(lambda *args: errors.append(args))
    updater.update_success.connect(lambda *args: successes.append(args))
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='12:55:00'"))
    start = dict(execution_id="route", occurred_at="2026-11-11T15:00:00Z", courier="courier")
    assert journal.enqueue_effect("123", "route:start", "IN_ROUTE", start)
    def attempts():
        with sqlite3.connect(journal.path) as db:
            return db.execute("SELECT attempts FROM SyncEffects WHERE operation='IN_ROUTE'").fetchone()[0]
    caplog.set_level(logging.INFO)
    try:
        updater.start()
        qtbot.waitUntil(lambda: attempts() == 1 and not updater._busy)
        assert not journal.next_effect() and journal.get_order("123")["projection_outcome"] == "PENDING"
        with SQLiteManager(journal.path) as db:
            db._get_conn().execute("UPDATE SyncEffects SET retry_at=0")
        updater._pump()
        qtbot.waitUntil(lambda: not updater._busy and not service._callbacks)
        assert attempts() == 1  # Only a changed remote target may wake this departure.
        assert journal.get_order("123")["projection_blocker"] == "RETURN_RECORDED"
        assert not errors and not successes
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert caplog.text.count("Aguardando a confirmação da entrega pelo Velide") == 1
        assert journal.enqueue_effect("123", "route:done", "DONE", dict(start, occurred_at="2026-11-11T16:00:00Z"))
        updater._pump()
        qtbot.waitUntil(lambda: successes == [("123", "DONE")])
        assert not errors and not journal.next_effect()
    finally:
        updater.stop()
        service.pool.waitForDone()
