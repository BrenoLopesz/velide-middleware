import logging
from typing import Optional
from PyQt5.QtCore import QObject, pyqtSignal, QThreadPool

from config import ApiConfig, TargetSystem
from models.delivery_table_model import DeliveryRowStatus, sync_row_status
from api.velide_gateway import freeze_gateway
from repositories.deliveries_repository import DeliveryRepository
from services.deliveries_dispatcher import DeliveryDispatcher
from services.durable_delivery_dispatcher import DurableDeliveryDispatcher
from services.strategies.connectable_strategy import IConnectableStrategy
from models.velide_delivery_models import Order
from api.velide_gateway import VelideGateway
from connectors.farmax.identity import normalize_farmax_id
from utils.log_messages import log_operation, log_sync_error


class DeliveriesService(QObject):
    delivery_acknowledged = pyqtSignal(str, Order)
    delivery_update = pyqtSignal(str, DeliveryRowStatus)
    delivery_removed = pyqtSignal(str)
    delivery_failed = pyqtSignal(str, str)  # Order ID, error message
    listening_started = pyqtSignal()

    def __init__(
        self,
        gateway: VelideGateway,
        api_config: ApiConfig,
        target_system: TargetSystem,
        delivery_repository: DeliveryRepository,
        journal=None,
    ):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self._gateway = gateway

        # 1. DEPENDENCY INJECTION / COMPOSITION
        self._repository = delivery_repository
        self._journal = journal
        self._dispatcher = DurableDeliveryDispatcher(gateway, journal) if journal else DeliveryDispatcher(
            gateway,
            QThreadPool.globalInstance()
        )
        if journal and api_config.native:
            self._dispatcher._requires_recovery = True
            self._dispatcher._recovery_ready = False

        # 2. CONFIGURATION
        self._api_config = api_config
        self._target_system = target_system
        self._active_strategy: Optional[IConnectableStrategy] = None
        self._cancellation_intents = set()
        self._cancel_progress = {}
        self._native_notices = {}
        self._listening = False
        self._rollout_paused = False
        self._recovery = None

        # 3. CONNECT INTERNAL DISPATCHER SIGNALS
        # This bridges the gap between the Worker -> Dispatcher -> Service
        self._dispatcher.delivery_success.connect(self._on_add_delivery_request_success)
        self._dispatcher.deletion_success.connect(self._on_deletion_request_success)
        self._dispatcher.task_failed.connect(self._dispatch_failure if journal else self._on_delivery_request_failure)
        if journal:
            self._dispatcher.cancellation_progress.connect(self._show_cancellation)
            self._dispatcher.order_restored.connect(self._on_order_restored)
            self._dispatcher.address_rejected.connect(self._on_address_rejected)
            self._dispatcher.import_accepted.connect(self._on_import_accepted)
            self._dispatcher.scope_ready.connect(self._scope_ready)
            self._dispatcher.scope_invalidated.connect(self._scope_invalidated)

    def set_recovery_service(self, reconciliation):
        """Native builder hookup, BEFORE start_listening (including CDS).

        Scope validation starts recovery; its durable final page opens intake.
        An unbound native service deliberately fails closed.
        """
        if self._recovery is not None:
            if self._recovery is reconciliation:
                return
            raise ValueError("Native recovery service is already bound")
        self._recovery = reconciliation
        reconciliation.recovery_ready.connect(self._recovery_completed)

    def _scope_ready(self):
        if self._rollout_paused:
            return
        if self._api_config.native:
            if self._recovery:
                self._recovery.ensure_recovered()
            return
        if self._active_strategy:
            self._active_strategy.on_scope_verified()

    def _scope_invalidated(self):
        if self._active_strategy:
            self._active_strategy.on_scope_invalidated()
            if self._api_config.native:
                self._active_strategy.stop_listening()
        if self._recovery:
            self._recovery.stop_service()

    def _recovery_completed(self):
        if (self._rollout_paused or not self._listening
                or not self._dispatcher._authorized
                or self._dispatcher._authorized_epoch != self._gateway.generation):
            return
        self._dispatcher._recovery_ready = True
        self._active_strategy.on_scope_verified()
        # Farmax hydrates again, now including recovered remote identities.
        self._active_strategy.start_listening()
        self._dispatcher._pump()

    def get_order(self, order_id: str) -> Optional[Order]:
        """Facade for the repository."""
        return self._repository.get_by_internal(order_id)

    # =========================================================================
    # STRATEGY CONNECTION (Input from ERP)
    # =========================================================================

    def set_strategy(self, strategy: IConnectableStrategy):
        """Sets the active delivery source strategy."""
        if self._active_strategy:
            self._active_strategy.stop_listening()  # Stop the old one

        self._active_strategy = strategy

        # Connect Strategy Signals
        self._active_strategy.order_normalized.connect(self._on_order_normalized)
        self._active_strategy.order_cancelled.connect(self._on_internal_order_cancelled)
        if self._journal:
            self._active_strategy.cancellation_committed.connect(self._dispatcher.resume_cancellation)
        self._active_strategy.order_restored.connect(self._on_order_restored)
        self._active_strategy.synchronization_failed.connect(self._on_delivery_request_failure)

    def start_listening(self):
        if self._rollout_paused or self._listening:
            return
        if self._active_strategy is None:
            self.logger.critical(
                "Nenhum sistema conectado! Entregas não serão processadas."
            )
            return
        self._listening = True
        try:
            if not self._api_config.native:
                self._active_strategy.start_listening()
            if self._journal:
                self._dispatcher.start()
        except Exception:
            self._listening = False
            raise
        self.listening_started.emit()

    # =========================================================================
    # CORE EVENT HANDLERS (Refactored Logic)
    # =========================================================================

    def _on_address_rejected(self, internal_id: str):
        # Retire only the live row. Tracking still reserves the sale and
        # observes Farmax, and the journal retains the original refusal.
        if self.get_order(internal_id) is not None:
            self._repository.remove(internal_id)
            self.delivery_removed.emit(internal_id)

    def _on_order_restored(self, restored_order: Order, external_id: Optional[str]):
        """
        Handles orders recovered from persistence (Startup).
        Logic: Update Memory + Update UI. Do NOT send to API.
        """
        # Sanitize ID before anything else
        self._sanitize_order_id(restored_order)
        restored_order.display_timezone = self._api_config.native.timezone if self._api_config.native else self._api_config.source_timezone

        internal_id = restored_order.internal_id
        already_visible = self._repository.get_by_internal(internal_id) is not None

        # 1. Update Repository
        self._repository.add(restored_order)
        # If the restored order has an external ID, ensure we link it immediately
        if external_id is not None:
            self._repository.link_ids(internal_id, external_id)

        # 2. Acknowledge to UI
        if not already_visible:
            self.delivery_acknowledged.emit(internal_id, restored_order)

        # Use actual status
        order_status = restored_order.ui_status_hint
        if not isinstance(order_status, DeliveryRowStatus):
            order_status = DeliveryRowStatus.ADDED if external_id else DeliveryRowStatus.ACKNOWLEDGE

        self.delivery_update.emit(internal_id, order_status)

        self.logger.debug(f"Pedido {internal_id} restaurado na interface visual.")

    def _on_order_normalized(self, normalized_order: Order):
        """
        Handles NEW orders coming from the ERP.
        Logic: Update Memory + Update UI + Send to API (via Dispatcher).
        """
        # Sanitize ID before anything else
        self._sanitize_order_id(normalized_order)
        normalized_order.display_timezone = self._api_config.native.timezone if self._api_config.native else self._api_config.source_timezone

        internal_id = normalized_order.internal_id
        already_visible = self._repository.get_by_internal(internal_id) is not None

        # 1. Update Repository
        self._repository.add(normalized_order)

        # 2. Acknowledge to UI
        if not already_visible:
            self.delivery_acknowledged.emit(internal_id, normalized_order)

        if not self._journal and not self._gateway.is_ready():
            self.logger.error(
                "Não é possível enviar entrega antes de " \
                "efetuar autenticação! Aguardando..."
            )
            self.delivery_update.emit(
                internal_id, DeliveryRowStatus.ERROR
            )  # May create a custom status later
            return

        # 3. Send to API (Replaces old _send_delivery_to_api)
        try:
            self.delivery_update.emit(internal_id, DeliveryRowStatus.ACKNOWLEDGE if self._journal else DeliveryRowStatus.SENDING)
            self._dispatcher.queue_add(internal_id, normalized_order)
        except Exception:
            self.logger.exception(
                f"Falha inesperada ao adicionar pedido {internal_id} à fila."
            )
            self.delivery_update.emit(internal_id, DeliveryRowStatus.ERROR)

    def _show_cancellation(self, internal_id, status):
        from models.delivery_table_model import STATUS_DETAILS
        if self._cancel_progress.get(internal_id) != status:
            self._cancel_progress[internal_id] = status
            message = f"Pedido {internal_id}: {STATUS_DETAILS[status]}"
            self.logger.info(message, extra={"user_message": message})
        if self.get_order(internal_id):
            self.delivery_update.emit(internal_id, status)

    def _on_internal_order_cancelled(
        self, internal_id: str, external_id: Optional[str]
    ):
        """
        Handles cancellation requests.
        Logic: Check Queue (Optimization) -> OR -> Send Delete Task.
        """
        if self._target_system == TargetSystem.FARMAX:
            internal_id = normalize_farmax_id(internal_id)
        if self._journal:
            if internal_id not in self._cancellation_intents:
                self._cancellation_intents.add(internal_id)
            self._dispatcher.request_cancel(internal_id, external_id)
            return
        self._cancellation_intents.add(internal_id)
        self.logger.debug(
            "Solicitação de cancelamento recebida. "
            f"Interno: {internal_id}, Externo: {external_id}"
        )

        # 1. OPTIMIZATION: Check if it's pending in the Dispatcher
        # We delegate the queue check to the Dispatcher.
        was_pending = self._dispatcher.cancel_pending_add(internal_id)

        if was_pending:
            self._show_cancellation(internal_id, DeliveryRowStatus.WITHDRAWN)
            # We won't care about this order anymore. We can cleanup from memory.
            self._repository.remove(internal_id)
            self._acknowledge_cancellation(internal_id)
            return

        # 2. If not pending, we must delete via API if we have an External ID
        if external_id:
            # Replaces old _send_cancellation_to_api
            self._dispatcher.queue_delete(internal_id, external_id)
            self.delivery_update.emit(internal_id, DeliveryRowStatus.DELETING)
        else:
            self._show_cancellation(internal_id, DeliveryRowStatus.DELETING)
            # A missing mapping can mean a submission is still in flight.

    # =========================================================================
    # RECONCILIATION CALLBACKS
    # =========================================================================

    def on_reconciliation_detects_route_start(
        self, internal_id: str, deliveryman_external_id: str
    ):
        order = self.get_order(internal_id)
        if not order:
            self.logger.warning(
                "Uma rota foi iniciada no Velide, mas não " \
                "está sendo gerenciada pela integração."
            )
            return

        self.on_delivery_route_started_in_velide(order, deliveryman_external_id)

    def on_reconciliation_misses_delivery(self, internal_id: str):
        if self.get_order(internal_id):
            self.delivery_update.emit(internal_id, DeliveryRowStatus.MISSING)

    def on_reconciliation_reappearance(self, internal_id, local_status):
        from models.delivery_table_model import map_db_status_to_ui

        def show(row):
            if self.get_order(internal_id):
                status = (sync_row_status(row) if row and (row["projection_outcome"] or row["source_review"])
                          else map_db_status_to_ui(local_status))
                self.delivery_update.emit(internal_id, status)
        if self._journal:
            self._journal.submit("get_order", internal_id, success=show)
        else:
            show(None)

    def on_reconciliation_route_fact(self, internal_id, courier_id, facts):
        order = self.get_order(internal_id)
        if order:
            order.effect_context = facts
            self.on_delivery_route_started_in_velide(order, courier_id)

    def on_native_state(self, state):
        internal_id = state["externalOrderId"]
        if state.get("_address_case"):
            self._on_address_rejected(internal_id)
            return
        if not (state.get("_sync_review") or state.get("error") or state.get("code") == "UNRESOLVED_HISTORY"
                or state.get("_sync_status") == DeliveryRowStatus.REVIEW):
            self._native_notices.pop(internal_id, None)
        if state.get("cancellation") == "SUPERSEDED" or (
                state.get("deliveryId") and not state.get("deleted")
                and state.get("deliveryStatus") in ("PENDING", "IN_TRANSIT", "COMPLETED")
                and state.get("cancellation") == "NONE"):
            self._cancellation_intents.discard(internal_id)
            self._cancel_progress.pop(internal_id, None)
        if state.get("_sync_review"):
            self._native_failure(state, state["_sync_review"].get("message") or "Source review is required")
            return
        if state.get("found") and state.get("_sync_status") == DeliveryRowStatus.REVIEW:
            self._native_failure(state, state.get("error") or "Confira o histórico da entrega no Velide.")
            return
        if state.get("retainedOutcome") in ("COMPLETED", "CANCELLED"):
            if self.get_order(internal_id):
                status = DeliveryRowStatus.DELIVERED if state["retainedOutcome"] == "COMPLETED" else DeliveryRowStatus.CANCELLED
                self.delivery_update.emit(internal_id, status)
            return
        if not state.get("error") and not self.get_order(internal_id) and (state.get("deliveryStatus") in ("CANCELLED", "COMPLETED") or state.get("cancellation") == "ACKNOWLEDGED"):
            return
        if not state["found"]:
            self.on_reconciliation_misses_delivery(internal_id)
            return
        if state.get("_sync_status") in (DeliveryRowStatus.DELETING, DeliveryRowStatus.ROUTE_WAIT,
                                         DeliveryRowStatus.CANCEL_REVIEW):
            self._show_cancellation(internal_id, state["_sync_status"])
            return
        if (self._target_system == TargetSystem.CDS and state.get("deliveryId")
                and state.get("_sync_status") in (DeliveryRowStatus.ADDED, DeliveryRowStatus.IN_PROGRESS,
                                                  DeliveryRowStatus.DELIVERED)):
            # Terminal rows skip order_restored. Clear any previous review
            # guidance and publish the committed result without an ADD callback.
            order = self.get_order(internal_id)
            if order:
                self._repository.link_ids(internal_id, state["deliveryId"])
                order.ui_status_hint = state["_sync_status"]
                order.sync_details = None
                self.delivery_update.emit(internal_id, state["_sync_status"])
            return
        if state.get("_sync_status") in (DeliveryRowStatus.LINK_COURIER, DeliveryRowStatus.CHECKOUT,
                                         DeliveryRowStatus.CHECK_PRESALE, DeliveryRowStatus.WRITE_PENDING,
                                         DeliveryRowStatus.INDETERMINATE, DeliveryRowStatus.RECONCILED_COMPLETED):
            if state.get("deliveryId"):
                self._repository.link_ids(internal_id, state["deliveryId"])
            self.delivery_update.emit(internal_id, state["_sync_status"])
            return
        if state.get("_projection_outcome") in ("PARTIAL", "UNSUPPORTED", "RETURN_PRESERVED"):
            if state.get("deliveryId"):
                self._repository.link_ids(internal_id, state["deliveryId"])
            self.delivery_update.emit(internal_id, DeliveryRowStatus[state["_projection_outcome"]])
            return
        if state.get("deliveryId"):
            self._on_add_delivery_request_success(internal_id, state["deliveryId"])
        if state.get("deliveryStatus") == "CANCELLED" or state["deleted"] or (state["cancellation"] == "ACKNOWLEDGED" and not state.get("deliveryId")):
            self._on_deletion_request_success(internal_id, state.get("deliveryId") or "")
        elif state.get("error") or state.get("code") == "UNRESOLVED_HISTORY":
            self._native_failure(state, state.get("error") or state["code"])
        elif state.get("deliveryStatus") == "IN_TRANSIT":
            self.delivery_update.emit(internal_id, DeliveryRowStatus.IN_PROGRESS)
        elif state.get("deliveryStatus") == "COMPLETED":
            self.delivery_update.emit(internal_id, DeliveryRowStatus.DELIVERED)
        elif not state.get("deliveryId"):
            self.delivery_update.emit(internal_id, DeliveryRowStatus.PROCESSING)

    def _native_failure(self, state, message):
        # Reconciliation can return the same rejection at newer snapshot
        # revisions. Keep projecting the status, but notify once per failure.
        key = state["externalOrderId"]
        notice = (state.get("jobId"), state.get("code"), message)
        if self._native_notices.get(key) != notice:
            self._native_notices[key] = notice
            order = self.get_order(key)
            if self._target_system == TargetSystem.CDS and order and order.sync_details:
                self.logger.warning("CDS %s: %s", key, message, extra={"user_message": order.sync_details})
            else:
                log_sync_error(self.logger, message, key)
            self.delivery_failed.emit(key, message)
        if self.get_order(key):
            self.delivery_update.emit(key, state.get("_sync_status", DeliveryRowStatus.REVIEW))

    def _dispatch_failure(self, internal_id, error):
        if not internal_id or not self.get_order(internal_id):
            self._on_delivery_request_failure(internal_id, error)
            return
        from models.delivery_table_model import STATUS_DETAILS, projection_details
        ticket = self._dispatcher._ticket()

        def committed(row):
            if not self._dispatcher._current(ticket):
                return
            if not row:
                self._on_delivery_request_failure(internal_id, error)
                return
            status = sync_row_status(row)
            order = self.get_order(internal_id)
            if not order:
                return
            if not row.get("last_error") and not row.get("source_review"):
                return
            order.sync_details = projection_details(row)
            message = STATUS_DETAILS.get(status, "Confira a situação no Velide.")
            if internal_id.startswith("cds-"):
                message = "CDS: " + message
            else:
                message = f"Pedido {internal_id}: {message}"
            self.logger.warning("Dispatch %s: %s", internal_id, error, extra={"user_message": message})
            if self._journal.journal.diagnostics:
                from utils.sync_timing import timing
                timing("dispatch.presentation", sale=internal_id, attempt=row["attempts"])
            self.delivery_failed.emit(internal_id, error)
            self.delivery_update.emit(internal_id, status)

        self._journal.submit("get_order", internal_id, success=committed,
                             failure=lambda reason: self._on_delivery_request_failure(internal_id, reason))

    def stop_listening(self):
        self._listening = False
        self._native_notices.clear()
        if self._journal:
            self._dispatcher.stop()
        if self._active_strategy:
            self._active_strategy.stop_listening()
        if hasattr(self._gateway, "invalidate_session"):
            self._gateway.invalidate_session()

    def pause_for_rollout(self):
        self._rollout_paused = True
        self._dispatcher.pause_for_rollout()

    def resume_after_rollout(self):
        self._rollout_paused = False
        self._dispatcher.resume_after_rollout()
        if self._journal and self._listening and self._dispatcher._authorized:
            self._scope_ready()

    @property
    def supports_native_retry(self):
        return self._api_config.native is not None

    @property
    def supports_retry(self):
        return self._journal is not None

    def retry_native_order(self, internal_id):
        if self._rollout_paused or not self._journal or not self._dispatcher._recovery_ready:
            return
        from workers.native_api_worker import NativeApiWorker
        ticket = self._dispatcher._ticket()
        gateway = freeze_gateway(self._gateway)
        def prepared(row):
            if not self._dispatcher._current(ticket):
                return
            log_operation(self.logger, "retry_scheduled", internal_id)
            self._native_notices.pop(internal_id, None)
            if row["retry_operation"] != "JOB":
                self._dispatcher._pump()
                return
            worker = NativeApiWorker(gateway, "retry_order", internal_id,
                preflight=lambda: self._dispatcher._current(ticket) and self._journal.journal.retry_is_current(internal_id,row["job_id"],row["effect_generation"]))
            self._dispatcher.mutation_changed.emit(internal_id)
            def committed(result):
                if self._dispatcher._current(ticket):
                    self._dispatcher.mutation_changed.emit(internal_id)
                    self._on_import_accepted(internal_id, result["jobId"])
            worker.signals.result.connect(lambda result: self._journal.submit("accepted_job", internal_id, result["jobId"],
                success=lambda _: committed(result)))
            worker.signals.failed.connect(lambda error: self._on_delivery_request_failure(internal_id, error["message"]) if self._dispatcher._current(ticket) else None)
            QThreadPool.globalInstance().start(worker)
        self._journal.submit("retry_work", internal_id, True, success=prepared,
                             failure=lambda error: self._on_delivery_request_failure(internal_id, error))

    def _on_import_accepted(self, internal_id, job_id):
        if not self._journal:
            return
        ticket = self._dispatcher._ticket()
        self._journal.submit("get_order", internal_id,
            success=lambda row: self.delivery_update.emit(internal_id,sync_row_status(row)) if row and self._dispatcher._current(ticket) else None)

    # =========================================================================
    # DISPATCHER CALLBACKS (Results from API)
    # =========================================================================

    def _on_add_delivery_request_success(self, internal_id: str, external_id: str):
        """Called when Dispatcher successfully POSTs to Velide."""

        # Validate the durable mapping before exposing the identity to WebSockets.
        # Rejections must be reported here, rather than escaping this Qt slot.
        try:
            if self._active_strategy and hasattr(
                self._active_strategy, "on_delivery_added"
            ):
                self._active_strategy.on_delivery_added(internal_id, external_id)
            self._repository.link_ids(internal_id, external_id)
        except Exception as exc:
            self.logger.exception("Falha ao confirmar a identidade da entrega %s.", internal_id)
            self._on_delivery_request_failure(internal_id, str(exc))
            return

        # 3. Update UI
        self.delivery_update.emit(internal_id, DeliveryRowStatus.ADDED)
        if internal_id in self._cancellation_intents:
            self._dispatcher.queue_delete(internal_id, external_id)
            self.delivery_update.emit(internal_id, DeliveryRowStatus.DELETING)

    def _on_deletion_request_success(self, internal_id: str, external_id: str):
        """Called when Dispatcher successfully DELETEs from Velide."""
        if self._journal:
            session = freeze_gateway(self._gateway)
            self._journal.submit("get_order", internal_id,
                success=lambda row: self._apply_deletion_outcome(internal_id,external_id,row) if session.is_current() else None)
            return
        self._apply_deletion_outcome(internal_id,external_id,None)

    def _apply_deletion_outcome(self, internal_id, external_id, row):
        if row and self._api_config.native and row.get("cancellation") != "ACKNOWLEDGED":
            # The server may already have restored this order while an earlier
            # acknowledgement was queued for presentation.
            return
        if row and row.get("source_review"):
            import json
            self._on_delivery_request_failure(internal_id,json.loads(row["source_review"]).get("message") or "Source review is required")
            return
        status = sync_row_status(row) if row else DeliveryRowStatus.CANCELLED
        if status in (DeliveryRowStatus.WITHDRAWN, DeliveryRowStatus.REMOVED):
            self._show_cancellation(internal_id, status)
        else:
            message = f"Pedido {internal_id}: cancelamento confirmado no Velide."
            self.logger.info(message, extra={"user_message": message})
            if self.get_order(internal_id):
                self.delivery_update.emit(internal_id, DeliveryRowStatus.CANCELLED)
        self._repository.remove(internal_id)
        self._acknowledge_cancellation(internal_id)

    def _acknowledge_cancellation(self, internal_id):
        self._cancel_progress.pop(internal_id, None)
        self._cancellation_intents.discard(internal_id)
        if self._active_strategy:
            self._active_strategy.on_cancellation_acknowledged(internal_id)

    def _on_delivery_request_failure(self, internal_id: str, error_msg: str):
        """Called when Dispatcher encounters an error."""
        if self._target_system == TargetSystem.CDS and internal_id:
            from utils.cds_messages import reference
            order = self.get_order(internal_id)
            label = reference(getattr(order, "_cds_source_file", None), getattr(order, "created_at", None))
            message = (order.sync_details if getattr(order, "_cds_hold", False) else
                       f"Não reenvie. {label}: confira a entrega no Velide.")
            self.logger.warning("CDS %s: %s", internal_id, error_msg, extra={"user_message": message})
        else:
            log_sync_error(self.logger, error_msg, internal_id)
        self.delivery_failed.emit(internal_id, error_msg)
        # Scope/storage errors and mapping-only restorations have no UI row.
        if internal_id and self.get_order(internal_id):
            self.delivery_update.emit(internal_id, DeliveryRowStatus.ERROR)

    def on_delivery_deleted_in_velide(self, order: Order):
        self.logger.debug("Solicitando strategy para lidar com a entrega deletada.")
        if not self._active_strategy:
            # Likely impossible to happen, but handle it anyways
            self.logger.critical(
                "Não há nenhum software conectado! " \
                "Impossível lidar com entrega deletada."
            )
            return

        self._active_strategy.on_delivery_deleted_on_velide(order)
        self._show_cancellation(order.internal_id, DeliveryRowStatus.REMOVED)

    def on_delivery_route_started_in_velide(
        self, order: Order, deliveryman_external_id: str 
    ):
        self.logger.debug("Solicitando strategy para lidar com a entrega em rota.")
        if not self._active_strategy:
            # Likely impossible to happen, but handle it anyways
            self.logger.critical(
                "Não há nenhum software conectado! Impossível lidar com rota iniciada."
            )
            return

        self._active_strategy.on_delivery_route_started_on_velide(
            order, deliveryman_external_id
        )
        if self._target_system != TargetSystem.FARMAX or not self._journal:
            self.delivery_update.emit(order.internal_id, DeliveryRowStatus.IN_PROGRESS)

    def on_delivery_route_ended_in_velide(self, order: Order):
        self.logger.debug("Solicitando strategy para lidar com o pedido entregue.")
        if not self._active_strategy:
            # Likely impossible to happen, but handle it anyways
            self.logger.critical(
                "Não há nenhum software conectado! " \
                "Impossível lidar com rota finalizada."
            )
            return

        self._active_strategy.on_delivery_route_ended_on_velide(order)
        if self._target_system != TargetSystem.FARMAX or not self._journal:
            self.delivery_update.emit(order.internal_id, DeliveryRowStatus.DELIVERED)

    def _sanitize_order_id(self, order: Order):
        """Numeric normalization belongs only to the Farmax connector."""
        if self._target_system == TargetSystem.FARMAX:
            order.internal_id = normalize_farmax_id(order.internal_id)
