import logging
from connectors.farmax.identity import courier_key
from typing import Dict, List, Optional, Tuple
from api.velide_gateway import VelideGateway
from config import ApiConfig, TargetSystem
from models.base_models import BaseLocalDeliveryman
from models.velide_delivery_models import DeliverymanResponse
from services.strategies.connectable_strategy import ERPFeature, IConnectableStrategy
from PyQt5.QtCore import pyqtSignal, QThreadPool, QObject

from workers.velide_worker import VelideWorker


class DeliverymenRetrieverService(QObject):
    mapping_is_required = pyqtSignal()
    mapping_not_required = pyqtSignal()
    deliverymen_received = pyqtSignal(tuple)
    mapping_is_complete = pyqtSignal()
    mapping_is_incomplete = pyqtSignal()
    mapping_finished = pyqtSignal()

    mapping_requested = pyqtSignal()
    cancel_mappings = pyqtSignal()

    error = pyqtSignal(str)

    def __init__(
        self, 
        gateway: VelideGateway,
        api_config: ApiConfig, 
        target_system: TargetSystem
    ):
        super().__init__()
        self.logger = logging.getLogger(__name__)

        self._api_config = api_config
        self._gateway = gateway
        self._target_system = target_system
        self._strategy: Optional[IConnectableStrategy] = None
        self._waiting_for_token = False
        self._rollout_paused = False


        self._velide_deliverymen: Optional[list] = None
        self._local_deliverymen: Optional[List[BaseLocalDeliveryman]] = None
        self.thread_pool = QThreadPool.globalInstance()

        self._mapping_ids: Dict[str, str] = {}

    def set_strategy(self, strategy: IConnectableStrategy):
        """Sets the active deliverymen source strategy."""
        self._strategy = strategy

    def get_deliverymen(self) -> Tuple[Optional[list], Optional[list]]:
        return (self._velide_deliverymen, self._local_deliverymen)

    def get_deliveryman_by_external_id(
        self, external_id: str
    ) -> Optional[BaseLocalDeliveryman]:
        if not self._local_deliverymen:
            self.logger.debug("Aguardando a lista de entregadores do Farmax.")
            return None
        
        # O(1) Lookup: Get internal ID from the dictionary
        internal_id = self._mapping_ids.get(external_id)
        local_deliverymen = self._local_deliverymen

        if internal_id is None:
            return None
        
        return next(
            (
                local_deliveryman
                for local_deliveryman in local_deliverymen
                if courier_key(local_deliveryman.id) == courier_key(internal_id)
            ),
            None,
        )

    def check_if_mapping_is_required(self) -> None:
        if not self._strategy:
            self.logger.error(
                "Não há nenhum software conectado para verificar "
                "se é necessário buscar os entregadores."
            )
            return

        if ERPFeature.REQUIRES_INITIAL_CONFIG in self._strategy.capabilities:
            self.mapping_is_required.emit()
        else:
            self.mapping_not_required.emit()

    def request_deliverymen_mapping_screen(self) -> None:
        """Called by the Presenter when user clicks the config button."""
        self.mapping_requested.emit()

    def request_deliverymen_mapping_exit(self) -> None:
        """Called by the Presenter when user clicks 
        the cancel button on mappings screen."""
        self.logger.info("Vínculos de entregadores mantidos.")
        self.cancel_mappings.emit()

    def mark_mapping_as_finished(self) -> None:
        self.mapping_finished.emit()

    def check_if_mapping_is_complete(
        self,
        mappings: List[Tuple[str, str]],
        velide_deliverymen: List[DeliverymanResponse],
        local_deliverymen: List[BaseLocalDeliveryman],
    ) -> None:
        # 1. Create a set of valid local IDs for fast lookup
        valid_local_ids = {courier_key(d.id) for d in local_deliverymen}

        # 2. Optimization: Convert the list of tuples to a Dict immediately.
        #    This solves the original bug and makes lookups instant (O(1)).
        mapped_dict = dict(mappings)

        for velide_deliveryman in velide_deliverymen:
            # Check 1: Does a mapping exist for this Velide ID?
            # Using .get() is faster and cleaner than looping through a list
            mapped_local_id = mapped_dict.get(velide_deliveryman.id)

            if mapped_local_id is None:
                # Case 1: No mapping exists for this user
                self.mapping_is_incomplete.emit()
                return

            # Check 2: Is the mapped local ID actually valid?
            if courier_key(mapped_local_id) not in valid_local_ids:
                # Case 2: Mapping exists, but the local_id is invalid/stale
                self.mapping_is_incomplete.emit()
                return

        # 3. Success: All checks passed.
        #    We assign the dict we created at the start to self._mapping_ids
        self._mapping_ids = mapped_dict
        self.mapping_is_complete.emit()

    def update_mapping_cache(self, new_mappings: List[Tuple[str, str]]) -> None:
        """Called by the Presenter to update memory after a succesful save."""
        # Convert list of tuples back to dict and merge/overwrite
        updated_dict = dict(new_mappings)
        self._mapping_ids = updated_dict

    def invalidate_mapping_cache(self):
        self._mapping_ids = {}

    def get_mapped_local_id(self, external_id):
        """Retained identity can outlive the active-courier selection list."""
        return self._mapping_ids.get(external_id)

    def _on_receive_velide_deliverymen(self, deliverymen: list) -> None:
        self._velide_deliverymen = deliverymen
        if self._local_deliverymen is not None:
            self._emit_deliverymen()

    def _on_receive_local_deliverymen(
        self, deliverymen: List[BaseLocalDeliveryman]
    ) -> None:
        self._local_deliverymen = deliverymen
        if self._velide_deliverymen is not None:
            self._emit_deliverymen()

    def _emit_deliverymen(self) -> None:
        self.deliverymen_received.emit(
            (self._velide_deliverymen, self._local_deliverymen)
        )

    def fetch_deliverymen(self) -> None:
        if self._rollout_paused:
            return
        if not self._strategy:
            self.logger.error(
                "Não há nenhum software conectado para buscar os entregadores!"
            )
            return

        self._velide_deliverymen = self._local_deliverymen = None
        velide_deliverymen_retriever = VelideWorker.for_get_deliverymen(
            self._gateway
        )
        velide_deliverymen_retriever.signals.deliverymen_retrieved.connect(
            self._on_receive_velide_deliverymen
        )
        velide_deliverymen_retriever.signals.error.connect(
            lambda *_: self.error.emit("Não foi possível consultar os entregadores do Velide."))
        self.thread_pool.start(velide_deliverymen_retriever)

        self._strategy.fetch_deliverymen(
            self._on_receive_local_deliverymen,
            lambda *_: self.error.emit("Não foi possível consultar os entregadores do Farmax.")
        )

    def pause_for_rollout(self):
        self._rollout_paused = True

    def resume_after_rollout(self):
        self._rollout_paused = False
