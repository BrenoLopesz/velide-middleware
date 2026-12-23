"""Native CDS: the durable receipt and both Qt publications must agree."""
from unittest.mock import MagicMock

import pytest
from PyQt5.QtCore import Qt

from api.sqlite_manager import DeliveryStatus, SQLiteManager
from config import TargetSystem
from models.cds_order_model import CdsOrder
from models.delivery_table_model import DeliveryRowStatus as Status, projection_details, sync_row_status
from repositories.deliveries_repository import DeliveryRepository
from services.deliveries_service import DeliveriesService
from services.strategies.cds_strategy import CdsStrategy
from services.sync_journal_service import SyncJournalService
import test_third_review_regressions


stack = test_third_review_regressions.stack


def publish(stack, state):
    journal, _, reconciler, _, _ = stack
    rows = journal.journal.native_states([state], farmax=False)
    reconciler._publish([state], rows)
    return rows[0]


@pytest.mark.parametrize("status,code,changes,expected", [
    ("INDETERMINATE", None, {}, Status.REVIEW),
    ("COMPLETED", "UNRESOLVED_HISTORY", {}, Status.REVIEW),
    (None, "UNRESOLVED_HISTORY", {}, Status.REVIEW),
    ("INDETERMINATE", "RECONCILED_OUTCOME", {}, Status.INDETERMINATE),
    ("COMPLETED", "RECONCILED_OUTCOME", {}, Status.RECONCILED_COMPLETED),
    ("COMPLETED", "RECONCILED_OUTCOME", {"execution": {"id": "old"}}, Status.REVIEW),
    ("COMPLETED", "RECONCILED_OUTCOME", {"error": "conflict"}, Status.REVIEW),
    ("COMPLETED", "RECONCILED_OUTCOME", {"deliveryId": None}, Status.REVIEW),
    ("COMPLETED", "RECONCILED_OUTCOME", {"retryable": True}, Status.REVIEW),
    ("PENDING", "RECONCILED_OUTCOME", {}, Status.REVIEW),
    (None, None, {}, Status.REVIEW),
    (None, None, {"deliveryId": None}, Status.REVIEW),
    ("COMPLETED", None, {}, Status.REVIEW),
    ("COMPLETED", None, {"execution": {"id": "trip", "courierId": "5",
                                        "startedAt": "2026-11-11T15:00:00Z"}}, Status.REVIEW),
    ("COMPLETED", None, {"execution": {"id": "trip", "courierId": "5", "status": "ABORTED",
                                        "startedAt": "2026-11-11T15:00:00Z",
                                        "completedAt": "2026-11-11T16:00:00Z"}}, Status.REVIEW),
])
def test_cds_outcome_survives_both_signals_polling_and_restart(
        stack, remote_state, status, code, changes, expected):
    store, service, _, table, gateway = stack
    pending = remote_state("PENDING", externalOrderId="cds-1", execution=None)
    original = publish(stack, pending)
    updates, errors = [], []
    service.delivery_update.connect(lambda _, value: updates.append(value))
    service.delivery_failed.connect(lambda _, message: errors.append(message))
    state = dict(pending, deliveryStatus=status, code=code, error=None)
    state.update(changes)
    for revision in ("2", "2", "3"):
        state["revision"] = revision
        updates.clear()
        row = publish(stack, state)
        assert updates == [expected, expected]
        assert table.rowCount() == 1
        assert table.index(0, 1).data() == expected.value
        tooltip = table.index(0, 1).data(Qt.ToolTipRole)
        assert "CDS" in tooltip and "Não reenvie" in tooltip and "Farmax" not in tooltip
        assert row["submission"] != "TERMINAL"
        assert bool(row["last_error"]) == (expected == Status.REVIEW)
        # Earlier CDS versions saved the snapshot without an error or projection.
        assert sync_row_status(dict(row, last_error=None)) == expected
        assert row["external_id"] == "remote" and row["payload"] == original["payload"]
        assert row["job_id"] == "job" and row["add_attempts"] == 1
        assert store.journal.claim(native=True) is None
        assert store.journal.next_effect() is None
    assert len(errors) == (1 if expected == Status.REVIEW else 0)

    # A fresh dispatcher must reconstruct the row before any new remote read.
    restarted = SyncJournalService(store.journal.path, store.journal.scope,
                                   source_timezone=store.journal.source_timezone)
    fresh = DeliveriesService(gateway, gateway.config, TargetSystem.CDS,
                              DeliveryRepository(), journal=restarted)
    try:
        dispatcher = fresh._dispatcher
        dispatcher._running = True
        dispatcher._restored(restarted.journal.restore(), dispatcher._ticket())
        order = fresh.get_order("cds-1")
        assert order.ui_status_hint == expected
        assert order.sync_details == service.get_order("cds-1").sync_details
        assert fresh._repository.get_by_external("remote") is order
        assert restarted.journal.claim(native=True) is None
    finally:
        fresh.stop_listening()
        restarted.pool.waitForDone()


def test_cds_revision_conflict_reopening_and_real_completion(stack, remote_state):
    store, service, _, table, _ = stack
    pending = remote_state("PENDING", externalOrderId="cds-1", execution=None)
    publish(stack, pending)
    declared = dict(pending, deliveryStatus="INDETERMINATE", code="RECONCILED_OUTCOME", revision="2")
    revised = dict(declared, deliveryStatus="COMPLETED", revision="3")
    for state, expected in ((declared, DeliveryStatus.INDETERMINATE),
                            (revised, DeliveryStatus.RECONCILED_COMPLETED)):
        publish(stack, state)
        with SQLiteManager(store.journal.path) as db:
            assert db.get_delivery_by_internal_id("cds-1") == ("remote", expected)
        assert table._data[0].status.name == expected.name
    publish(stack, declared)  # A delayed reply cannot undo the revision.
    assert table._data[0].status == Status.RECONCILED_COMPLETED
    for _ in range(2):
        publish(stack, dict(pending, revision="3"))
        assert table._data[0].status == Status.REVIEW
    for state, expected in (
        (dict(pending, revision="4"), DeliveryStatus.ADDED),
        (remote_state("IN_TRANSIT", "5", externalOrderId="cds-1"), DeliveryStatus.IN_PROGRESS),
        (remote_state("COMPLETED", "6", externalOrderId="cds-1"), DeliveryStatus.DELIVERED),
    ):
        row = publish(stack, state)
        assert not row["last_error"] and not service.get_order("cds-1").sync_details
        assert sync_row_status(row).name == table._data[0].status.name == expected.name
        with SQLiteManager(store.journal.path) as db:
            assert db.get_delivery_by_internal_id("cds-1") == ("remote", expected)
    assert row["submission"] == "TERMINAL"
    assert store.journal.active_orders().ids == ["cds-1"]
    assert store.journal.active_orders(audit=False).ids == []
    assert store.journal.claim(native=True) is None


def test_cds_feed_invalidation_keeps_the_declaration_until_a_verified_finish(stack, remote_state):
    store, service, reconciler, table, _ = stack
    journal = store.journal
    declared = remote_state("COMPLETED", externalOrderId="cds-1", execution=None, code="RECONCILED_OUTCOME")
    publish(stack, declared)
    journal.accept_change_page(dict(afterSequence="0", eventSequence="1", headSequence="1",
                                    resyncRequired=False,
                                    events=[dict(sequence="1", externalOrderId="cds-1", revision="2")]))
    row, = journal.restore()
    assert sync_row_status(row) == Status.RECONCILED_COMPLETED
    assert "CDS" in projection_details(row) and "Farmax" not in projection_details(row)
    # A read after downtime may skip the PENDING and IN_TRANSIT revisions.
    finished = remote_state("COMPLETED", revision="4", externalOrderId="cds-1")
    rows = journal.native_states([finished], farmax=False, dirty_claim=journal.claim_dirty_orders())
    updates = []
    service.delivery_update.connect(lambda _, status: updates.append(status))
    reconciler._publish([finished], rows)
    assert updates == [Status.DELIVERED]
    assert service.get_order("cds-1").ui_status_hint == Status.DELIVERED
    assert table.index(0, 1).data(Qt.ToolTipRole) is None
    assert not journal.dirty_orders() and not journal.claim(native=True)


def test_cds_reprinted_file_restores_original_reference_without_dispatch(stack, remote_state, qtbot):
    store, service, _, table, gateway = stack
    strategy = CdsStrategy(gateway.config, "unused", store)
    strategy._file_listener_worker = MagicMock()
    strategy._running = True
    service.set_strategy(strategy)
    service._dispatcher.queue_add = MagicMock()
    source = dict(nome_cliente="Fixture", endereco="Rua A, 1", horario_pedido="2026-11-11T11:00:00",
                  referencia="Portão azul",
                  contato_cliente="555", valor_pedido="10,00", _source_file="ent1.json",
                  _source_observation=("ent1.json", 1, 1, 1))
    order = strategy._transform(CdsOrder.model_validate(source), source["_source_file"])
    payload = order.model_dump(mode="json", by_alias=True)
    payload["internal_id"] = order.internal_id
    original = store.journal.accept(order.internal_id, payload, source["_source_file"])
    publish(stack, remote_state("COMPLETED", externalOrderId=order.internal_id,
                                code="RECONCILED_OUTCOME", execution=None))
    strategy._on_new_file_found(source)
    qtbot.waitUntil(lambda: strategy._file_listener_worker.acknowledge.called)
    service._dispatcher.queue_add.assert_not_called()
    assert table.rowCount() == 1 and table._data[0].id == order.internal_id
    assert service.get_order(order.internal_id).reference == source["referencia"]
    assert table._data[0].status == Status.RECONCILED_COMPLETED
    assert store.journal.get_order(order.internal_id)["payload"] == original["payload"]
    assert store.journal.claim(native=True) is None
