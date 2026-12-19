import logging
from datetime import timedelta
from PyQt5.QtCore import QObject, pyqtSignal

from models.velide_delivery_models import Order
from models.velide_websockets_models import ActionType, LatestAction
from repositories.deliveries_repository import DeliveryRepository


class VelideActionHandler(QObject):
    """
    Interprets raw events from the WebSocket and 
    applies changes to the Application State.
    """

    # Emits specific, high-level signals that the Presenter/UI cares about
    delivery_deleted = pyqtSignal(Order)
    delivery_in_route = pyqtSignal(Order, str) # Order, deliverymanId
    delivery_delivered = pyqtSignal(Order)
    route_started = pyqtSignal(str)  # route_id

    recovery_requested = pyqtSignal()

    def __init__(self, repository: DeliveryRepository, *, legacy_actions=False):
        super().__init__()
        self._legacy_actions = legacy_actions
        self._repository = repository
        self.logger = logging.getLogger(__name__)

    def handle_action(self, action: LatestAction):
        """
        Slot connected to VelideWebsocketsService.action_received
        """
        action_type = action.action_type
        self.logger.debug(f"Lidando com ação do Websocket: {action_type}")
        if not self._legacy_actions:
            # Scoped and native clients must recover authoritative execution facts.
            self.recovery_requested.emit()
            return

        if action_type == ActionType.DELETE_DELIVERY:
            self._handle_deletion(action)
        elif action_type == ActionType.START_ROUTE:
            self._handle_route_started(action)
        elif action_type == ActionType.END_ROUTE:
            self._handle_route_ended(action)

    def _handle_route_started(self, action: LatestAction):
        if not action.route or not action.route.deliveries or not action.deliveryman:
            self.logger.error(
                "Missing route, deliveries or courier", extra={"user_message":
                    "Faltam dados para registrar a saída no Farmax. Confira a rota e o entregador no Velide."}
            )
            return

        # 1. Get all orders
        order_ids = [delivery.id for delivery in action.route.deliveries]
        orders = [self._repository.get_by_external(order_id) for order_id in order_ids]
        deliveryman = action.deliveryman

        for order in orders:
            if order is not None:
                occurred = action.route.started_at or (action.timestamp - timedelta(milliseconds=action.offset))
                order.effect_context = {"execution_id": action.route.id, "occurred_at": occurred.isoformat(),
                                        "started_at": occurred.isoformat(), "courier": deliveryman.id}
                # 2. Notify UI (Presenter)
                self.delivery_in_route.emit(order, deliveryman.id)

    def _handle_route_ended(self, action: LatestAction):
        if not action.route or not action.route.deliveries:
            self.logger.error(
                "Missing completed route or deliveries", extra={"user_message":
                    "Faltam dados para registrar o retorno no Farmax. Confira a rota no Velide."}
            )
            return

        # 1. Get all orders
        order_ids = [delivery.id for delivery in action.route.deliveries]
        orders = [self._repository.get_by_external(order_id) for order_id in order_ids]

        for order in orders:
            if order is not None:
                occurred = action.route.ended_at or (action.timestamp - timedelta(milliseconds=action.offset))
                previous = order.effect_context or {}
                order.effect_context = {"execution_id": action.route.id, "occurred_at": occurred.isoformat(),
                    "started_at": action.route.started_at.isoformat() if action.route.started_at else previous.get("started_at"),
                    "completed_at": occurred.isoformat(),
                    "courier": action.deliveryman.id if action.deliveryman else previous.get("courier")}
                # 2. Notify UI (Presenter)
                self.delivery_delivered.emit(order)

    def _handle_deletion(self, action: LatestAction):
        if not action.delivery or not action.delivery.id:
            self.logger.error(
                "Missing removed delivery", extra={"user_message":
                    "Não foi possível identificar a entrega removida. Confira no Velide."}
            )
            return
        # 1. Translate External ID -> Internal ID
        # Assuming the event carries the External ID
        order = self._repository.get_by_external(action.delivery.id)

        if order:
            # Commented out; Do not remove from repository, if we want
            # to display its status as "CANCELLED".
            # 2. Update State (Repository)
            # self._repository.remove(internal_id)

            # 3. Notify UI (Presenter)
            self.delivery_deleted.emit(order)
        else:
            self.logger.warning(
                "Uma entrega foi deletada no Velide, mas não está "
                "registrada pela integração: %s. "
                "Nenhuma ação será realizada.",
                action.delivery.id, extra={"user_message": "Esta entrega do Velide não é acompanhada por esta conexão."}
            )
