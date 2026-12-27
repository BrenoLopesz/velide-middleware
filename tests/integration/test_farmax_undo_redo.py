"""Committed reverse projections and replay races, with disposable ERP rows."""
import sqlite3

import pytest
from sqlalchemy import event, text

from api.sqlite_manager import SQLiteManager
from api.sync_journal import SyncJournal
from connectors.farmax.errors import FarmaxEvidenceError, FarmaxWaitingError
from test_restored_write_fences import seeded
from test_firebird_dialect import benign_firebird, firebird  # noqa: F401 - disposable localhost fixtures
from test_farmax_delivery_repairs import pending as set_pending


ZONE = "America/Sao_Paulo"


def apply(journal, repo):
    effect = journal.next_effect()
    assert effect
    result = journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert journal.effect_result(effect["sequence"], generation=effect["generation"], observation=result)
    return result


def delivery(engine):
    with engine.connect() as conn:
        return tuple(conn.execute(text("SELECT STATUS,CD_ENTREGADOR,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).fetchone())


@pytest.mark.parametrize("statuses", [
    ["PENDING", "IN_TRANSIT", "PENDING", "IN_TRANSIT"],
    ["IN_TRANSIT", "COMPLETED", "IN_TRANSIT", "COMPLETED"],
    ["IN_TRANSIT", "PENDING", "IN_TRANSIT", "PENDING"],
    ["COMPLETED", "PENDING", "COMPLETED"],
])
def test_committed_undo_redo_converges_and_preserves_original_times(tmp_path, farmax_stack, remote_state, statuses):
    repo, engine = farmax_stack
    if statuses[0] == "PENDING":
        set_pending(engine)
    journal = seeded(tmp_path, repo)
    for revision, status in enumerate(statuses, 1):
        state = remote_state(status, revision=str(revision), execution=None) if status == "PENDING" else remote_state(status, revision=str(revision))
        journal.native_states([state])
        apply(journal, repo)
        assert delivery(engine) == {
            "PENDING": ("S", None, None, None),
            "IN_TRANSIT": ("R", 5, "12:00:00", None),
            "COMPLETED": ("V", 5, "12:00:00", "13:00:00"),
        }[status]
        with engine.connect() as conn:
            assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [
                ("V" if status == "COMPLETED" else "S",)] * 2
            assert conn.execute(text("SELECT ID_OPERADORCAIXA,VALOR FROM CAIXA")).fetchone() == (90, 30)
        journal.native_states([state])
        assert journal.next_effect() is None


def test_missing_link_survives_remote_completion_and_restart(tmp_path, farmax_stack, remote_state):
    from connectors.farmax.errors import FarmaxMappingMissing
    from models.delivery_table_model import DeliveryRowStatus, projection_details, sync_row_status

    repo, engine = farmax_stack
    set_pending(engine)
    journal = seeded(tmp_path, repo)
    with SQLiteManager(journal.path) as db:
        db._get_conn().execute("DELETE FROM DeliverymenMapping")
    for revision, status in enumerate(("IN_TRANSIT", "COMPLETED"), 1):
        state = remote_state(status, revision=str(revision))
        journal.native_states([state])
        effect = journal.next_effect()
        with pytest.raises(FarmaxMappingMissing) as missing:
            apply(journal, repo)
        assert journal.effect_result(effect["sequence"], str(missing.value), effect["generation"],
                                     error_kind=missing.value.kind)
        journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
        journal.native_states([state])
        row = journal.get_order("123")
        assert sync_row_status(row) == DeliveryRowStatus.LINK_COURIER
        assert ("retorno" in projection_details(row)) == (revision == 2)
        assert journal.next_effect() is None
    assert delivery(engine) == ("S", None, None, None)
    with SQLiteManager(journal.path) as db:
        db.add_mapping("courier", "5")
    journal.wake_mapped_effects()
    apply(journal, repo)
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
    assert journal.next_effect() is None


def test_waiting_requires_no_courier_and_restores_tracking(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    apply(journal, repo)
    with SQLiteManager(journal.path) as db:
        db._get_conn().execute("DELETE FROM DeliverymenMapping")
    journal.native_states([remote_state("PENDING", revision="2", execution=None)])
    apply(journal, repo)
    assert journal.get_order("123")["submission"] == "IMPORTED"
    assert delivery(engine) == ("S", None, None, None)


@pytest.mark.parametrize("native_status", ["V", "C", "D", "I"])
def test_intervening_item_write_even_same_value_is_never_reversed(tmp_path, farmax_stack, remote_state, native_status):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    apply(journal, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS=:status WHERE ORDEM=1"), {"status": native_status})
    journal.native_states([remote_state("IN_TRANSIT", revision="2")])
    result = apply(journal, repo)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [(native_status,), ("S",)]
    assert delivery(engine) == ("R", 5, "12:00:00", None)
    if native_status == "V":
        assert result["outcome"] == "PARTIAL"


@pytest.mark.parametrize("status", ["PENDING", "IN_TRANSIT", "COMPLETED"])
def test_first_snapshot_cannot_overwrite_an_existing_return(tmp_path, farmax_stack, remote_state, status):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',CD_ENTREGADOR=99,HORA_SAIDA='11:00:00',HORA_CHEGADA='11:30:00'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='V' WHERE ORDEM=1"))
    state = remote_state(status)
    if status == "PENDING":
        state["execution"] = None
    journal.native_states([state])
    result = apply(journal, repo)
    assert result["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("V", 99, "11:00:00", "11:30:00")
    assert journal.get_order("123")["submission"] == "IMPORTED"
    assert not journal.next_effect()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [("V",), ("S",)]
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 0


@pytest.mark.parametrize("status", ["PENDING", "IN_TRANSIT", "COMPLETED"])
@pytest.mark.parametrize("local,departure", [("S", None), ("R", "11:30:00")])
def test_bootstrap_preserves_manual_assignment(tmp_path, farmax_stack, remote_state, status, local, departure):
    repo, engine = farmax_stack
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS=:status,CD_ENTREGADOR=99,HORA_SAIDA=:left"),
                     {"status": local, "left": departure})
    journal = seeded(tmp_path, repo)
    state = remote_state(status)
    if status == "PENDING":
        state["execution"] = None
    journal.native_states([state])
    result = apply(journal, repo)
    assert result["outcome"] == "RETURN_PRESERVED" and "99" in result["reason"]
    assert delivery(engine) == (local, 99, departure, None)
    assert not journal.next_effect()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS")).all() == [("S",)] * 2
    # A fresh departure, completion or reopening has its own authorization.
    if status == "PENDING":
        journal.native_states([remote_state("IN_TRANSIT", revision="2")])
        expected = ("R", 5, "12:00:00", None)
    elif status == "IN_TRANSIT":
        journal.native_states([remote_state(revision="2")])
        expected = ("V", 5, "12:00:00", "13:00:00")
    else:
        journal.native_states([remote_state("PENDING", execution=None, revision="2")])
        expected = ("S", None, None, None)
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == expected


@pytest.mark.parametrize("local,courier,departure", [
    ("S", None, None), ("S", 99, None), ("R", 99, "11:30:00"),
])
def test_unchanged_departure_after_restart_preserves_manual_logistics(
        tmp_path, farmax_stack, remote_state, local, courier, departure):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)  # First read already matched. There was no UPDATE.
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS=:status,CD_ENTREGADOR=:courier,HORA_SAIDA=:left"),
                     {"status": local, "courier": courier, "left": departure})
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    for revision in ("1", "2"):
        with sqlite3.connect(journal.path) as conn:
            conn.execute("UPDATE SyncEffects SET verified_at=0")
        journal.native_states([remote_state("IN_TRANSIT", revision=revision)])
        assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
        assert delivery(engine) == (local, courier, departure, None)
        assert not journal.next_effect()
    journal.native_states([remote_state(revision="3")])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")


def test_matching_first_finish_does_not_authorize_replay_over_manual_reset(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='13:00:00'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='V'"))
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=NULL,HORA_SAIDA=NULL,HORA_CHEGADA=NULL"))
        conn.execute(text("UPDATE VENDAS SET STATUS='S'"))
    with sqlite3.connect(journal.path) as conn:
        conn.execute("UPDATE SyncEffects SET verified_at=0")
    journal.native_states([remote_state()])
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("S", None, None, None)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS")).all() == [("S",)] * 2


def test_offline_finish_wins_once_then_waits_for_the_next_real_change(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='13:05:00'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='V'"))
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    journal.native_states([remote_state(revision="2")])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET HORA_CHEGADA='13:05:00'"))
    equivalent = remote_state(revision="3")
    equivalent["execution"]["completedAt"] = "2026-11-11T13:00:00.000-03:00"
    journal.native_states([equivalent])
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("V", 5, "12:00:00", "13:05:00")
    corrected = remote_state(revision="4")
    corrected["execution"]["completedAt"] = "2026-11-11T16:10:00Z"
    journal.native_states([corrected])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == ("V", 5, "12:00:00", "13:10:00")


def test_item_edit_on_matching_return_is_not_a_new_sale_item(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    apply(journal, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='S' WHERE ORDEM=2"))
    with sqlite3.connect(journal.path) as conn:
        conn.execute("UPDATE SyncEffects SET verified_at=0")
    journal.native_states([remote_state()])
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [("V",), ("S",)]


def test_crash_after_erp_commit_preserves_item_provenance(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    effect = journal.next_effect()
    journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    apply(journal, repo)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 1
    journal.native_states([remote_state("IN_TRANSIT", revision="2")])
    apply(journal, repo)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [("S",), ("S",)]


def test_rapid_corrections_replace_unstarted_work_and_reject_stale_ack(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state(revision="1")])
    old = journal.next_effect()
    journal.native_states([remote_state("IN_TRANSIT", revision="2")])
    journal.native_states([remote_state(revision="3")])
    assert not journal.effect_is_current(old["sequence"], old["generation"])
    apply(journal, repo)
    assert not journal.effect_result(old["sequence"], generation=old["generation"], observation="COMPLETED_FIELDS_MATCH")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 1


def test_audit_waits_for_route_finish_then_follows_explicit_undo_redo(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    state = remote_state("IN_TRANSIT")
    journal.native_states([state])
    apply(journal, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',CD_ENTREGADOR=99,HORA_CHEGADA='12:55:00'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='V'"))
    with sqlite3.connect(journal.path) as conn:
        conn.execute("UPDATE SyncEffects SET verified_at=0")
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    journal.native_states([state])
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("V", 99, "12:00:00", "12:55:00")
    assert not journal.next_effect()
    journal.native_states([remote_state(revision="2")])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
    assert journal.get_order("123")["submission"] == "TERMINAL"
    journal.native_states([remote_state("IN_TRANSIT", revision="3")])
    assert apply(journal, repo)["outcome"] == "PARTIAL"
    assert delivery(engine) == ("R", 5, "12:00:00", None)
    journal.native_states([remote_state(revision="4")])
    apply(journal, repo)
    assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).fetchall() == [
            ("V", "S", "11:05:00")] * 2
        assert conn.execute(text("SELECT ID_OPERADORCAIXA,VALOR FROM CAIXA")).fetchall() == [(90, 30)]


@pytest.mark.parametrize("already_matched", [False, True])
def test_lost_ack_cannot_replay_finish_over_later_edit(tmp_path, farmax_stack, remote_state, already_matched):
    from test_native_change_feed import page

    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)
    if already_matched:
        with engine.begin() as conn:
            conn.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='13:00:00'"))
            conn.execute(text("UPDATE VENDAS SET STATUS='V'"))
    journal.native_states([remote_state(revision="2")])
    pending = journal.next_effect()
    journal.apply_effect(pending["sequence"], pending["generation"], repo, ZONE, lambda: True)
    # The ERP committed, but SQLite never received the reply.
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET CD_ENTREGADOR=99,HORA_CHEGADA='13:10:00'"))
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    journal.accept_change_page(page(revision="3"))
    journal.native_states([remote_state(revision="3")], True, journal.claim_dirty_orders())
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("V", 99, "12:00:00", "13:10:00")
    with engine.connect() as conn:
        # One receipt for the matching initial departure and one for the finish.
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 2


@pytest.mark.parametrize("delay", ["courier", "checkout", "restart"])
def test_pending_finish_defers_only_to_proven_intervening_work(tmp_path, farmax_stack, remote_state, delay):
    """#118 refines #93 only when two post-action reads prove a later edit."""
    from connectors.farmax.cancellation import cancellation_progress
    from connectors.farmax.errors import FarmaxCheckoutPending, FarmaxMappingMissing
    from test_native_change_feed import page

    repo, engine = farmax_stack
    if delay == "checkout":
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET STATUS='E',CONCLUIDO='N',HORAFINAL=NULL"))
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)
    if delay == "courier":
        with SQLiteManager(journal.path) as db:
            db._get_conn().execute("DELETE FROM DeliverymenMapping")
    journal.native_states([remote_state(revision="2")])  # Finalizar Rota at 13:00
    if delay != "restart":
        pending = journal.next_effect()
        with pytest.raises(FarmaxMappingMissing if delay == "courier" else FarmaxCheckoutPending) as wait:
            apply(journal, repo)
        assert journal.effect_result(pending["sequence"], str(wait.value), pending["generation"],
                                     error_kind=wait.value.kind)

    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',CD_ENTREGADOR=99,HORA_CHEGADA='13:20:00'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='V',CONCLUIDO='S',HORAFINAL='13:10:00'"))
    if delay == "courier":
        with SQLiteManager(journal.path) as db:
            assert db.add_mapping("courier", "5")
        journal.wake_mapped_effects()
    elif delay == "checkout":
        journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    else:
        journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
        journal.accept_change_page(page(revision="3"))
        journal.native_states([remote_state(revision="3")], True, journal.claim_dirty_orders())

    result = apply(journal, repo)
    if delay == "checkout":
        # Checkout blocked the write *after* a post-finish snapshot of R.
        assert result["outcome"] == "RETURN_PRESERVED"
        assert delivery(engine) == ("V", 99, "12:00:00", "13:20:00")
        assert journal.get_order("123")["submission"] != "TERMINAL"
    else:
        assert result["outcome"] == "MATCHED"
        assert delivery(engine) == ("V", 5, "12:00:00", "13:00:00")
        assert journal.get_order("123")["submission"] == "TERMINAL"
    assert journal.next_effect() is None
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).fetchall() == [
            ("V", "S", "13:10:00")] * 2
        assert conn.execute(text("SELECT ID_OPERADORCAIXA,VALOR FROM CAIXA")).fetchall() == [(90, 30)]


def test_firebird_manual_return_waits_across_notifications_then_updates_once(tmp_path, firebird, remote_state):  # noqa: F811
    from datetime import time
    from test_native_change_feed import page

    repo, engine = firebird
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='V',CD_ENTREGADOR=99,HORA_SAIDA='11:00:00',HORA_CHEGADA='11:30:00'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='V'"))
    journal.accept_change_page(page(revision="2"))
    current = remote_state("IN_TRANSIT", revision="2")
    current["execution"]["revision"] = "12"
    journal.native_states([current], True, journal.claim_dirty_orders())
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("V", 99, time(11), time(11, 30))
    # The finish is real. A second notification before its worker starts
    # must not discard it, nor authorize a second write.
    journal.native_states([remote_state(revision="3")])
    journal.accept_change_page(page(after="1", end="2", head="2", revision="4"))
    journal.native_states([remote_state(revision="4")], True, journal.claim_dirty_orders())
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == ("V", 5, time(12), time(13))
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET HORA_CHEGADA='13:20:00'"))
    with sqlite3.connect(journal.path) as conn:
        conn.execute("UPDATE SyncEffects SET verified_at=0")
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    journal.native_states([remote_state(revision="5")])
    assert apply(journal, repo)["outcome"] == "RETURN_PRESERVED"
    assert delivery(engine) == ("V", 5, time(12), time(13, 20))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 3
        assert conn.execute(text("SELECT STATUS,CONCLUIDO,HORAFINAL FROM VENDAS")).fetchall() == [
            ("V", "S", time(11, 5))] * 2
        assert conn.execute(text("SELECT ID_OPERADORCAIXA,VALOR FROM CAIXA")).fetchall() == [(90, 30)]


@pytest.mark.parametrize("deleted", [True, False])
def test_cancel_delete_restore_does_not_latch_source_receipt(tmp_path, farmax_stack, remote_state, deleted):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("PENDING" if deleted else "CANCELLED", deleted=deleted, execution=None)])
    assert journal.get_order("123")["projection_outcome"] == "UNSUPPORTED"
    assert journal.get_order("123")["cancellation"] == "NONE"
    journal.native_states([remote_state("IN_TRANSIT", revision="2")])
    apply(journal, repo)
    assert delivery(engine)[0] == "R"


def test_known_correction_during_write_rolls_back_delivery_and_receipt(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    effect = journal.next_effect()
    invalidated = []
    def correction(conn, cursor, statement, *args):
        if not invalidated and statement.startswith("UPDATE ENTREGAS"):
            invalidated.append(True)
            journal.native_states([remote_state("PENDING", revision="2", execution=None)])
    event.listen(engine, "before_cursor_execute", correction)
    with pytest.raises(FarmaxWaitingError):
        journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert delivery(engine) == ("R", 5, "12:00:00", None)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 0


def test_feed_cursor_and_dirty_work_survive_restart_and_reject_older_read(tmp_path, farmax_stack, remote_state):
    repo, _ = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT", revision="5")])
    page = dict(afterSequence="0", eventSequence="1", headSequence="1", resyncRequired=False,
                events=[dict(sequence="1", externalOrderId="123", revision="7")])
    assert journal.accept_change_page(page)
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    assert journal.feed_status()["cursor"] == "1" and journal.dirty_orders()
    claim = journal.claim_dirty_orders()
    journal.native_states([remote_state("COMPLETED", revision="6")], True, claim)
    assert journal.next_effect() is None
    journal.native_states([remote_state("PENDING", revision="7", execution=None)], True, claim)
    assert journal.dirty_orders() == [] and journal.next_effect()["operation"] == "WAITING"


def test_firebird_atomic_receipts_reverse_only_owned_items(tmp_path, benign_firebird, remote_state):  # noqa: F811
    from datetime import time
    repo, engine = benign_firebird
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    apply(journal, repo)
    with engine.begin() as conn:
        # A native same-value write consumes ownership of this one item.
        conn.execute(text("UPDATE VENDAS SET STATUS='V' WHERE ORDEM=1"))
    journal.native_states([remote_state("IN_TRANSIT", revision="2")])
    assert apply(journal, repo)["outcome"] == "PARTIAL"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).fetchone() == ("R", time(12), None)
        assert conn.execute(text("SELECT STATUS,CHEQUE,CONCLUIDO,HORAFINAL FROM VENDAS ORDER BY ORDEM")).fetchall() == [
            ("V", "retained", "S", time(11, 5)), ("S", "retained", "S", time(11, 5))]
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 2
    journal.native_states([remote_state(revision="3")])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,CHEQUE FROM VENDAS ORDER BY ORDEM")).all() == [("V", "retained")] * 2
        assert conn.execute(text("SELECT * FROM CAIXA")).all() == [(123, 1, 90, 30)]


def test_firebird_native_cheque_change_aborts_projection_and_surfaces_reason(tmp_path, firebird, remote_state):  # noqa: F811
    repo, engine = firebird
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)
    with engine.connect() as conn:
        before = conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all()
    journal.native_states([remote_state(revision="2")])
    effect = journal.next_effect()
    with pytest.raises(FarmaxEvidenceError, match=r"VENDAS\.CHEQUE") as failure:
        apply(journal, repo)
    assert journal.effect_result(effect["sequence"], str(failure.value), effect["generation"],
                                 error_kind=failure.value.kind)
    row = journal.get_order("123")
    assert row["projection_outcome"] == "CONFLICT" and "VENDAS.CHEQUE" in row["projection_reason"]
    assert row["submission"] != "TERMINAL" and not journal.next_effect()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all() == before
        assert conn.execute(text("SELECT STATUS,HORA_CHEGADA,ENVIADO FROM ENTREGAS")).one() == ("R", None, "S")
        assert conn.execute(text("SELECT * FROM CAIXA")).all() == [(123, 1, 90, 30)]
        assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_ITEM_GUARD")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 1


def test_farmax_cancellation_does_not_replay_rejected_legacy_address(tmp_path, farmax_stack):
    from connectors.farmax.cancellation import cancellation_progress
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo, "legacy|Farmax")
    attempt = journal.claim()["attempts"]
    journal.freeze_request("123", {"idempotencyKey": "123"})
    journal.needs_review("123", "ADD", "Endereço inválido", attempt, "INVALID_ADDRESS")
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='C'"))
    progress = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    for _ in range(2):
        assert not journal.record_farmax_progress("123", progress)["request_cancel"]
        assert journal.get_order("123")["cancellation"] == "CONFLICT"
        assert journal.claim() is None


def test_same_source_cancellation_evidence_cannot_recancel_restored_order(tmp_path, farmax_stack, remote_state):
    from connectors.farmax.cancellation import cancellation_progress
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("PENDING", execution=None)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='C'"))
    progress = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    assert journal.record_farmax_progress("123", progress)["request_cancel"]
    request = journal.claim(native=True)
    request_id = request["cancellation_request_id"]
    journal.native_states([remote_state("CANCELLED", revision="2", execution=None,
                                       cancellation="ACKNOWLEDGED", cancellationRequestId=request_id)])
    journal.native_states([remote_state("PENDING", revision="3", execution=None,
                                       cancellation="SUPERSEDED", cancellationRequestId=request_id)])
    assert journal.get_order("123")["cancellation"] == "NONE"
    assert not journal.cancelled("123", request["attempts"], request_id)
    assert not journal.record_farmax_progress("123", progress)["request_cancel"]
    with sqlite3.connect(journal.path) as conn:
        assert conn.execute("SELECT disposition FROM SyncCancellationReceipts ORDER BY disposition").fetchall() == [
            ("ACKNOWLEDGED",), ("SUPERSEDED",)]


@pytest.mark.parametrize("backend", ["farmax_stack", "firebird"])
def test_restored_delivery_waits_for_same_sources_commercial_eligibility(
        tmp_path, request, remote_state, backend):
    from connectors.farmax.cancellation import cancellation_progress
    repo, engine = request.getfixturevalue(backend)
    set_pending(engine)
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("PENDING", execution=None)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='C'"))
    intent = journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    journal.native_states([remote_state("CANCELLED", revision="2", execution=None,
        cancellation="ACKNOWLEDGED", cancellationRequestId=intent["cancellation_request_id"])])
    journal.native_states([remote_state("PENDING", revision="3", execution=None,
        cancellation="SUPERSEDED", cancellationRequestId=intent["cancellation_request_id"])])
    before = delivery(engine)
    effect = journal.next_effect()
    with pytest.raises(FarmaxWaitingError) as pending:
        journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert journal.effect_result(effect["sequence"], str(pending.value), effect["generation"],
                                 error_kind=pending.value.kind)
    row = journal.get_order("123")
    assert row["source_review"] is None and row["projection_outcome"] == "PENDING"
    assert delivery(engine) == before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [("C",), ("C",)]
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 0
    # Only the source operator restores commercial eligibility. No remote
    # revision change or review-hold clearing is needed to retry the same target.
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET STATUS='S'"))
    active = journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))
    assert active["accepted"] and active["decision"] == "ACTIVE"
    assert journal.retry_work("123")["retry_operation"] == "LOCAL"
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine) == ("S", None, None, None)


def test_source_identity_conflict_stays_latched_when_items_become_active(tmp_path, farmax_stack, remote_state):
    from connectors.farmax.cancellation import cancellation_progress
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    original_customer = repo.fetch_deliveries_by_id((123,), pending_only=False)[0].source_context["customer_id"]
    journal.native_states([remote_state("PENDING", execution=None)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET CD_CLIENTE=999"))
        conn.execute(text("UPDATE VENDAS SET CD_CLIENTE=999,STATUS='C'"))
    effect = journal.next_effect()
    with pytest.raises(FarmaxEvidenceError, match="Source identity changed") as conflict:
        journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert conflict.value.kind == "SOURCE_CONFLICT"
    assert journal.effect_result(effect["sequence"], str(conflict.value), effect["generation"],
                                 error_kind=conflict.value.kind)
    review = journal.get_order("123")["source_review"]
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET CD_CLIENTE=:customer"), {"customer": original_customer})
        conn.execute(text("UPDATE VENDAS SET CD_CLIENTE=:customer,STATUS='S'"), {"customer": original_customer})
    assert journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))))["accepted"]
    journal.native_states([remote_state("PENDING", revision="2", execution=None)])
    assert journal.get_order("123")["source_review"] == review
    assert journal.next_effect() is None
    with pytest.raises(ValueError, match="Resolve the source review"):
        journal.retry_work("123")


def test_hold_is_a_partial_visibility_result_and_release_reconciles(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    set_pending(engine)
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("PENDING", execution=None, heldAt="2026-11-11T15:00:00Z")])
    apply(journal, repo)
    assert journal.get_order("123")["projection_outcome"] == "PARTIAL"
    assert delivery(engine)[0] == "S"
    journal.native_states([remote_state("PENDING", revision="2", execution=None, heldAt=None)])
    apply(journal, repo)
    assert journal.get_order("123")["projection_outcome"] == "MATCHED"


@pytest.mark.parametrize("status", ["IN_TRANSIT", "COMPLETED"])
def test_same_status_replaces_execution_courier_and_business_times(tmp_path, farmax_stack, remote_state, status):
    repo, engine = farmax_stack
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO VENDEDORES VALUES(7,1,'Second courier','E','A')"))
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state(status)])
    apply(journal, repo)
    with SQLiteManager(journal.path) as db:
        db.add_mapping("second-courier", "7")
    state = remote_state(status, revision="2", route="second-route")
    state["execution"].update(courierId="second-courier", startedAt="2026-11-11T17:00:00Z",
                              completedAt="2026-11-11T18:00:00Z" if status == "COMPLETED" else None)
    journal.native_states([state])
    apply(journal, repo)
    assert delivery(engine) == ("V" if status == "COMPLETED" else "R", 7, "14:00:00",
                                "15:00:00" if status == "COMPLETED" else None)


def test_new_source_request_survives_snapshot_of_older_superseded_receipt(tmp_path, farmax_stack, remote_state):
    repo, _ = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("PENDING", execution=None)])
    journal.cancel("123")
    new_request = journal.claim(native=True)
    journal.native_states([remote_state("PENDING", revision="2", execution=None,
                                       cancellation="SUPERSEDED", cancellationRequestId="older-request")])
    assert journal.dispatch_is_current("123", new_request["attempts"], "DELETE")
    assert journal.get_order("123")["cancellation"] == "REQUESTED"


def test_transport_invalidation_does_not_hide_same_revision_conflict(tmp_path, farmax_stack, remote_state):
    repo, _ = farmax_stack
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT", revision="5")])
    journal.accept_change_page(dict(afterSequence="0", eventSequence="1", headSequence="1", resyncRequired=False,
                                   events=[dict(sequence="1", externalOrderId="123", revision="5")]))
    journal.native_states([remote_state("COMPLETED", revision="5")], True, journal.claim_dirty_orders())
    assert journal.next_effect() is None
    assert "Conflicting lifecycle" in journal.get_order("123")["last_error"]


@pytest.mark.parametrize("relation", ["ENTREGAS", "VENDAS", "VELIDE_PROJECTION_APPLY"])
def test_erp_failure_rolls_back_projection_item_versions_and_receipt(tmp_path, farmax_stack, remote_state, relation):
    from sqlalchemy.exc import DBAPIError
    from connectors.farmax.projection_ledger import ProjectionLedger
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    ProjectionLedger(engine).ensure()
    operation = "INSERT" if relation == "VELIDE_PROJECTION_APPLY" else "UPDATE"
    with engine.begin() as conn:
        conn.execute(text("CREATE TRIGGER FAIL_PROJECTION BEFORE " + operation + " ON " + relation +
                          " BEGIN SELECT RAISE(ABORT,'injected failure'); END"))
    journal.native_states([remote_state()])
    effect = journal.next_effect()
    with pytest.raises(DBAPIError):
        journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert journal.next_effect()["state"] == "PENDING"
    assert delivery(engine) == ("R", 5, "12:00:00", None)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [("S",), ("S",)]
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_ITEM_GUARD")).scalar() == 0


def test_completed_order_audit_refreshes_new_item_keys_without_live_tracking(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    journal = seeded(tmp_path, repo)
    state = remote_state()
    journal.native_states([state])
    apply(journal, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET ID_PRODUTO=103,ORDEM=3,STATUS='S' WHERE ORDEM=2"))
    with sqlite3.connect(journal.path) as conn:
        conn.execute("UPDATE SyncEffects SET verified_at=0")
    journal.native_states([state])
    apply(journal, repo)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT ID_PRODUTO,STATUS FROM VENDAS ORDER BY ORDEM")).fetchall() == [(101, "V"), (103, "V")]
