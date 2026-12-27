from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt5.QtCore import QObject, pyqtSignal

from api.sqlite_manager import DeliveryStatus
from config import ApiConfig, TargetSystem
from connectors.farmax.farmax_delivery_ingestor import FarmaxDeliveryIngestor, FarmaxIngestorConfig
from connectors.farmax.identity import normalize_farmax_id
from models.velide_delivery_models import Order
from repositories.deliveries_repository import DeliveryRepository
from services.deliveries_service import DeliveriesService
from services.reconciliation_service import ReconciliationService
from workers.velide_worker import VelideWorker


def api_config():
    return ApiConfig(velide_server="https://api.invalid/",
                     velide_websockets_server="wss://api.invalid/")


def make_order(internal_id="123"):
    return Order(internal_id=internal_id, customerName="Fixture", address="Rua A, 1",
                 createdAt=datetime(2026, 11, 11, 12))


@pytest.mark.parametrize("raw", [123, 123.0, "123.0", "00123"])
def test_farmax_identity(raw):
    assert normalize_farmax_id(raw) == "123"


def test_identity_does_not_round_large_integers():
    assert normalize_farmax_id("9007199254740993") == "9007199254740993"
    for raw in ["123.5", "NaN", "inf", None]:
        with pytest.raises(ValueError):
            normalize_farmax_id(raw)


def test_cancel_float_id_removes_queued_order_and_repository(qtbot):
    service = DeliveriesService(MagicMock(), api_config(), TargetSystem.FARMAX,
                                DeliveryRepository())
    service._dispatcher._is_processing = True
    service._on_order_normalized(make_order("123.0"))
    assert service.get_order("123") is not None
    service._on_internal_order_cancelled("123.0", None)
    assert not service._dispatcher._queue
    assert service.get_order("123") is None


def test_cds_string_identity_is_unchanged(qtbot):
    service = DeliveriesService(MagicMock(), api_config(), TargetSystem.CDS,
                                DeliveryRepository())
    order = make_order("00123")
    service._sanitize_order_id(order)
    assert order.internal_id == "00123"


def test_successful_detail_retry_resumes_real_poll_timer(qtbot, monkeypatch):
    ingestor = FarmaxDeliveryIngestor(
        MagicMock(), MagicMock(journal=None), FarmaxIngestorConfig(poll_interval_ms=10)
    )
    ingestor._is_running = True
    ingestor._on_fetch_details_error("temporary", (123.0,))
    ingestor._retry_timer.stop()
    poll = MagicMock()
    monkeypatch.setattr(ingestor._thread_pool, "start", poll)
    ingestor._on_details_retrieved([])
    qtbot.waitUntil(lambda: poll.call_count == 1)
    ingestor.stop()


def test_reconciled_departure_emits_effect_and_missing_stays_active(qtbot):
    tracking = MagicMock()
    tracking.get_active_cache_snapshot.return_value = [
        ("123", "remote", DeliveryStatus.ADDED),
        ("124", "absent", DeliveryStatus.IN_PROGRESS),
    ]
    service = ReconciliationService(MagicMock(), tracking, api_config(), TargetSystem.FARMAX)
    received = []
    service.delivery_in_route.connect(lambda *args: received.append(args))
    service._handle_snapshot_results({"remote": ("ROUTED", "courier")})
    assert received == [("123", "courier")]
    tracking.mark_as_missing.assert_not_called()


def test_legacy_farmax_restart_keeps_old_mappings_out_of_polling(persistence_stack, qtbot):
    from services.sync_journal_service import SyncJournalService
    from services.tracking_persistence_service import TrackingPersistenceService

    old = [("old-" + str(i), str(i), DeliveryStatus.MISSING if i % 2 else DeliveryStatus.FAILED)
           for i in range(1, 1001)]
    with persistence_stack["db_manager"] as db:
        assert db.add_many_delivery_mappings(old + [
            ("active", "1001", DeliveryStatus.ADDED),
            ("route", "1002", DeliveryStatus.IN_PROGRESS),
        ]) == 1002
    service = SyncJournalService(persistence_stack["db_path"], "https://legacy.invalid/|Farmax")
    journal = service.journal
    journal.restore()  # RC2 has already populated SyncOrders on this installation.
    tracking = TrackingPersistenceService(persistence_stack["sqlite"], journal=service)
    with qtbot.waitSignal(tracking.hydrated, timeout=5000):
        tracking.initialize()
    tracking._cleanup_service.stop_routine()

    assert sorted(tracking.get_tracked_ids()) == [1001, 1002]
    assert sorted(tracking.get_active_monitored_ids()) == [1001, 1002]
    assert len(tracking.get_active_cache_snapshot()) == 2
    for external, internal, _ in old:
        assert tracking.get_external_id(internal) == external
        assert not tracking.reserve_id(internal)
    assert journal.claim() is None
    assert journal.get_order("1")["submission"] == "IMPORTED"
    with persistence_stack["db_manager"] as db:
        assert set(old).issubset(db.get_all_deliveries())


def test_legacy_inactive_status_cannot_hide_pending_work(persistence_stack, qtbot):
    from services.sync_journal_service import SyncJournalService
    from services.tracking_persistence_service import TrackingPersistenceService

    with persistence_stack["db_manager"] as db:
        assert db.add_delivery_mapping("remote", "123", DeliveryStatus.MISSING)
        assert db.add_delivery_mapping("second", "124", DeliveryStatus.FAILED)
    service = SyncJournalService(persistence_stack["db_path"], "https://legacy.invalid/|Farmax")
    journal = service.journal
    journal.restore()
    journal.cancel("123", "remote")
    journal.enqueue_effect("124", "route", "IN_ROUTE", {
        "execution_id": "trip", "occurred_at": "2026-11-11T15:00:00Z", "courier": "courier",
    })
    tracking = TrackingPersistenceService(persistence_stack["sqlite"], journal=service)
    with qtbot.waitSignal(tracking.hydrated, timeout=5000):
        tracking.initialize()
    tracking._cleanup_service.stop_routine()
    assert sorted(tracking.get_tracked_ids()) == [123, 124]
    assert journal.claim()["operation"] == "DELETE"
    assert journal.next_effect()["internal_id"] == "124"


def test_legacy_delete_notification_before_response_is_idempotent(persistence_stack, qtbot, caplog):
    from services.sync_journal_service import SyncJournalService
    from services.tracking_persistence_service import TrackingPersistenceService

    with persistence_stack["db_manager"] as db:
        db.add_delivery_mapping("remote", "123", DeliveryStatus.ADDED)
        db.add_delivery_mapping("other", "124", DeliveryStatus.DELIVERED)
    service = SyncJournalService(persistence_stack["db_path"], "https://legacy.invalid/|Farmax")
    tracking = TrackingPersistenceService(persistence_stack["sqlite"], journal=service)
    with qtbot.waitSignal(tracking.hydrated, timeout=5000):
        tracking.initialize()
    tracking._cleanup_service.stop_routine()
    journal = service.journal
    journal.cancel("123", "remote")
    claim = journal.claim()
    assert claim["operation"] == "DELETE"
    assert journal.cancelled("123")
    tracking.mark_as_cancelled("123")
    committed = journal.get_order("123")
    assert committed["cancellation"] == "ACKNOWLEDGED" and committed["submission"] == "TERMINAL"

    # The HTTP dispatcher still needs to finish presenting the same result.
    assert journal.cancelled("123")
    tracking.mark_as_cancelled(123.0)
    assert journal.get_order("123")["cancellation_request_id"] == claim["cancellation_request_id"]
    assert journal.claim() is None
    assert not journal.cancelled("123", claim["attempts"], claim["cancellation_request_id"])
    assert tracking.is_archived("123") and not tracking.reserve_id("123")
    assert not caplog.messages

    tracking.mark_as_cancelled("124")
    tracking.mark_as_cancelled("125")
    assert [message.rsplit(": ", 1)[-1] for message in caplog.messages] == ["124", "125"]
    with persistence_stack["db_manager"] as db:
        assert set(db.get_all_deliveries()) == {
            ("remote", "123", DeliveryStatus.CANCELLED), ("other", "124", DeliveryStatus.DELIVERED)}


def test_large_partial_snapshot_summarizes_missing_without_archiving(qtbot, caplog):
    tracking = MagicMock()
    tracking.get_active_cache_snapshot.return_value = [
        (str(i), "remote-" + str(i), DeliveryStatus.ADDED) for i in range(500)
    ]
    service = ReconciliationService(MagicMock(), tracking, api_config(), TargetSystem.FARMAX)
    missing = []
    totals = []
    service.sync_finished.connect(totals.append)
    service.delivery_missing.connect(missing.append)
    for _ in range(100):
        service._handle_snapshot_results({})
    assert totals == [0] * 100
    assert len(missing) == 500
    assert len(caplog.messages) == 1 and "500" in caplog.messages[0]
    from utils.log_messages import dashboard_message
    assert dashboard_message(caplog.records[0]) == "Fora da lista ativa: 500. Aguardando confirmação do Velide."
    tracking.get_active_cache_snapshot.return_value[-1] = ("500", "another", DeliveryStatus.ADDED)
    service._handle_snapshot_results({})
    assert missing[-1] == "500" and len(missing) == 501 and len(caplog.messages) == 2
    assert "remote-" not in caplog.text
    tracking.mark_as_missing.assert_not_called()
    tracking.update_status.assert_not_called()


def test_route_with_no_courier_never_claims_a_local_departure(qtbot, caplog):
    from utils.log_messages import dashboard_message
    tracking = MagicMock()
    tracking.get_active_cache_snapshot.return_value = [("4310", "remote", DeliveryStatus.ADDED)]
    service = ReconciliationService(MagicMock(), tracking, api_config(), TargetSystem.FARMAX)
    service._handle_snapshot_results({"remote": ("IN_TRANSIT", None)})
    tracking.update_status.assert_not_called()
    assert "4310" in dashboard_message(caplog.records[-1])
    assert "confira o entregador" in dashboard_message(caplog.records[-1])


def test_unavailable_client_emits_error_before_finished(qtbot):
    gateway = MagicMock()
    gateway.get_client.return_value = None
    worker = VelideWorker.for_snapshot(gateway)
    outcomes = []
    worker.signals.error.connect(lambda error: outcomes.append("error"))
    worker.signals.finished.connect(lambda: outcomes.append("finished"))
    worker.run()
    assert outcomes == ["error", "finished"]


def test_presenter_uses_only_fsm_business_signal(qtbot):
    from presenters.dashboard_presenter import DashboardPresenter
    from states.websocket_fsm import WebSocketFSM
    from models.velide_websockets_models import LatestAction

    class Socket(QObject):
        action_received = pyqtSignal(LatestAction)
        sig_connecting = pyqtSignal()
        sig_connected = pyqtSignal()
        sig_disconnected = pyqtSignal()
        sig_error = pyqtSignal()

    services = MagicMock()
    services.websockets = Socket()
    fsm = WebSocketFSM(services)
    _presenter = DashboardPresenter(MagicMock(), services,
                                  SimpleNamespace(websockets_state=fsm,
                                                  logged_in_state=MagicMock()),
                                  MagicMock(capabilities=set()))
    qtbot.waitUntil(lambda: fsm.machine.isRunning())
    services.websockets.sig_connected.emit()
    qtbot.waitUntil(lambda: fsm.s_connected in fsm.machine.configuration())
    action = LatestAction.model_construct()
    services.websockets.action_received.emit(action)
    services.velide_action_handler.handle_action.assert_called_once_with(action)
    fsm.machine.stop()


def test_dashboard_shows_connection_established_during_courier_setup(qtbot, monkeypatch):
    from PyQt5.QtGui import QFont
    from presenters.dashboard_presenter import DashboardPresenter
    from services.strategies.connectable_strategy import ERPFeature
    from services.velide_websockets_service import VelideWebsocketsService
    from states.websocket_fsm import WebSocketFSM
    from visual.screens.dashboard_screen import DashboardScreen

    monkeypatch.setattr("visual.fonts.fonts", {"regular_small": QFont()})
    dashboard = DashboardScreen()
    qtbot.addWidget(dashboard)
    services = MagicMock()
    services.websockets = VelideWebsocketsService(api_config(), MagicMock())
    fsm = WebSocketFSM(services)
    presenter = DashboardPresenter(
        SimpleNamespace(dashboard_screen=dashboard), services,
        SimpleNamespace(websockets_state=fsm, logged_in_state=MagicMock()),
        SimpleNamespace(capabilities={ERPFeature.DASHBOARD_FOOTER}),
    )
    try:
        # Both connections start in the background, before the dashboard is shown.
        qtbot.waitUntil(lambda: fsm.s_disconnected in fsm.machine.configuration())
        services.websockets.sig_connected.emit()
        qtbot.waitUntil(lambda: fsm.s_connected in fsm.machine.configuration())
        presenter.start()
        status = dashboard.footer.connection_status.label
        assert status.text() == "Conectado"
        footer = dashboard.footer
        footer.read_success(0)
        previous = footer.last_read
        services.websockets._socket_error("INCOMPLETE_UPDATE")
        assert "Em atraso" in footer.freshness.text() and status.text() == "Conectado"
        services.websockets.sig_disconnected.emit()
        qtbot.waitUntil(lambda: status.text() == "Desconectado")
        services.websockets.sig_connected.emit()
        qtbot.waitUntil(lambda: status.text() == "Conectado")
        assert footer.last_read == previous and "Em atraso" in footer.freshness.text()
        footer.read_success(0)
        assert "Lista:" in footer.freshness.text()
        with qtbot.waitSignal(services.websockets.access_refused) as refused:
            services.websockets._socket_error("Acesso ao canal do Velide recusado.")
        assert "permissões" in refused.args[0]
    finally:
        fsm.machine.stop()
