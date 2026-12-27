import asyncio
import logging
import time
from typing import Dict

from filelock import FileLock
from PyQt5.QtCore import QCoreApplication, QObject, pyqtSignal, QTimer, QThreadPool, QRunnable

from api.integration_history import IntegrationHistory
from api.import_delivery import ImportDelivery
from api.sqlite_manager import DeliveryStatus
from config import ReconciliationConfig
from utils.velide_status_to_local import map_velide_status_to_local
from workers.velide_worker import VelideWorker
from services.integration_recovery import (
    JointRecovery, RecoveryBlocked, RecoveryStore, internal_identity,
)


class RecoverySignals(QObject):
    done = pyqtSignal(int)
    partial = pyqtSignal(int, int)  # verified deliveries, sales awaiting ERP acknowledgment
    error = pyqtSignal(str)
    import_completed = pyqtSignal(str, str)
    import_failed = pyqtSignal(str, str)


class RecoveryWorker(QRunnable):
    def __init__(self, gateway, store, connector):
        super().__init__()
        self.gateway, self.store, self.connector = gateway, store, connector
        self.generation = getattr(gateway, "generation", None)
        self.write_failed = False
        self.pending_sales = 0
        self.signals = RecoverySignals()

    def run(self):
        try:
            # Also excludes a second desktop process sharing this integration file.
            with FileLock(self.store.path + ".recovery.lock", timeout=0):
                count = asyncio.run(self.recover())
            if self.pending_sales:
                self.signals.partial.emit(count, self.pending_sales)
            else:
                self.signals.done.emit(count)
        except Exception as exc:
            self.signals.error.emit(str(exc))

    async def recover(self):
        try:
            client = self.gateway.get_client()
            if client is None or self.generation != getattr(self.gateway, "generation", None):
                raise RecoveryBlocked("Authentication required")
            async with client:
                ready = lambda: self.generation == getattr(self.gateway, "generation", None) and self.gateway.is_ready()
                completed, failures = await ImportDelivery(client, self.store, ready).resume_pending()
                for internal_id, delivery_id in completed:
                    self.signals.import_completed.emit(internal_identity(internal_id), delivery_id)
                for internal_id, error in failures:
                    self.signals.import_failed.emit(internal_identity(internal_id), error)
                source = IntegrationHistory(
                    client, self.store.scope[0], baselines=self.store.baselines(), ready=ready
                )
                return await JointRecovery(self.store, source).run()
        finally:
            # Each committed delivery transaction carries complete obligations.
            # Resume them even when authentication or a later history read fails.
            # Conversely, an ERP outage must not prevent authoritative catch-up.
            try:
                self.dispatch_pending()
            except Exception:
                self.write_failed = True
                raise

    def dispatch_pending(self):
        if self.connector is None and self.store.pending():
            raise RecoveryBlocked("No recoverable commercial connector configured")
        if self.connector is not None:
            self.store.dispatch(self.connector)
            self.pending_sales = len(self.store.outstanding_sales())


class ReconciliationService(QObject):
    sync_started = pyqtSignal()
    sync_finished = pyqtSignal(int)
    sync_partial = pyqtSignal(int, int)
    sync_error = pyqtSignal(str)
    # Projection updates are presentation-only, never wired to ERP commands.
    projection_changed = pyqtSignal()
    import_completed = pyqtSignal(str, str)
    import_failed = pyqtSignal(str, str)
    # Only unscoped legacy clients consume board snapshots.
    delivery_in_route = pyqtSignal(str, str)
    delivery_route_fact = pyqtSignal(str, str, dict)
    delivery_missing = pyqtSignal(str)
    delivery_reappeared = pyqtSignal(str, object)

    def __init__(self, gateway, tracking_service, api_config, target_system,
                 reconciliation_config=None):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self._worker = None
        self._gateway = gateway
        self.tracking_service = tracking_service
        self.config = reconciliation_config or ReconciliationConfig()
        self._busy = False
        self._requested = False
        self._stopped = False
        self._rollout_paused = False
        self._websocket_cooldowns = {}
        self._missing = set()
        self.connector = None
        self.store = None
        if self.config.merchant_id or self.config.branch_id:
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
        if self._rollout_paused or (self.store is None and not self._gateway.is_ready()):
            return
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

    def pause_for_rollout(self):
        self._resume_running = self.timer.isActive()
        self._rollout_paused = True
        self.stop_service()

    def resume_after_rollout(self):
        self._rollout_paused = False
        if self._resume_running:
            self.start_service()

    def register_websocket_event(self, velide_id=None):
        if self.store is None:
            self._websocket_cooldowns[velide_id] = time.time()
            return
        self.trigger_reconciliation()

    def trigger_reconciliation(self):
        if self._rollout_paused or self._stopped or not self.config.enabled:
            return
        if self._busy:
            self._requested = self.store is not None
            return
        self._busy = True
        self.sync_started.emit()
        if self.store is None:
            worker = VelideWorker.for_snapshot(self._gateway)
            worker.signals.snapshot_retrieved.connect(self._handle_snapshot_results)
            worker.signals.error.connect(self._handle_error)
            worker.signals.finished.connect(self._snapshot_finished)
            QThreadPool.globalInstance().start(worker)
            return
        worker = RecoveryWorker(self._gateway, self.store, self.connector)
        worker.signals.done.connect(self._finished)
        worker.signals.partial.connect(self._finished)
        worker.signals.error.connect(self._handle_error)
        worker.signals.import_completed.connect(self.import_completed.emit)
        worker.signals.import_failed.connect(self.import_failed.emit)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    def _snapshot_finished(self):
        self._busy = False

    def _finished(self, count, pending_sales=0):
        self._busy = False
        # Read committed rows; no asynchronous status writes or intermediate
        # administrative states race the authoritative projection.
        try:
            self._refresh_tracking()
        except Exception as exc:
            self.logger.exception("Falha ao carregar a projeção persistida", extra={
                "user_message": "Não foi possível atualizar a lista local. Confira as entregas no Velide."})
            self.sync_error.emit(str(exc))
            return
        if pending_sales:
            self.sync_partial.emit(count, pending_sales)
        else:
            self.sync_finished.emit(count)
        if self._requested:
            self._requested = False
            self.trigger_reconciliation()

    def _handle_snapshot_results(self, snapshot_map: Dict[str, tuple]):
        """
        Step 2: Compare Snapshot Data vs Local SQLite Data.

        Args:
            snapshot_map: { "velide_id": ("STATUS", "DELIVERYMAN_ID") }
        """
        if self.store is not None:
            # A partial board, including an empty one, says nothing about outcomes.
            self.trigger_reconciliation()
            return
        updates_count = 0
        current_time = time.time()

        self.logger.debug(
            f"Snapshot recebido ({len(snapshot_map)} itens). "
            "Comparando com cache local..."
        )

        # 1. Get the "Source of Truth" from the Tracking Service
        local_active_items = self.tracking_service.get_active_cache_snapshot()
        missing = set()

        for internal_id, velide_id, local_status in local_active_items:
            pair = (internal_id, velide_id)
            # --- CHECK 1: COOLDOWN ---
            last_ws = self._websocket_cooldowns.get(velide_id)
            cooldown = self.config.cooldown_seconds

            if last_ws and (current_time - last_ws < cooldown):
                if pair in self._missing:
                    missing.add(pair)
                continue

            # An incomplete board is not proof of delivery or cancellation.
            if velide_id not in snapshot_map:
                missing.add(pair)
                if pair not in self._missing:
                    self.delivery_missing.emit(internal_id)
                continue

            # --- CHECK 3: STATUS MISMATCH ---
            # Unpack the tuple from Velide._flatten_snapshot
            remote_status_str, remote_deliveryman_id = snapshot_map[velide_id][:2]

            expected_local_enum = map_velide_status_to_local(remote_status_str)
            if pair in self._missing and expected_local_enum == local_status:
                self.delivery_reappeared.emit(internal_id, local_status)

            if expected_local_enum == DeliveryStatus.IN_PROGRESS and not remote_deliveryman_id:
                self.logger.warning("Missing courier for %s", internal_id, extra={
                    "user_message": f"Pedido {internal_id}: confira o entregador no Velide. Saída sem confirmação no Farmax."})
                continue
            if expected_local_enum == DeliveryStatus.IN_PROGRESS and remote_deliveryman_id:
                facts = snapshot_map[velide_id]
                if len(facts) > 2:
                    self.delivery_route_fact.emit(internal_id, remote_deliveryman_id, facts[2])
                elif expected_local_enum != local_status:
                    self.delivery_in_route.emit(internal_id, remote_deliveryman_id)
                # The ERP acknowledgement advances local status, not this read.
                updates_count += 1
                continue

            if expected_local_enum != local_status:
                label = {
                    DeliveryStatus.ADDED: "aguarda saída",
                    DeliveryStatus.DELIVERED: "consta como entregue",
                    DeliveryStatus.CANCELLED: "consta como cancelado",
                    DeliveryStatus.FAILED: "precisa de conferência",
                }.get(expected_local_enum, "teve a situação alterada")
                self.logger.info("Order %s: %s -> %s", internal_id, local_status.name, remote_status_str,
                                 extra={"user_message": f"Pedido {internal_id}: {label} no Velide. Atualizando a lista local."})

                # CRITICAL: We update the SERVICE, not the DB directly.
                # This updates the in-memory cache AND triggers the async SQLite write.
                self.tracking_service.update_status(
                    internal_id,
                    expected_local_enum,
                    deliveryman_id=remote_deliveryman_id,
                )

                updates_count += 1

        if missing and missing != self._missing:
            self.logger.warning(
                "Entregas ausentes da lista ativa: %d. Novas: %d, deixaram a lista de pendências: %d.",
                len(missing), len(missing - self._missing), len(self._missing - missing),
                extra={"user_message": f"Fora da lista ativa: {len(missing)}. Aguardando confirmação do Velide."},
            )
        elif self._missing and not missing:
            self.logger.info("Nenhuma entrega acompanhada continua ausente da lista ativa.")
        self._missing = missing
        self._cleanup_cooldowns(current_time)
        self.logger.debug(f"Ciclo finalizado. {updates_count} correções aplicadas.")
        self.sync_finished.emit(updates_count)

    def _cleanup_cooldowns(self, current_time):
        """Remove expired entries to save memory."""
        keys_to_remove = [
            k for k, v in self._websocket_cooldowns.items()
            # Use config value
            if (current_time - v) > self.config.cooldown_seconds
        ]
        for k in keys_to_remove:
            del self._websocket_cooldowns[k]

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
                self.logger.exception("Falha ao carregar a projeção persistida", extra={
                    "user_message": "Não foi possível atualizar a lista local. Confira as entregas no Velide."})
        write_failed = self.store is not None and getattr(self._worker, "write_failed", False)
        notice = ("Atualização do Farmax pendente. Confira a situação da entrega antes de reenviar."
                  if write_failed else "Não foi possível conferir as entregas no Velide. A lista pode estar desatualizada.")
        self.logger.error("Recuperação incompleta: %s", message, extra={"user_message": notice})
        self.sync_error.emit(message)
