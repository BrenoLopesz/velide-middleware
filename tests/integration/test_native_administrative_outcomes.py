"""A declared outcome is not a conventional trip, even after a restart."""
from datetime import time

import pytest
from sqlalchemy import text

from api.sqlite_manager import SQLiteManager, DeliveryStatus
from api.sync_journal import SyncJournal
from models.delivery_table_model import DeliveryRowStatus, projection_details, sync_row_status
from repositories.deliveries_repository import DeliveryRepository
from services.deliveries_service import DeliveriesService
from config import TargetSystem
from test_farmax_end_to_end import composition, native_state, worker_event_loop_policy  # noqa: F401
from test_farmax_undo_redo import apply, delivery, ZONE
from test_firebird_dialect import firebird  # noqa: F401
from test_restored_write_fences import seeded


@pytest.mark.parametrize("status,expected", [
    ("INDETERMINATE", DeliveryRowStatus.INDETERMINATE),
    ("COMPLETED", DeliveryRowStatus.RECONCILED_COMPLETED),
])
def test_administrative_outcome_is_visible_through_both_qt_signals(composition, status, expected):
    app = composition()
    service = DeliveriesService(app.gateway, app.api_config, TargetSystem.FARMAX, DeliveryRepository(),
                                journal=app.service)
    updates, errors = [], []
    service.delivery_update.connect(lambda _, value: updates.append(value))
    service.delivery_failed.connect(lambda _, error: errors.append(error))
    app.reconciler.order_restored.connect(service._on_order_restored)
    app.reconciler.order_state.connect(service.on_native_state)
    state = dict(native_state(123, status), execution=None, code="RECONCILED_OUTCOME")
    for revision in ("1", "2"):
        state["revision"] = revision
        app.reconciler._publish([state], app.journal.native_states([state]))
    assert updates and set(updates) == {expected}
    assert "Farmax" in service.get_order("123").sync_details
    assert app.persistence.is_archived("123") and 123 not in app.persistence.get_active_monitored_ids()
    assert not errors and not app.intents and app.journal.next_effect() is None
    with app.engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,HORA_SAIDA,HORA_CHEGADA FROM ENTREGAS")).one() == ("S", None, None)


@pytest.mark.parametrize("status,code", [
    ("INDETERMINATE", None), ("COMPLETED", "UNRESOLVED_HISTORY"), (None, "UNRESOLVED_HISTORY"),
])
def test_unproven_outcome_cannot_look_like_an_ordinary_delivery(tmp_path, farmax_stack, remote_state, status, code):
    journal = seeded(tmp_path, farmax_stack[0])
    row, = journal.native_states([remote_state(status, code=code, execution=None)])
    assert sync_row_status(row) == DeliveryRowStatus.REVIEW
    assert "Farmax" in projection_details(row)
    assert journal.next_effect() is None


def test_contradictory_trip_does_not_override_review_or_cancel(tmp_path, farmax_stack, remote_state):
    journal = seeded(tmp_path, farmax_stack[0])
    state = remote_state("COMPLETED", code="RECONCILED_OUTCOME")
    row, = journal.native_states([state])
    assert sync_row_status(row) == DeliveryRowStatus.REVIEW
    assert not journal.next_effect()
    journal.cancel("123", "remote")
    row, = journal.native_states([dict(state, revision="2", execution=None)])
    assert sync_row_status(row) == DeliveryRowStatus.DELETING
    assert not journal.next_effect()


def test_reconciliation_fences_unwritten_finish_and_reopen_resumes_same_identity(tmp_path, firebird, remote_state):
    repo, engine = firebird
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("IN_TRANSIT")])
    apply(journal, repo)
    journal.native_states([remote_state("COMPLETED", revision="2")])
    old = journal.next_effect()
    assert old["operation"] == "DONE"
    for revision, status, expected in (
        ("3", "INDETERMINATE", DeliveryStatus.INDETERMINATE),
        ("4", "COMPLETED", DeliveryStatus.RECONCILED_COMPLETED),
    ):
        state = remote_state(status, revision=revision, code="RECONCILED_OUTCOME", execution=None)
        journal.native_states([state])
        assert not journal.effect_result(old["sequence"], generation=old["generation"],
                                         observation="COMPLETED_FIELDS_MATCH")
        journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
        row, = journal.restore()
        assert sync_row_status(row).name == expected.name and not row["last_error"]
        assert row["submission"] != "TERMINAL"
        assert journal.next_effect() is None
        with SQLiteManager(journal.path) as db:
            assert db.get_delivery_by_internal_id("123") == ("remote", expected)
        assert delivery(engine) == ("R", 5, time(12), None)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 0
    journal.native_states([remote_state("PENDING", revision="5", execution=None)])
    apply(journal, repo)
    assert delivery(engine) == ("S", None, None, None)
    journal.native_states([remote_state("COMPLETED", revision="6", route="new")])
    apply(journal, repo)
    assert delivery(engine) == ("V", 5, time(12), time(13))
    assert journal.get_order("123")["external_id"] == "remote"
