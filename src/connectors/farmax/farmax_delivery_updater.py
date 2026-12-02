from PyQt5.QtCore import QObject, pyqtSignal

from api.sqlite_manager import SQLiteManager
from services.integration_recovery import RecoveryBlocked


class FarmaxDeliveryUpdater(QObject):
    """Synchronous outbox sink, called by the recovery background worker."""
    update_success = pyqtSignal(str, str)
    update_failed = pyqtSignal(str, str, str)

    def __init__(self, repository, deliverymen_retriever, db_path=None):
        super().__init__()
        self._repository = repository
        self._db_path = db_path

    def apply_effect(self, effect):
        # Confirm an uncertain committed dispatch before consulting today's roster.
        # Its courier mapping may have been removed since the original write.
        if self.verify_effect(effect) is True:
            self.update_success.emit(effect["internalId"], effect["type"])
            return
        driver_id = None
        if effect["type"] == "START_ROUTE":
            with SQLiteManager(self._db_path) as db:
                driver_id = db.get_local_id(effect["courierId"])
            if not driver_id:
                raise RecoveryBlocked("Recorded courier has no durable Farmax mapping")
        self._repository.apply_integration_effect(effect, driver_id)
        self.update_success.emit(effect["internalId"], effect["type"])

    def verify_effect(self, effect):
        return self._repository.verify_integration_effect(effect)

    def mark_as_in_route(self, order, deliveryman_external_id):
        raise RecoveryBlocked("Dispatch requires canonical recorded execution")

    def mark_as_done(self, order):
        raise RecoveryBlocked("Completion requires canonical recorded execution")
