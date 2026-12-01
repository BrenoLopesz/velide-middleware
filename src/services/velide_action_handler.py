import logging
from PyQt5.QtCore import QObject, pyqtSignal

from models.velide_delivery_models import Order
from models.velide_websockets_models import LatestAction


class VelideActionHandler(QObject):
    """Notifications accelerate durable recovery; never constitute ERP evidence."""
    # Retained signal surface for consumers; only recovery_requested is emitted.
    delivery_deleted = pyqtSignal(Order)
    delivery_in_route = pyqtSignal(Order, str)
    delivery_delivered = pyqtSignal(Order)
    route_started = pyqtSignal(str)
    recovery_requested = pyqtSignal()

    def __init__(self, repository):
        super().__init__()
        self.logger = logging.getLogger(__name__)

    def handle_action(self, action: LatestAction):
        self.logger.debug("Notificação de atualização: %s", action.action_type)
        self.recovery_requested.emit()
