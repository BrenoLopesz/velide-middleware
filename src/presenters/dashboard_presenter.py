from __future__ import annotations
from services.strategies.connectable_strategy import ERPFeature, IConnectableStrategy
from states.main_state_machine import MainStateMachine
import logging
from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import QObject
from pydantic import ValidationError
from models.delivery_table_model import (
    DeliveryRowModel,
    DeliveryRowStatus,
    DeliveryTableModel,
    map_db_status_to_ui,
    scoped_effect_status,
)
from models.velide_delivery_models import Order
from utils.connection_state import ConnectionState
from utils.tray_manager import TRAY_UNAVAILABLE
from utils.window_filter import MinimizeToTrayFilter
from visual.main_view import MainView
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models.app_context_model import Services


class DashboardPresenter(QObject):
    def __init__(
        self, view: MainView, 
        services: "Services", 
        state_machine: MainStateMachine,
        strategy: IConnectableStrategy
    ):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self._main_view = view
        self._dashboard_view = view.dashboard_screen
        self._services = services
        self._machine = state_machine
        self._strategy = strategy

        # Flag to define if `start()` was already called or not
        self._is_started = False

        self._machine.logged_in_state.entered.connect(self.on_authenticate)
        self._machine.logged_in_state.dashboard_state.entered.connect(self.start)
        self._machine.logged_in_state.exited.connect(self.stop)

        self._connect_signals()
        self._dashboard_view.deliveries_table.retry_enabled = services.deliveries.supports_retry
        self._dashboard_view.deliveries_table.retry_requested.connect(services.deliveries.retry_native_order)
        from services.deliveries_service import DeliveriesService
        from visual.screens.dashboard_screen import DashboardScreen
        from config import TargetSystem
        if (isinstance(self._dashboard_view, DashboardScreen)
                and isinstance(services.deliveries, DeliveriesService) and services.deliveries._journal
                and services.deliveries._target_system == TargetSystem.FARMAX):
            from visual.components.address_cases import AddressInbox
            self.inbox = AddressInbox(self._dashboard_view, services.deliveries, strategy._repository)

    def start(self) -> None:
        """Called when the dashboard becomes active."""
        if self._is_started:
            return

        self._is_started = True
        try:
            self._services.deliveries.start_listening()
        except Exception:
            # Hydration can reject ambiguous legacy identities. Keep that
            # failure inside the Qt slot, and leave startup eligible for retry.
            self._is_started = False
            self.logger.exception("Não foi possível iniciar o rastreamento de entregas.")
            return

    def on_authenticate(self):
        app = QApplication.instance()
        tray = self._main_view.tray_icon
        if tray is None:
            # ProfileApplication can keep running even without a visible window.
            if app is not None and app.quitOnLastWindowClosed():
                self.logger.warning(
                    "Mantenha esta janela aberta. Fechar a última janela do Velide encerra a integração."
                )
            else:
                self.logger.warning(TRAY_UNAVAILABLE)
            return

        app.setQuitOnLastWindowClosed(False)
        close_filter = MinimizeToTrayFilter(tray_icon=tray, parent=self._main_view)
        self._main_view.installEventFilter(close_filter)

    def stop(self):
        self._is_started = False
        self._services.auth.invalidate_session()
        self._services.deliveries.stop_listening()
        self._services.websockets.stop_service()
        if hasattr(self._services.reconciliation, "stop_service"):
            self._services.reconciliation.stop_service()
        else:
            self._services.reconciliation.timer.stop()

    def _connect_signals(self):
        ws_fsm = self._machine.websockets_state
        
        # --- State Transitions (Presenter Logic) ---
        # Map FSM States -> View Updates
        # We use lambdas to pass the specific Enum required by the View
        
        if ERPFeature.DASHBOARD_FOOTER in self._strategy.capabilities:
            # A profile can connect while the courier setup screen is still open.
            # Create the indicator before any socket state can reach the presenter.
            self._dashboard_view.footer_enabled = True
            self._dashboard_view.deliveries_table.configure_courier.connect(
                self._services.deliverymen_retriever.request_deliverymen_mapping_screen
            )
            self._dashboard_view.deliverymen_settings_clicked.connect(
                self._services.deliverymen_retriever.request_deliverymen_mapping_screen
            )
            footer = self._dashboard_view.footer
            self._services.reconciliation.sync_finished.connect(footer.read_success)
            if self._services.tracking_persistence.recovery_store:
                self._services.reconciliation.sync_partial.connect(footer.read_partial)
            self._services.reconciliation.sync_error.connect(footer.read_failed)
            self._services.websockets.incomplete_update.connect(footer.read_failed)
            self._services.websockets.incomplete_update.connect(
                lambda _: self._services.reconciliation.trigger_reconciliation())
            ws_fsm.s_connecting.entered.connect(
                lambda: self._update_footer(ConnectionState.CONNECTING)
            )
            
            ws_fsm.s_connected.entered.connect(
                lambda: self._update_footer(ConnectionState.CONNECTED)
            )
            
            ws_fsm.s_disconnected.entered.connect(
                lambda: self._update_footer(ConnectionState.DISCONNECTED)
            )
            
            ws_fsm.s_error.entered.connect(
                lambda: self._update_footer(ConnectionState.ERROR)
            )
        
        # --- Data Handling ---
        # Use the FSM's sanitized signal (Gatekeeper)
        ws_fsm.action_ready.connect(
             self._services.velide_action_handler.handle_action
        )
        self._services.velide_action_handler.recovery_requested.connect(
            self._services.reconciliation.trigger_reconciliation
        )
        if self._services.tracking_persistence.recovery_store:
            self._services.reconciliation.projection_changed.connect(
                self._refresh_committed_projection
            )
            self._services.reconciliation.import_completed.connect(
                self._services.deliveries._on_add_delivery_request_success
            )
            self._services.reconciliation.import_failed.connect(
                self._services.deliveries._on_delivery_request_failure
            )
        ws_fsm.s_connected.entered.connect(
            self._services.reconciliation.trigger_reconciliation
        )

        # TODO: Create states for this.
        self._services.deliveries.delivery_acknowledged.connect(
            self._on_delivery_acknowledged
        )
        self._services.deliveries.delivery_update.connect(
            self._on_delivery_status_update
        )
        self._services.deliveries.delivery_removed.connect(
            self._dashboard_view.deliveries_table.model().remove_delivery
        )
        self._services.velide_action_handler.delivery_deleted.connect(
            self._services.deliveries.on_delivery_deleted_in_velide
        )
        self._services.velide_action_handler.delivery_in_route.connect(
            self._services.deliveries.on_delivery_route_started_in_velide
        )
        self._services.velide_action_handler.delivery_delivered.connect(
            self._services.deliveries.on_delivery_route_ended_in_velide
        )
        self._services.reconciliation.delivery_in_route.connect(
            self._services.deliveries.on_reconciliation_detects_route_start
        )
        self._services.reconciliation.delivery_route_fact.connect(
            self._services.deliveries.on_reconciliation_route_fact
        )
        self._services.reconciliation.delivery_missing.connect(
            self._services.deliveries.on_reconciliation_misses_delivery
        )
        if hasattr(self._services.reconciliation, "delivery_reappeared"):
            self._services.reconciliation.delivery_reappeared.connect(
                self._services.deliveries.on_reconciliation_reappearance
            )

    def _on_log_received(self, created_at, level, message):
        self._dashboard_view.log_table.add_row(created_at, level, message)

    def _refresh_committed_projection(self):
        tracking = self._services.tracking_persistence
        for internal_id in tracking._id_map:
            order = self._services.deliveries.get_order(internal_id)
            status = tracking.get_current_status(internal_id)
            if order is not None and status is not None:
                self._show_committed(internal_id, order, status)
        if hasattr(self._strategy, "restore_history_rows"):
            missing = [sale for sale in tracking.history_display_ids()
                       if self._services.deliveries.get_order(str(sale)) is None]
            if missing:
                self._strategy.restore_history_rows(missing)

    def _show_committed(self, internal_id, order, committed):
        tracking = self._services.tracking_persistence
        status = map_db_status_to_ui(committed)
        effect = tracking.outstanding_effect(internal_id)
        if effect:
            warning = tracking.journal.journal.checkout_warning_minutes if tracking.journal else 30
            status, details = scoped_effect_status(internal_id, status, effect, warning)
            # Keep transient dashboard text off the original order. The next
            # verified receipt can restore its plain Velide status immediately.
            order = order.model_copy(update={"sync_details": details})
        self._dashboard_view.deliveries_table.update_delivery(internal_id, order, status)

    def _on_delivery_acknowledged(self, order_id: str, order: Order):
        # Assuming you extract a displayable address from the data
        try:
            model: DeliveryTableModel = self._dashboard_view.deliveries_table.model()
            model.add_delivery_acknowledge(order_id, order)
        except ValidationError:
            self.logger.exception(
                "Ocorreu um erro ao converter dados da entrega " \
                "para serem adicionados a tabela! "
                "Entrega pode ter ser adicionada no Velide mas não será listada."
            )
        except Exception:
            self.logger.exception(
                "Ocorreu um erro inesperado ao adicionar entrega à tabela! "
                "Entrega pode ter ser adicionada no Velide mas não será listada."
            )

    def _on_delivery_status_update(self, order_id: str, status: str):
        order = self._services.deliveries.get_order(order_id)
        # Very rare or impossible to happen. Handle it anyways.
        if order is None:
            self.logger.error(
                "Entrega não encontrada! Não foi possível atualizar o seu status."
            )
            return

        tracking = self._services.tracking_persistence
        if tracking.recovery_store and status in (
            DeliveryRowStatus.ADDED, DeliveryRowStatus.IN_PROGRESS, DeliveryRowStatus.DELIVERED,
            DeliveryRowStatus.REMOVED, DeliveryRowStatus.INDETERMINATE, DeliveryRowStatus.RECONCILED_COMPLETED,
        ):
            # A late intake/restoration callback describes the import, not the
            # delivery's current lifecycle at the recovered frontier.
            committed = tracking.get_current_status(order_id)
            if committed is not None:
                self._show_committed(order_id, order, committed)
                return
        self._dashboard_view.deliveries_table.update_delivery(order_id, order, status)

    def _update_footer(self, state: ConnectionState):
        if self._dashboard_view.footer:
            self._dashboard_view.footer.update_connection_state(state)

    def _transform(
        self, order_id: str, status: DeliveryRowStatus, order: Order
    ) -> DeliveryRowModel:
        return DeliveryRowModel(id=order_id, status=status, order=order)
