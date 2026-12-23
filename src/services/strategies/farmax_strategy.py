import logging
from typing import List, Optional, Callable, Set

from PyQt5.QtCore import pyqtSlot, QThreadPool

from config import FarmaxConfig
from connectors.farmax.farmax_delivery_ingestor import FarmaxDeliveryIngestor
from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
from connectors.farmax.farmax_mapper import FarmaxMapper
from connectors.farmax.farmax_repository import FarmaxRepository
from connectors.farmax.farmax_status_tracker import FarmaxStatusTracker
from connectors.farmax.farmax_worker import FarmaxWorker
from models.delivery_table_model import DeliveryRowStatus, map_db_status_to_ui
from models.farmax_models import FarmaxDelivery
from models.velide_delivery_models import Order
from services.deliverymen_retriever_service import DeliverymenRetrieverService
from services.reconciliation_service import ReconciliationService
from services.strategies.connectable_strategy import ERPFeature, IConnectableStrategy
from services.tracking_persistence_service import TrackingPersistenceService
from api.sqlite_manager import DeliveryStatus
from api.farmax_dispatch import FarmaxDispatch
from services.velide_websockets_service import VelideWebsocketsService
from utils.log_messages import log_operation, log_sync_error


class FarmaxStrategy(IConnectableStrategy):
    """
    The High-Level Coordinator for Farmax Integration.

    Acts as a Facade pattern, delegating complex polling logic to specialized
    worker services (Ingestor for new orders, Tracker for status updates).
    """

    def __init__(
        self,
        farmax_config: FarmaxConfig,
        farmax_repository: FarmaxRepository,
        persistence_service: TrackingPersistenceService,
        websockets_service: VelideWebsocketsService,
        reconciliation_service: ReconciliationService,
        deliverymen_retriever: DeliverymenRetrieverService,
    ):
        super().__init__()
        self._logger = logging.getLogger(__name__)
        self._config = farmax_config
        self._repository = farmax_repository
        self._persistence = persistence_service
        self._websockets = websockets_service
        self._reconciliation = reconciliation_service
        self._deliverymen_retriever = deliverymen_retriever
        self._thread_pool = None  # Initialized by globalInstance usually, or in workers
        self._listening = False
        self._scope_verified = False
        self._source_ready = False
        self._rollout_paused = False
        self._restoring = False

        # --- Initialize Sub-Services ---

        # 1. Ingestor: Handles finding NEW deliveries
        self._ingestor = FarmaxDeliveryIngestor(
            repository=self._repository, persistence=self._persistence
        )

        # 2. Status Tracker: Handles finding CANCELLATIONS
        # (Assumed to be refactored similarly to Ingestor)
        self._status_tracker = FarmaxStatusTracker(
            repository=self._repository, persistence=self._persistence
        )

        # 3. Updater: Handles WRITING updates to Farmax
        store = self._persistence.recovery_store
        if self._persistence.journal:
            journal = self._persistence.journal.journal
            journal.diagnostics = farmax_config.dispatch_diagnostics
            journal.farmax_dispatch = FarmaxDispatch(journal, farmax_repository)
            if store:
                store.farmax_dispatch = journal.farmax_dispatch
        self._updater = FarmaxDeliveryUpdater(
            repository=self._repository,
            deliverymen_retriever=self._deliverymen_retriever,
            db_path=store.path if store else None,
            journal=self._persistence.journal,
            source_timezone=farmax_config.timezone,
        )
        # --- Wire Signals ---
        self._connect_signals()
        # Durable obligations must resume even when login or roster loading is
        # unavailable. The service defers work until the Qt event loop runs.
        if store:
            self._reconciliation.connector = self._updater
            self._reconciliation.start_service()

    @property
    def capabilities(self) -> Set[ERPFeature]:
        # Only list the enabled features here
        return {
            ERPFeature.REQUIRES_INITIAL_CONFIG,
            ERPFeature.DASHBOARD_FOOTER
        }

    def _connect_signals(self):
        """Connects internal service signals to the public Strategy signals."""

        # When Ingestor finds new orders -> Emit to System
        self._ingestor.orders_received.connect(self._on_orders_received)
        self._ingestor.error_occurred.connect(self._on_service_error)

        # When Tracker finds cancellations -> Emit to System
        if self._persistence.journal:
            self._status_tracker.cancellation_progress.connect(self._source_progress)
        else:
            self._status_tracker.order_cancelled.connect(self.order_cancelled.emit)
        self._status_tracker.error_occurred.connect(self._on_service_error)
        self._status_tracker.review_required.connect(self._source_review)
        # A normal-looking later snapshot cannot prove that a removed/recreated
        # order is the same episode. Review holds are deliberately latched.

        # Listen for when the SQLite DB is fully loaded
        self._persistence.hydrated.connect(self._on_persistence_hydrated)
        self._updater.update_failed.connect(
            lambda internal_id, operation, error: self.synchronization_failed.emit(internal_id, error)
        )
        self._updater.update_success.connect(self._on_erp_acknowledged)
        self._updater.projection_changed.connect(self._refresh_projection)
        if hasattr(self._reconciliation, "order_state"):
            self._reconciliation.order_state.connect(self._persistence.observe_native_state)
            self._reconciliation.order_state.connect(lambda _: self._updater._pump())

    def _on_persistence_hydrated(self):
        """
        Triggered when TrackingPersistenceService finishes loading from SQLite.
        We must fetch the details of these deliveries to show them in the UI.
        """
        if self._rollout_paused or not self._listening:
            return
        self._ingestor.start()
        self._status_tracker.start()
        if self._scope_verified:
            self._updater.start()

        # Get IDs of everything currently being tracked/monitored
        tracked_ids = self._persistence.get_tracked_ids()
        if self._persistence.recovery_store:
            tracked_ids.extend(self._persistence.history_display_ids())

        if not tracked_ids:
            self._start_remote_services()
            return
        self._restore_details(tracked_ids, startup=True)

    def restore_history_rows(self, missing):
        # An archived order can acquire a new outstanding return after startup.
        if self._listening and not self._rollout_paused and not self._restoring:
            self._restore_details(missing, startup=False)

    def _restore_details(self, tracked_ids, *, startup):
        self._logger.debug(f"Restaurando {len(tracked_ids)} entregas para a UI...")

        # 2. Reuse your existing Worker logic to fetch details from Farmax
        # We use the same worker as the Ingestor, but connect to a different slot
        worker = FarmaxWorker(
            self._repository, "fetch_deliveries_by_id", cd_vendas=tuple(tracked_ids), pending_only=False
        )

        worker.signals.success.connect(self._on_restoration_details_fetched)
        worker.signals.error.connect(
            lambda err: self._logger.error(
                f"Erro ao restaurar entregas: {err}",
                extra={"user_message": "Não foi possível carregar as entregas anteriores do Farmax."},
            )
        )
        self._restoring = True
        worker.signals.finished.connect(self._restoration_finished)
        if startup:
            worker.signals.finished.connect(self._start_remote_services)

        # Use the strategy's thread pool (or global)
        QThreadPool.globalInstance().start(worker)

    def _restoration_finished(self):
        self._restoring = False

    def _on_restoration_details_fetched(self, deliveries: List["FarmaxDelivery"]):
        """
        Callback when ERP returns details for the ID list.
        Convert them to Orders and emit order_restored.
        """
        for delivery in deliveries:
            # An unmapped journal receipt is PENDING in the tracking cache only
            # to prevent rediscovery. Its saved outcome can be a rejection.
            if self._persistence.restored_by_dispatcher(delivery.sale_id):
                continue
            # Convert raw ERP data to the Normalized Order Model
            # TODO: Checks if validation was succesful
            order = FarmaxMapper.to_order(delivery)

            # Get external ID
            external_id = self._persistence.get_external_id(order.internal_id)

            # Get the PERSISTED status
            current_db_status = self._persistence.get_current_status(order.internal_id)

            if current_db_status:
                order.ui_status_hint = map_db_status_to_ui(current_db_status)
            else:
                # If persistence doesn't have it (weird edge case), 
                # default to Acknowledge
                order.ui_status_hint = None

            self.order_restored.emit(order, external_id)

    # --- Public Interface Implementation (IConnectableStrategy) ---

    def start_listening(self):
        """Starts the polling services."""
        if self._rollout_paused or self._listening:
            return
        self._logger.debug("Iniciando o rastreamento Farmax...")

        self._listening = True
        # Ensure persistence is ready before starting workers
        try:
            self._persistence.initialize()
        except Exception:
            self._listening = False
            raise

    def _start_remote_services(self):
        if self._rollout_paused or not self._listening:
            return
        self._source_ready = True
        ownership = self._persistence.journal.journal.__dict__.get("ownership") if self._persistence.journal else None
        if ownership and not self._scope_verified:
            return
        if self._listening:
            self._reconciliation.start_service()
            self._websockets.start_service()

    def on_scope_verified(self):
        self._scope_verified = True
        if self._listening and not self._rollout_paused:
            self._updater.start()
            if self._source_ready:
                self._start_remote_services()

    def on_scope_invalidated(self):
        self._scope_verified = False
        self._updater.stop()
        ownership = self._persistence.journal.journal.__dict__.get("ownership") if self._persistence.journal else None
        if ownership:
            if hasattr(self._reconciliation, "stop_service"):
                self._reconciliation.stop_service()
            else:
                self._reconciliation.timer.stop()
            self._websockets.stop_service()

    def _source_review(self, internal_id, message, evidence):
        # Incomplete source polls are retried. Partial-item changes must never
        # create a permanent hold on an otherwise active delivery.
        self._logger.debug("Pedido %s: %s", internal_id, message)

    def _source_progress(self, internal_id, progress):
        def committed(result):
            if not self._listening:
                return
            if result.get("conflict_payload"):
                # The address rejection alone was hidden. A new cancellation
                # conflict needs review, but must never trigger a dispatch.
                order = Order.model_validate(result["conflict_payload"])
                order.ui_status_hint = DeliveryRowStatus.CANCEL_REVIEW
                self.order_restored.emit(order, result["external_id"])
            elif result.get("request_cancel"):
                self.cancellation_committed.emit(internal_id, result)
            elif result.get("refresh_dispatch"):
                self._refresh_projection(internal_id)
        self._persistence.journal.submit("record_farmax_progress", internal_id, progress,
            success=committed, failure=lambda error: log_sync_error(self._logger, error, internal_id))

    def stop_listening(self):
        """Stops all polling services."""
        self._logger.info("Parando o rastreamento Farmax...", extra={"diagnostic_only": True})
        self._listening = False
        self._ingestor.stop()
        self._status_tracker.stop()
        self._updater.stop()
        self._reconciliation.timer.stop()
        if hasattr(self._reconciliation, "stop_service"):
            self._reconciliation.stop_service()
        self._websockets.stop_service()

    def pause_for_rollout(self):
        self._resume_listening = self._listening
        self._rollout_paused = True
        self._listening = False
        self._ingestor.stop()
        self._status_tracker.stop()
        # The updater remains alive to finish and acknowledge durable ERP work.
        # GraphQuiescence stops its timer only after all producers are drained.

    def resume_after_rollout(self):
        self._rollout_paused = False
        if self._resume_listening:
            self.start_listening()

    def fetch_deliverymen(self, success: Callable, error: Callable) -> None:
        """
        Fetches deliverymen using the standard Worker pattern.
        This is a simple 'one-shot' action, so it doesn't need 
        a dedicated service class.
        """
        # We access the global thread pool here for ad-hoc tasks
        if self._rollout_paused:
            return
        pool = QThreadPool.globalInstance()

        worker = FarmaxWorker.for_fetch_deliverymen(self._repository)
        worker.signals.success.connect(success)
        worker.signals.error.connect(error)
        pool.start(worker)

    def on_delivery_added(self, internal_id: str, external_id: str):
        """Callback: Velide API accepted the order."""
        if not self._persistence.recovery_store and self._persistence.is_archived(internal_id):
            return
        if not self._persistence.journal and not self._persistence.is_tracked(internal_id):
            self._logger.warning(
                f"Pedido {internal_id} adicionado ao Velide, "
                "mas não encontrado no rastreamento local.",
                extra={"user_message": f"Pedido {internal_id}: entrega localizada no Velide. Confira a lista local."}
            )
            return

        self._logger.debug(
            f"Integração confirmada: Farmax {internal_id} <-> Velide {external_id}"
        )

        self._persistence.register_new_delivery(
            internal_id=internal_id,
            external_id=external_id,
            status=DeliveryStatus.ADDED,
        )

    def on_delivery_failed(self, internal_id: Optional[float]):
        """Callback: Velide API rejected the order."""
        if internal_id:
            self._logger.warning(
                f"Falha na integração para o ID {internal_id}. Liberando reserva.",
                extra={"user_message": f"Pedido {internal_id}: envio não confirmado. Confira no Velide antes de reenviar."}
            )
            self._persistence.release_reservation(internal_id)

    def on_delivery_deleted_on_velide(self, order: Order):
        if self._persistence.journal:
            self._persistence.journal.submit("cancelled", order.internal_id,
                success=lambda _: self._persistence.mark_as_cancelled(order.internal_id))
        else:
            self._persistence.mark_as_cancelled(order.internal_id)
        # TODO: Add a property on the order to allow checking if
        # the cancellation was requested internally or not.
        self._logger.info(f"Uma entrega ({order.internal_id}) foi deletada no Velide.")

    def on_cancellation_acknowledged(self, internal_id: str):
        self._persistence.mark_as_cancelled(internal_id)

    def on_delivery_route_started_on_velide(
        self, order: Order, deliveryman_external_id: str
    ):
        if self._persistence.recovery_store:
            self._reconciliation.trigger_reconciliation()
            return
        self._updater.mark_as_in_route(order, deliveryman_external_id)

    def on_delivery_route_ended_on_velide(self, order):
        if self._persistence.recovery_store:
            self._reconciliation.trigger_reconciliation()
            return
        self._logger.info(f"Pedido ({order.internal_id}) foi entregue no Velide.")
        self._updater.mark_as_done(order)

    def _refresh_projection(self, internal_id):
        import json
        from models.delivery_table_model import projection_details, sync_row_status

        def publish(row):
            if not row or not self._listening:
                return
            if row["remote_state"] and hasattr(self._reconciliation, "_publish"):
                self._reconciliation._publish([json.loads(row["remote_state"])], [row])
            elif row["payload"]:
                order = Order.model_validate(json.loads(row["payload"]))
                order.ui_status_hint = sync_row_status(row)
                order.sync_details = projection_details(row)
                self.order_restored.emit(order, row["external_id"])
        self._persistence.journal.submit("get_order", internal_id, success=publish)

    def _on_erp_acknowledged(self, internal_id, operation):
        if hasattr(self._reconciliation, "_publish") and self._persistence.journal:
            def publish(row):
                if row and row["remote_state"] and self._listening:
                    import json
                    self._reconciliation._publish([json.loads(row["remote_state"])], [row])
            self._persistence.journal.submit("get_order", internal_id, success=publish)
            return
        if operation == "DONE":
            self._persistence.mark_as_finished(internal_id)
            log_operation(self._logger, "route_completed", internal_id)
        elif operation == "IN_ROUTE":
            self._persistence.update_status(internal_id, DeliveryStatus.IN_PROGRESS)
            log_operation(self._logger, "route_started", internal_id)
        if self._persistence.journal:
            self._refresh_projection(internal_id)

    # --- Internal Slots ---

    @pyqtSlot(list)
    def _on_orders_received(self, orders: List[Order]):
        """Relays list of orders from Ingestor to the main system one by one."""
        for order in orders:
            self.order_normalized.emit(order)

    @pyqtSlot(str)
    def _on_service_error(self, message: str):
        """Keep the diagnostic relay without repeating a task's own alert."""
        already_reported = self.sender() is self._status_tracker or message.startswith(
            FarmaxDeliveryIngestor.POLL_ERROR_PREFIX
        )
        # Order-specific notices may arrive only via error_occurred.
        notice = message if message.startswith(("Pedido ", "Farmax: ")) else None
        self._logger.error(
            f"Erro no rastreamento: {message}",
            extra={"diagnostic_only": already_reported, "user_message": notice},
        )
