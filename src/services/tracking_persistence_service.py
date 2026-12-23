import logging
from typing import Dict, Set, Optional, List, Tuple, Any, Union
from PyQt5.QtCore import QObject, pyqtSignal, pyqtSlot

# Import your models/enums
from api.sqlite_manager import DeliveryStatus, SQLiteManager
from services.daily_cleanup_service import DailyCleanupService
from services.sqlite_service import SQLiteService
from services.integration_recovery import RecoveryBlocked, RecoveryStore, internal_identity

RawID = Union[str, float, int]


class TrackingPersistenceService(QObject):
    """
    Manages the state of tracked deliveries using a Cache-Aside pattern.

    It maintains an in-memory cache for instant lookups (required by the
    polling strategy) while asynchronously persisting changes to SQLite
    via the SQLiteService.

    CRITICAL: This service normalizes all ERP IDs.
    Input: 12345.0 (Float) -> Stored/Cached: "12345" (String).
    """

    # Emitted when the initial data load from SQLite is complete.
    hydrated = pyqtSignal()

    def __init__(
            self, 
            sqlite_service: SQLiteService, 
            sqlite_days_retention: Optional[int] =30,
            parent=None,
            journal=None,
        ):
        super().__init__(parent)
        self.logger = logging.getLogger(__name__)
        self._sqlite = sqlite_service
        self.recovery_store = None
        self._ready = False
        self.journal = journal
        self._rollout_paused = False
        self._deferred_hydration = None
        self._cleanup_service = DailyCleanupService(
            sqlite_service=self._sqlite, 
            days_retention=sqlite_days_retention
        )
        self._sqlite.all_deliveries_found.connect(self._on_initial_data_loaded)

        # --- In-Memory Cache ---

        # Maps Normalized Internal ID ("623604") -> 
        # External ID (Velide UUID) (ACTIVE ONLY)
        self._status_cache: Dict[str, DeliveryStatus] = {}
        self._all_statuses: Dict[str, DeliveryStatus] = {}
        self._outstanding_sales: Dict[str, dict] = {}
        # Snapshot for this hydration only. Even after a successful retry,
        # a late Farmax detail callback must not replace the accepted receipt.
        self._unmapped_receipts: Set[str] = set()

        # Set of Normalized Internal IDs that are finished/cancelled
        # Acts as a "Do Not Ingest" blocklist.
        self._archived_ids: Set[str] = set()

        # Maps Normalized Internal ID ("623604") -> External ID (Velide UUID)
        self._id_map: Dict[str, str] = {}

    def initialize(self):
        """Starts the hydration process."""
        self._ready = False
        self.logger.info("Buscando entregas armazenadas...")

        if self.journal and not self.recovery_store:
            self._sqlite.request_get_all_deliveries()
            return
        # Hydrate once from a committed read before polling may admit new orders.
        self._on_initial_data_loaded(self._committed_rows())

    def _committed_rows(self):
        with SQLiteManager(self._sqlite.db_path) as db:
            if self.recovery_store:
                # A new completion and its outbox entry must be seen together.
                connection = db._get_conn()
                connection.execute("BEGIN")
                self._outstanding_sales = self.recovery_store.outstanding_sales(connection)
            return db.get_all_deliveries()

    # --- HELPER: ID NORMALIZATION ---
    def _normalize_id(self, raw_id: Any) -> str:
        """
        Standardizes the ID format to avoid mismatched cache keys.
        Logic: Float(10.0) -> Int(10) -> Str("10").

        Handles:
          - 623604.0 (float) -> "623604"
          - "623604.0" (str) -> "623604"
          - 623604 (int)     -> "623604"
        """
        return internal_identity(raw_id)

    @pyqtSlot(list)
    def _on_initial_data_loaded(self, rows: List[Tuple[str, str, DeliveryStatus]]):
        """
        [SLOT] Handles the result of get_all_deliveries.
        Populates the in-memory cache using NORMALIZED keys.
        Segregates Active vs Archived based on Status.
        """
        if self._rollout_paused:
            # owned_ids() takes the ownership SQLite write lock. A read result
            # queued before pause must not block the GUI behind a draining writer.
            self._deferred_hydration = rows
            return
        if self.recovery_store or not self.journal:
            identities = [self._normalize_id(row[1]) for row in rows]
            if len(set(identities)) != len(identities):
                self._ready = False
                raise RecoveryBlocked("Ambiguous legacy internal identity")
            self._status_cache.clear()
            self._all_statuses.clear()
            self._archived_ids.clear()
            self._id_map.clear()
        ownership = self.journal.journal.__dict__.get("ownership") if self.journal else None
        owned = ownership.registry.owned_ids(ownership.name) if ownership else None

        for external_id, internal_id, status in rows:
            norm_id = self._normalize_id(internal_id)
            if owned is not None and norm_id not in owned and internal_id not in owned:
                continue
            self._all_statuses[norm_id] = status

            is_terminal = (
                status == DeliveryStatus.CANCELLED
                or status == DeliveryStatus.REMOVED
                or status == DeliveryStatus.DELIVERED
                or (self.recovery_store and status in (DeliveryStatus.FAILED, DeliveryStatus.MISSING))
                or status == DeliveryStatus.INDETERMINATE
                or status == DeliveryStatus.RECONCILED_COMPLETED
            )

            if not is_terminal:
                # ACTIVE: Goes to Cache (UI + Polling)
                self._status_cache[norm_id] = status
                self._id_map[norm_id] = external_id
            else:
                # TERMINAL: Goes to Archive (Blocklist only)
                self._archived_ids.add(norm_id)
                # We also map external ID just in case we need to reference it later
                # (Optional, depending on if you need to delete archived items)
                self._id_map[norm_id] = external_id

        if self.journal and not self.recovery_store:
            self.journal.submit("restore", success=self._on_journal_loaded, failure=self._restore_failed)
        else:
            self._finish_hydration()

    def reload_committed(self):
        """Explicitly reactivate existing mappings only from committed final state."""
        reservations = {
            key: status for key, status in self._status_cache.items()
            if key not in self._id_map
        }
        rows = self._committed_rows()
        # Do not emit hydrated again: it starts polling/restoration on first load.
        self.blockSignals(True)
        try:
            self._on_initial_data_loaded(rows)
            for key, status in reservations.items():
                if key not in self._id_map:
                    self._status_cache[key] = status
        finally:
            self.blockSignals(False)

    def _on_journal_loaded(self, rows):
        self._unmapped_receipts.clear()
        for row in rows:
            key = self._normalize_id(row["internal_id"])
            # 4.3.1 stopped tracking AUSENTE/FALHA. Importing their IDs into
            # SyncOrders (including on an earlier RC2 run) is not a new sale.
            # Keep the mapping for deduplication without asserting a remote
            # outcome or suppressing live journal work.
            dormant = (
                self._all_statuses.get(key) in (DeliveryStatus.MISSING, DeliveryStatus.FAILED)
                and row["scope"].split("|")[1:] == ["Farmax"]
                and row["submission"] == "IMPORTED" and row["payload"] is None
                and row["cancellation"] == "NONE" and not row["effect_authority"]
                and not row["source_review"] and not row["last_error"]
            )
            if (dormant or row.get("historical_hold") or row["submission"] == "TERMINAL"
                    or row.get("projection_outcome") == "ADMINISTRATIVE"
                    or row["cancellation"] == "ACKNOWLEDGED"):
                self._archived_ids.add(key)
                self._status_cache.pop(key, None)
            else:
                self._status_cache.setdefault(key, DeliveryStatus.PENDING)
                if row["payload"] and not row["external_id"]:
                    self._unmapped_receipts.add(key)
            if row["external_id"]:
                self._id_map[key] = row["external_id"]
        self._cleanup_service.start_routine()
        self._finish_hydration()

    def _restore_failed(self, error):
        from utils.log_messages import history_failure
        self.logger.error("History restore failed: %s", error,
                          extra={"user_message": history_failure("restore", error)})

    def _finish_hydration(self):
        count = len(self._status_cache)
        message = ("Nenhuma entrega anterior para carregar." if not count else
                   "1 entrega carregada do histórico local." if count == 1 else
                   f"{count} entregas carregadas do histórico local.")
        self.logger.info(message, extra={"user_message": message})
        self._ready = True
        self.hydrated.emit()

    def pause_for_rollout(self):
        self._rollout_paused = True

    def resume_after_rollout(self):
        self._rollout_paused = False
        rows, self._deferred_hydration = self._deferred_hydration, None
        if rows is not None:
            self._on_initial_data_loaded(rows)

    # --- Public API for Strategy ---

    def observe_native_state(self, state):
        """Mirror committed current facts; restoration removes only the live tombstone."""
        key = self._normalize_id(state["externalOrderId"])
        if not state.get("found") or not state.get("deliveryId"):
            return
        self._id_map[key] = state["deliveryId"]
        # The route can finish while the sale is still open. Keep sampling
        # its items so the first confirmed checkout can wake the deferred write.
        if (state.get("_projection_blocker") == "CHECKOUT_PENDING"
                and state.get("deliveryStatus") == "COMPLETED" and not state.get("deleted")):
            self._archived_ids.discard(key)
            self._status_cache[key] = DeliveryStatus.PENDING
            return
        if state.get("deleted") or state.get("deliveryStatus") in ("CANCELLED", "COMPLETED"):
            self.stop_tracking(key)
        elif state.get("deliveryStatus") == "INDETERMINATE":
            # Only a later Velide revision can resolve an administrative outcome.
            self.stop_tracking(key)
        else:
            self._archived_ids.discard(key)
            self._status_cache[key] = (DeliveryStatus.IN_PROGRESS if state.get("deliveryStatus") == "IN_TRANSIT"
                                       else DeliveryStatus.ADDED)

    def reserve_id(self, internal_id: RawID) -> bool:
        """
        Optimistically reserves an Internal ID in memory.
        """
        norm_id = self._normalize_id(internal_id)

        if self.is_tracked(norm_id):
            self.logger.debug(f"ID {norm_id} já está sendo processado ou rastreado.")
            return False

        # Mark as PENDING in memory
        self._status_cache[norm_id] = DeliveryStatus.PENDING
        self.logger.debug(f"ID {norm_id} reservado em memória (In-Flight).")
        return True

    def release_reservation(self, internal_id: RawID):
        """
        Releases the reservation if the API call fails.
        """
        norm_id = self._normalize_id(internal_id)

        # Only delete if it exists AND we haven't mapped it to an external ID yet
        # (meaning it failed before we could save it to DB)
        if norm_id in self._status_cache and norm_id not in self._id_map:
            del self._status_cache[norm_id]
            self.logger.debug("Released temporary reservation: %s", norm_id)

    def is_tracked(self, internal_id: RawID) -> bool:
        """
        Checks if the ID is known to the system (Active OR Archived).
        This stops the Ingestor from re-fetching old stuff.
        """
        norm_id = self._normalize_id(internal_id)
        # Polling must wait for disk hydration before treating any order as new.
        return (not self._ready or norm_id in self._status_cache
                or norm_id in self._id_map or norm_id in self._archived_ids)

    def is_archived(self, internal_id: RawID) -> bool:
        return self._normalize_id(internal_id) in self._archived_ids

    def restored_by_dispatcher(self, internal_id: RawID) -> bool:
        """The journal supplies both the original receipt and its submission outcome."""
        return self._normalize_id(internal_id) in self._unmapped_receipts

    def get_current_status(self, internal_id: RawID) -> Optional[DeliveryStatus]:
        """
        Returns the last known status or None if not found.
        """
        norm_id = self._normalize_id(internal_id)
        if self.recovery_store:
            return self._status_cache.get(norm_id, self._all_statuses.get(norm_id))
        return self._status_cache.get(norm_id)

    def get_active_cache_snapshot(self) -> List[Tuple[str, str, DeliveryStatus]]:
        """
        Returns a snapshot of the current in-memory active cache.

        Returns:
            List of (internal_id, external_id, status)
        """
        snapshot = []
        for norm_id, status in self._status_cache.items():
            ext_id = self._id_map.get(norm_id)
            if ext_id:
                snapshot.append((norm_id, ext_id, status))
        return snapshot

    def get_tracked_ids(self) -> List[float]:
        """
        Returns ONLY Active IDs for the Status Tracker to poll.
        """
        return [int(k) for k in self._status_cache.keys()]

    def history_display_ids(self) -> List[int]:
        """Archived scoped rows needing dashboard details, never active polls."""
        return [int(key) for key in self._archived_ids
                if self._all_statuses.get(key) == DeliveryStatus.REMOVED or self.outstanding_effect(key)]

    def outstanding_effect(self, internal_id: RawID) -> Optional[dict]:
        key = self._normalize_id(internal_id)
        effect = self._outstanding_sales.get(key)
        if effect and effect["delivery_id"] == self._id_map.get(key):
            return effect
        return None

    def register_new_delivery(
        self, internal_id: RawID, external_id: str, status: DeliveryStatus
    ):
        """
        Promotes a 'Reserved' ID to a fully 'Persisted' ID.
        """
        norm_id = self._normalize_id(internal_id)

        cached = self._id_map.get(norm_id)
        if cached and cached != external_id:
            raise ValueError("Cannot replace a stable delivery identity")
        # Check normalized ID in cache
        current_cached_status = self._status_cache.get(norm_id)

        # If cache has moved past PENDING 
        # (e.g., via a poll that happened fast), trust cache.
        final_status = status
        if current_cached_status and current_cached_status != DeliveryStatus.PENDING:
            final_status = current_cached_status
            self.logger.debug(
                f"ID {norm_id}: Salvando com status atualizado "
                f"'{final_status.name}' em vez do inicial."
            )

        if self.journal and not self.recovery_store:
            # The dispatcher committed the mapping before publishing this signal.
            self._status_cache[norm_id] = final_status
            self._id_map[norm_id] = external_id
            return

        # Resolve every numeric spelling under the same write lock as an insert.
        # A cache hit cannot conceal a conflicting alias added since hydration.
        with SQLiteManager(self._sqlite.db_path) as db:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            existing = RecoveryStore.mapped_delivery(conn, norm_id)
            if existing and existing[0] != external_id:
                raise ValueError("Cannot replace a stable delivery identity")
            if not existing:
                if self.recovery_store:
                    # Modern imports atomically persist identity and checkpoint
                    # before signalling success. A UI callback cannot invent one.
                    raise RecoveryBlocked("Import acknowledgement has no durable mapping")
                if not db.add_delivery_mapping(external_id, norm_id, final_status):
                    raise RuntimeError("Failed to persist imported delivery mapping")
        if existing:
            # Close the transaction before opening the committed reload, and keep
            # pre-login callbacks from implicitly starting cache hydration.
            if self._ready:
                self.reload_committed()
            return
        # 1. Update Memory
        self._status_cache[norm_id] = final_status
        self._all_statuses[norm_id] = final_status
        self._id_map[norm_id] = external_id

    # Update the method signature to accept deliveryman_id
    def update_status(
        self,
        internal_id: RawID,
        new_status: DeliveryStatus,
        deliveryman_id: Optional[str] = None,
    ):
        """
        Updates an existing delivery status.
        """
        norm_id = self._normalize_id(internal_id)
        if self.recovery_store:
            # Unordered notifications/polls cannot overwrite an archive projection.
            self.logger.debug("Status notification requires authoritative catch-up")
            return

        if norm_id not in self._status_cache:
            self.logger.warning(
                f"Tentativa de atualizar status de ID não rastreado: {norm_id}",
                extra={"user_message": f"Pedido {norm_id}: confira a entrega no Velide. Não está na lista ativa."}
            )
            return

        ext_id = self._id_map.get(norm_id)
        if ext_id:
            self._status_cache[norm_id] = new_status
            self._all_statuses[norm_id] = new_status
            if deliveryman_id:
                self.logger.debug(
                    f"Atualizando ID {norm_id}: "
                    f"Status={new_status.name}, "
                    f"EntregadorID={deliveryman_id}"
                )

            self._sqlite.request_update_delivery_status(
                external_id=ext_id, new_status=new_status, deliveryman_id=deliveryman_id
            )

        else:
            self.logger.error(
                "Erro de integridade: ID Interno %s "
                "existe no cache mas sem ID Externo.",
                norm_id, extra={"user_message": f"Pedido {norm_id}: não foi possível salvar a nova situação. Confira no Velide."}
            )

    def get_external_id(self, internal_id: RawID) -> Optional[str]:
        """
        Retrieves the External ID mapped to the given Internal ID.
        """
        norm_id = self._normalize_id(internal_id)
        return self._id_map.get(norm_id)

    def stop_tracking(self, internal_id: RawID):
        """
        Moves an ID from Active Cache to Archive.
        """
        norm_id = self._normalize_id(internal_id)
        if self.recovery_store:
            return

        self._archived_ids.add(norm_id)
        if norm_id in self._status_cache:
            # Remove from Active
            del self._status_cache[norm_id]

            self.logger.debug(f"ID {norm_id} movido para arquivo (Stop Tracking).")

    # --- Extensions for FarmaxStatusTracker Compatibility ---

    def get_active_monitored_ids(self) -> List[float]:
        """
        Returns IDs that need status checking.
        """
        terminal_states = (
            DeliveryStatus.DELIVERED,
            DeliveryStatus.CANCELLED,
            DeliveryStatus.REMOVED,
            DeliveryStatus.INDETERMINATE,
            DeliveryStatus.RECONCILED_COMPLETED,
        )

        return [
            int(k[0]) for k in self._status_cache.items()
            if k[1] not in terminal_states
        ]

    def mark_as_cancelled(self, internal_id: RawID):
        """
        Updates status to CANCELLED and stops tracking to prevent further polls.
        """
        key = self._normalize_id(internal_id)
        # A second confirmation can arrive after the first removed the active
        # entry. Unknown IDs and conflicting terminal states still need review.
        if (key in self._archived_ids and key not in self._status_cache
                and self._all_statuses.get(key) == DeliveryStatus.CANCELLED):
            return
        # 1. Persist the status change
        self.update_status(internal_id, DeliveryStatus.CANCELLED)
        # 2. Remove from polling cache
        self.stop_tracking(internal_id)

    def mark_as_finished(self, internal_id: RawID):
        """
        Updates status to DELIVERED and stops tracking.
        """
        # 1. Persist the status change
        self.update_status(internal_id, DeliveryStatus.DELIVERED)
        # 2. Remove from polling cache
        self.stop_tracking(internal_id)

    def mark_as_missing(self, internal_id: RawID):
        """
        Updates status to CANCELLED and stops tracking to prevent further polls.
        """
        # 1. Persist the status change
        self.update_status(internal_id, DeliveryStatus.MISSING)
        # 2. Remove from polling cache
        self.stop_tracking(internal_id)
