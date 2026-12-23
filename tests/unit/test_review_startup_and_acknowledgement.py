"""Second-pass regressions through the desktop's recovery and success callbacks."""
import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from PyQt5.QtCore import QThreadPool

from api.sqlite_manager import DeliveryStatus, SQLiteManager
from config import ReconciliationConfig, config
from main import build_services
from models.delivery_table_model import DeliveryRowStatus
from models.velide_delivery_models import Order
from presenters.dashboard_presenter import DashboardPresenter
from services.integration_recovery import RecoveryBlocked, RecoveryStore, canonical
from services.strategies.farmax_strategy import FarmaxStrategy
from states.main_state_machine import MainStateMachine
from utils.fix_asyncio import apply_asyncio_fix


@pytest.fixture
def desktop_factory(tmp_path, qtbot):
    """Real service/presenter/FSM wiring; only the ERP and HTTP boundaries are doubles."""
    # Match create_application(): Python 3.8 Windows needs selector loops in Qt workers.
    original_policy = asyncio.get_event_loop_policy()
    apply_asyncio_fix()
    desktops = []

    def create(enabled=True):
        path = str(tmp_path / "tracking.db")
        settings = config.model_copy(update={
            "sqlite_path": path,
            "reconciliation": ReconciliationConfig(
                enabled=enabled, merchant_id="merchant", branch_id="branch",
                sync_interval_ms=1000,
            ),
        })
        services = build_services(settings)
        erp = Mock()
        erp.verify_integration_effect.return_value = None
        erp.fetch_deliveries_by_id.return_value = []
        erp.fetch_recent_changes.return_value = []
        erp.fetch_sales_statuses_by_id.return_value = []
        strategy = FarmaxStrategy(
            Mock(), erp, services.tracking_persistence, services.websockets,
            services.reconciliation, services.deliverymen_retriever,
        )
        services.deliveries.set_strategy(strategy)
        services.deliverymen_retriever.set_strategy(strategy)
        machine = MainStateMachine(services)
        presenter = DashboardPresenter(Mock(tray_icon=None), services, machine, strategy)
        result = SimpleNamespace(
            services=services, strategy=strategy, erp=erp, machine=machine,
            presenter=presenter, store=services.reconciliation.store,
            tracking=services.tracking_persistence,
        )
        desktops.append(result)
        return result

    try:
        yield create
    finally:
        for desktop in desktops:
            desktop.strategy.stop_listening()
            desktop.machine.stop()
        assert QThreadPool.globalInstance().waitForDone(5000)
        qtbot.waitUntil(lambda: all(not d.services.reconciliation._busy for d in desktops))
        asyncio.set_event_loop_policy(original_policy)


def pending_completion(store):
    with SQLiteManager(store.path) as db:
        assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.DELIVERED)
    event = dict(
        origin="CONVENTIONAL", sourceKind="ROUTE", eventId="completed",
        deliveryId="delivery", routeId="route", executionId="execution",
        archiveSequence="2", effectOrder=2,
    )
    with store.transaction() as db:
        store.save_effect(db, "installation", "1.0", event, dict(
            type="COMPLETE_DELIVERY", occurredAt="2026-10-01T14:35:00-03:00",
        ))


def test_review_logged_out_boot_dispatches_without_hydrating_or_rebinding(desktop_factory, qtbot):
    desktop = desktop_factory()
    pending_completion(desktop.store)
    hydrated, changed, errors = Mock(), Mock(), []
    desktop.tracking.hydrated.connect(hydrated)
    recovery = desktop.services.reconciliation
    recovery.projection_changed.connect(changed)
    recovery.sync_error.connect(errors.append)
    desktop.machine.start()
    desktop.services.auth.error.emit("Session expired", "Refresh unavailable")
    # Construction schedules work; it must not run before presenter wiring/event loop.
    desktop.erp.apply_integration_effect.assert_not_called()
    assert not desktop.tracking._ready

    qtbot.waitUntil(lambda: bool(errors), timeout=5000)
    assert desktop.machine.logged_out_state in desktop.machine.configuration()
    assert errors == ["Authentication required"]
    assert recovery.timer.isActive()
    assert desktop.store.pending() == []
    assert desktop.store.mappings() == [("delivery", "1.0")]
    desktop.erp.apply_integration_effect.assert_called_once()
    hydrated.assert_not_called()
    changed.assert_not_called()
    assert not desktop.tracking._ready
    assert not desktop.tracking.reserve_id("new-order")
    assert not desktop.strategy._ingestor._is_running
    assert not desktop.strategy._status_tracker._is_running


def test_review_logged_out_scheduler_retries_erp_failure(desktop_factory, qtbot):
    desktop = desktop_factory()
    pending_completion(desktop.store)
    desktop.erp.apply_integration_effect.side_effect = [OSError("ERP offline"), None]
    errors = []
    desktop.services.reconciliation.sync_error.connect(errors.append)
    desktop.machine.start()
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)
    assert errors[0] == "ERP offline"
    assert len(desktop.store.pending()) == 1
    qtbot.waitUntil(lambda: len(errors) >= 2, timeout=5000)
    assert errors[1] == "Authentication required"
    assert desktop.store.pending() == []
    assert desktop.erp.apply_integration_effect.call_count == 2
    assert not desktop.tracking._ready


def test_review_dashboard_entry_still_performs_initial_hydration(desktop_factory, qtbot, monkeypatch):
    desktop = desktop_factory()
    pending_completion(desktop.store)
    hydrated, errors = Mock(), []
    desktop.tracking.hydrated.connect(hydrated)
    desktop.services.reconciliation.sync_error.connect(errors.append)
    monkeypatch.setattr(desktop.services.websockets, "start_service", Mock())
    desktop.machine.start()
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)
    hydrated.assert_not_called()

    # Authentication and roster approval advance the real FSM into the dashboard.
    desktop.services.auth.access_token.emit("isolated-token")
    workflow = desktop.machine.logged_in_state.deliverymen_mapping_workflow
    qtbot.waitUntil(lambda: workflow in desktop.machine.configuration())
    workflow.finished.emit()
    qtbot.waitUntil(lambda: desktop.tracking._ready)
    hydrated.assert_called_once()
    assert desktop.presenter._is_started
    assert desktop.tracking.get_external_id("1") == "delivery"
    assert desktop.strategy._ingestor._is_running
    assert desktop.strategy._status_tracker._is_running
    assert desktop.services.reconciliation.timer.isActive()
    desktop.erp.apply_integration_effect.assert_called_once()


def test_review_disabled_recovery_does_not_dispatch_on_boot(desktop_factory, qtbot):
    desktop = desktop_factory(enabled=False)
    pending_completion(desktop.store)
    desktop.services.reconciliation.register_websocket_event()
    qtbot.wait(20)
    desktop.erp.apply_integration_effect.assert_not_called()
    assert not desktop.services.reconciliation.timer.isActive()
    assert len(desktop.store.pending()) == 1


def test_rollout_checks_scoped_outbox_before_switching_profiles(desktop_factory, qtbot):
    desktop = desktop_factory(enabled=False)
    pending_completion(desktop.store)
    counts, errors = [], []
    journal = desktop.tracking.journal
    journal.pending_effects(counts.append, errors.append)
    qtbot.waitUntil(lambda: not journal._callbacks)
    assert not errors and counts == [1]
    desktop.store.dispatch(desktop.strategy._updater)
    journal.pending_effects(counts.append, errors.append)
    qtbot.waitUntil(lambda: not journal._callbacks)
    assert not errors and counts == [1, 0]


def test_review_shutdown_cancels_deferred_boot_and_notification_restarts(desktop_factory, qapp, qtbot):
    desktop = desktop_factory()
    pending_completion(desktop.store)
    qapp.aboutToQuit.emit()
    # A queued WebSocket notification must not resurrect work during shutdown.
    desktop.services.reconciliation.register_websocket_event()
    qtbot.wait(20)
    desktop.erp.apply_integration_effect.assert_not_called()
    assert not desktop.services.reconciliation.timer.isActive()
    assert not desktop.services.reconciliation._busy
    assert len(desktop.store.pending()) == 1


def test_review_shutdown_allows_inflight_commit_without_queued_rerun(desktop_factory, qtbot, qapp):
    desktop = desktop_factory()
    pending_completion(desktop.store)
    entered, release = Event(), Event()
    errors = []
    recovery = desktop.services.reconciliation
    recovery.sync_error.connect(errors.append)

    def apply(*args, source_check):
        assert callable(source_check)
        entered.set()
        assert release.wait(5)

    desktop.erp.apply_integration_effect.side_effect = apply
    try:
        qtbot.waitUntil(entered.is_set, timeout=5000)
        recovery.register_websocket_event()  # Busy: queued catch-up request.
        qapp.aboutToQuit.emit()
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)
    assert errors == ["Authentication required"]
    assert desktop.store.pending() == []
    desktop.erp.apply_integration_effect.assert_called_once()
    assert not recovery.timer.isActive()
    assert not recovery._busy
    assert not recovery._requested


def test_review_scope_mismatch_blocks_boot_before_tracking_or_dispatch(tmp_path, qtbot):
    path = str(tmp_path / "wrong-scope.db")
    original = RecoveryStore(path, "other-merchant", "Farmax", "branch")
    pending_completion(original)
    settings = config.model_copy(update={
        "sqlite_path": path,
        "reconciliation": ReconciliationConfig(merchant_id="merchant", branch_id="branch"),
    })
    with pytest.raises(RecoveryBlocked, match="another integration scope"):
        build_services(settings)
    assert original.mappings() == [("delivery", "1.0")]
    assert len(original.pending()) == 1
    with original.transaction() as db:
        assert db.execute("SELECT scope FROM IntegrationScope").fetchone() == (
            canonical(["other-merchant", "Farmax", "branch"]),
        )
        assert db.execute("SELECT count(*) FROM IntegrationExecution").fetchone() == (0,)


@pytest.mark.parametrize("hydrated_before_completion", [False, True])
def test_review_legacy_alias_job_completes_through_actual_desktop_callbacks(
        desktop_factory, qtbot, monkeypatch, hydrated_before_completion):
    desktop = desktop_factory()
    hydrated, completed, errors = Mock(), [], []
    desktop.tracking.hydrated.connect(hydrated)
    if hydrated_before_completion:
        desktop.tracking.initialize()
        assert desktop.tracking.reserve_id("1")
    order = Order.model_validate(dict(
        internal_id="1", customerName="Customer", address="Rua Original, 10",
        createdAt="2026-10-01T10:00:00-03:00",
    ))
    desktop.services.delivery_repository.add(order)
    request = dict(merchantId="merchant", idempotencyKey="reviewed-key",
                   createdAtIntent="2026-10-01T13:00:00Z")
    with desktop.store.transaction() as db:
        db.execute("INSERT INTO IntegrationImportIntent VALUES(?,?,NULL)",
                   ("1.0", canonical(dict(protocol="import-delivery-v1", input=request))))
        db.execute("INSERT INTO IntegrationImportJob VALUES('1.0','job','PENDING',NULL)")

    def handle(request_http):
        import json
        document = json.loads(request_http.content)["query"]
        if "getJobStatus(" in document:
            return httpx.Response(200, json={"data": {"getJobStatus": {
                "success": True,
                "job": dict(id="job", merchantId="merchant", status="COMPLETED",
                            createdAt="2026-10-01T13:01:00Z", payload=request,
                            result=dict(deliveryId="delivery")),
            }}})
        raise httpx.ReadError("history offline", request=request_http)

    class Client:
        _api_config = desktop.services.reconciliation._gateway.config

        async def __aenter__(self):
            self._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            return self

        async def __aexit__(self, *args):
            await self._client.aclose()

    monkeypatch.setattr(desktop.services.reconciliation._gateway, "get_client", Client)
    recovery = desktop.services.reconciliation
    # The history reader rechecks the gateway even for injected HTTP clients.
    recovery._gateway.update_token("isolated-token")
    recovery.import_completed.connect(lambda internal, external: completed.append((internal, external)))
    recovery.sync_error.connect(errors.append)
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)

    assert errors == ["history offline"]
    assert completed == [("1", "delivery")]
    assert desktop.store.mappings() == [("delivery", "1.0")]
    assert desktop.store.import_job("1")[1] == "COMPLETED"
    assert desktop.services.delivery_repository.get_by_external("delivery") is order
    assert hydrated.call_count == int(hydrated_before_completion)
    assert desktop.tracking._ready is hydrated_before_completion
    if hydrated_before_completion:
        assert desktop.tracking.get_external_id("1") == "delivery"
        assert desktop.tracking.get_current_status("1") == DeliveryStatus.ADDED
    else:
        assert desktop.tracking.get_external_id("1") is None
        desktop.tracking.initialize()
        assert desktop.tracking.get_external_id("1") == "delivery"
        hydrated.assert_called_once()


@pytest.mark.parametrize("cached", [False, True])
def test_review_acknowledgement_rejects_ambiguous_aliases_even_with_cached_match(desktop_factory, cached):
    desktop = desktop_factory()
    desktop.tracking.initialize()
    assert desktop.tracking.reserve_id("1")
    with SQLiteManager(desktop.store.path) as db:
        assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.DELIVERED)
    if cached:
        desktop.tracking.reload_committed()
    with SQLiteManager(desktop.store.path) as db:
        assert db.add_delivery_mapping("other-delivery", "1", DeliveryStatus.ADDED)
    before = desktop.store.mappings()
    with pytest.raises(RecoveryBlocked, match="Ambiguous"):
        desktop.strategy.on_delivery_added("1", "delivery")
    assert desktop.store.mappings() == before
    with desktop.store.transaction() as db:
        assert db.execute("SELECT count(*) FROM IntegrationExecution").fetchone() == (0,)


def test_review_acknowledgement_preserves_reviewed_mapping_status_and_checkpoint(desktop_factory):
    desktop = desktop_factory()
    desktop.tracking.initialize()
    assert desktop.tracking.reserve_id("1")
    with SQLiteManager(desktop.store.path) as db:
        assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.DELIVERED)
    desktop.store.establish_execution_checkpoint("delivery", "reviewed-cursor", "reviewed-proof")
    desktop.strategy.on_delivery_added("1", "delivery")
    assert desktop.store.mappings() == [("delivery", "1.0")]
    assert desktop.tracking.get_external_id(1) == "delivery"
    assert desktop.tracking.get_current_status(1) == DeliveryStatus.DELIVERED
    assert desktop.tracking.get_tracked_ids() == []
    assert desktop.store.execution_cursor("delivery") == "reviewed-cursor"
    with pytest.raises(ValueError, match="Cannot replace"):
        desktop.strategy.on_delivery_added("1", "different-delivery")
    assert desktop.store.mappings() == [("delivery", "1.0")]
    with desktop.store.transaction() as db:
        assert db.execute("SELECT proof FROM IntegrationExecution").fetchone() == ("reviewed-proof",)


def test_review_hydration_rejects_ambiguous_identity_without_publishing_cache(desktop_factory):
    desktop = desktop_factory()
    with SQLiteManager(desktop.store.path) as db:
        assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.DELIVERED)
        assert db.add_delivery_mapping("other-delivery", "1", DeliveryStatus.ADDED)
    hydrated = Mock()
    desktop.tracking.hydrated.connect(hydrated)
    with pytest.raises(RecoveryBlocked, match="Ambiguous"):
        desktop.tracking.initialize()
    hydrated.assert_not_called()
    assert not desktop.tracking._ready
    assert desktop.tracking.get_external_id("1") is None
    assert not desktop.tracking.reserve_id("new-order")


def test_review_success_notification_cannot_create_unproven_modern_identity(desktop_factory):
    desktop = desktop_factory()
    desktop.tracking.initialize()
    assert desktop.tracking.reserve_id("1")
    with pytest.raises(RecoveryBlocked, match="no durable mapping"):
        desktop.strategy.on_delivery_added("1", "unproven-delivery")
    assert desktop.store.mappings() == []
    assert desktop.tracking.get_external_id("1") is None
    with desktop.store.transaction() as db:
        assert db.execute("SELECT count(*) FROM IntegrationExecution").fetchone() == (0,)


def test_review_cache_ambiguity_reports_sync_failure_instead_of_escaping_qt_slot(desktop_factory):
    desktop = desktop_factory()
    desktop.tracking.initialize()
    with SQLiteManager(desktop.store.path) as db:
        assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.DELIVERED)
        assert db.add_delivery_mapping("other-delivery", "1", DeliveryStatus.ADDED)
    recovery = desktop.services.reconciliation
    errors, finished = [], Mock()
    recovery.sync_error.connect(errors.append)
    recovery.sync_finished.connect(finished)
    recovery._finished(2)
    assert errors == ["Ambiguous legacy internal identity"]
    finished.assert_not_called()
    assert not desktop.tracking._ready
    assert desktop.tracking.get_external_id("1") is None


def test_dashboard_entry_reports_ambiguous_hydration_without_escaping_qt(
        desktop_factory, qtbot, monkeypatch, caplog):
    desktop = desktop_factory(enabled=False)
    websocket_start = Mock()
    monkeypatch.setattr(desktop.services.websockets, "start_service", websocket_start)
    with SQLiteManager(desktop.store.path) as db:
        assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.ADDED)
        assert db.add_delivery_mapping("other-delivery", "1", DeliveryStatus.ADDED)

    with qtbot.captureExceptions() as exceptions:
        desktop.machine.logged_in_state.dashboard_state.entered.emit()

    assert exceptions == []
    assert "Ambiguous legacy internal identity" in caplog.text
    assert not desktop.presenter._is_started
    assert not desktop.tracking._ready
    assert not desktop.strategy._ingestor._is_running
    assert not desktop.strategy._status_tracker._is_running
    websocket_start.assert_not_called()
    assert desktop.store.mappings() == [("delivery", "1.0"), ("other-delivery", "1")]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_acknowledgement_signal_rejects_invalid_mapping_before_linking_repository(
        desktop_factory, qtbot, ambiguous):
    desktop = desktop_factory(enabled=False)
    desktop.tracking.initialize()
    assert desktop.tracking.reserve_id("1")
    order = Order.model_validate(dict(
        internal_id="1", customerName="Customer", address="Rua Original, 10",
        createdAt="2026-10-01T10:00:00-03:00",
    ))
    repository = desktop.services.delivery_repository
    repository.add(order)
    if ambiguous:
        with SQLiteManager(desktop.store.path) as db:
            assert db.add_delivery_mapping("delivery", "1.0", DeliveryStatus.ADDED)
            assert db.add_delivery_mapping("other-delivery", "1", DeliveryStatus.ADDED)
    before = desktop.store.mappings()
    failures, updates = [], []
    desktop.services.deliveries.delivery_failed.connect(
        lambda internal, error: failures.append((internal, error)),
    )
    desktop.services.deliveries.delivery_update.connect(
        lambda internal, status: updates.append((internal, status)),
    )

    with qtbot.captureExceptions() as exceptions:
        desktop.services.reconciliation.import_completed.emit("1", "delivery")

    assert exceptions == []
    assert repository.get_by_external("delivery") is None
    assert desktop.store.mappings() == before
    expected = "Ambiguous legacy internal identity" if ambiguous else (
        "Import acknowledgement has no durable mapping"
    )
    assert failures == [("1", expected)]
    assert updates == [("1", DeliveryRowStatus.ERROR)]
