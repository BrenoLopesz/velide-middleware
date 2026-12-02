import asyncio
import logging

from filelock import FileLock
from PyQt5.QtCore import QCoreApplication, QObject, pyqtSignal, QTimer, QThreadPool, QRunnable

from api.integration_history import IntegrationHistory
from api.import_delivery import ImportDelivery
from config import ReconciliationConfig
from services.integration_recovery import (
    JointRecovery, RecoveryBlocked, RecoveryStore, internal_identity,
)


class RecoverySignals(QObject):
    done = pyqtSignal(int)
    error = pyqtSignal(str)
    import_completed = pyqtSignal(str, str)
    import_failed = pyqtSignal(str, str)


class RecoveryWorker(QRunnable):
    def __init__(self, gateway, store, connector):
        super().__init__()
        self.gateway, self.store, self.connector = gateway, store, connector
        self.signals = RecoverySignals()

    def run(self):
        try:
            # Also excludes a second desktop process sharing this integration file.
            with FileLock(self.store.path + ".recovery.lock", timeout=0):
                count = asyncio.run(self.recover())
            self.signals.done.emit(count)
        except Exception as exc:
            self.signals.error.emit(str(exc))

    async def recover(self):
        try:
            client = self.gateway.get_client()
            if client is None:
                raise RecoveryBlocked("Authentication required")
            async with client:
                completed, failures = await ImportDelivery(client, self.store).resume_pending()
                for internal_id, delivery_id in completed:
                    self.signals.import_completed.emit(internal_identity(internal_id), delivery_id)
                for internal_id, error in failures:
                    self.signals.import_failed.emit(internal_identity(internal_id), error)
                source = IntegrationHistory(
                    client, self.store.scope[0], baselines=self.store.baselines()
                )
                return await JointRecovery(self.store, source).run()
        finally:
            # Each committed delivery transaction carries complete obligations.
            # Resume them even when authentication or a later history read fails.
            # Conversely, an ERP outage must not prevent authoritative catch-up.
            self.dispatch_pending()

    def dispatch_pending(self):
        if self.connector is None and self.store.pending():
            raise RecoveryBlocked("No recoverable commercial connector configured")
        if self.connector is not None:
            self.store.dispatch(self.connector)


class ReconciliationService(QObject):
    sync_started = pyqtSignal()
    sync_finished = pyqtSignal(int)
    sync_error = pyqtSignal(str)
    # Projection updates are presentation-only, never wired to ERP commands.
    projection_changed = pyqtSignal()
    import_completed = pyqtSignal(str, str)
    import_failed = pyqtSignal(str, str)
    delivery_in_route = pyqtSignal(str, str)  # Legacy API; never emitted.
    delivery_missing = pyqtSignal(str)  # Legacy API; never emitted.

    def __init__(self, gateway, tracking_service, api_config, target_system,
                 reconciliation_config=None):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self._gateway = gateway
        self.tracking_service = tracking_service
        self.config = reconciliation_config or ReconciliationConfig()
        self._busy = False
        self._requested = False
        self._stopped = False
        self.connector = None
        self.store = None
        if self.config.merchant_id and self.config.branch_id:
            self.store = RecoveryStore(
                tracking_service._sqlite.db_path, self.config.merchant_id,
                target_system.value, self.config.branch_id,
                merchant_timezone=self.config.merchant_timezone,
            )
            tracking_service.recovery_store = self.store
            gateway.recovery_store = self.store
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.trigger_reconciliation)
        # Owned by this QObject: shutdown/destruction cancels a deferred startup.
        # The event loop must start and presenter callbacks must be wired first.
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.timeout.connect(self.trigger_reconciliation)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.stop_service)

    def start_service(self):
        if self.config.enabled and not self.timer.isActive():
            self._stopped = False
            self._startup_timer.start(0)
            self.timer.start(self.config.sync_interval_ms)

    def stop_service(self):
        # An in-flight worker may finish its durable transaction; do not enqueue
        # another run when its result or a late notification reaches the UI.
        self._stopped = True
        self._requested = False
        self._startup_timer.stop()
        self.timer.stop()

    def register_websocket_event(self, _velide_id=None):
        self.trigger_reconciliation()

    def trigger_reconciliation(self):
        if self._stopped or not self.config.enabled:
            return
        if self._busy:
            self._requested = True
            return
        if self.store is None:
            self._handle_error("Recovery requires configured merchant_id and branch_id")
            return
        self._busy = True
        self.sync_started.emit()
        worker = RecoveryWorker(self._gateway, self.store, self.connector)
        worker.signals.done.connect(self._finished)
        worker.signals.error.connect(self._handle_error)
        worker.signals.import_completed.connect(self.import_completed.emit)
        worker.signals.import_failed.connect(self.import_failed.emit)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    def _finished(self, count):
        self._busy = False
        # Read committed rows; no asynchronous status writes or intermediate
        # administrative states race the authoritative projection.
        try:
            self._refresh_tracking()
        except Exception as exc:
            self._handle_error(str(exc))
            return
        self.sync_finished.emit(count)
        if self._requested:
            self._requested = False
            self.trigger_reconciliation()

    def _handle_snapshot_results(self, _snapshot):
        # A partial board, including an empty one, says nothing about outcomes.
        self.trigger_reconciliation()

    def _refresh_tracking(self):
        # Pre-login outbox recovery needs only the durable store. Initial cache
        # hydration/restoration still belongs to the dashboard's startup path.
        if self.tracking_service._ready:
            self.tracking_service.reload_committed()
            self.projection_changed.emit()

    def _handle_error(self, message):
        self._busy = False
        # Recovery may already have committed authoritative state and obligations.
        # An ERP outage must not keep a reopened mapping inactive in memory.
        if self.store is not None:
            try:
                self._refresh_tracking()
            except Exception:
                self.logger.exception("Falha ao carregar a projeção persistida")
        self.logger.error("Recuperação incompleta: %s", message)
        self.sync_error.emit(message)
