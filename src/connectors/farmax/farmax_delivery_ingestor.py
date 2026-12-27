import logging
import json
from dataclasses import dataclass
from datetime import datetime, date
from functools import partial
from typing import List, Optional, Tuple

from PyQt5.QtCore import pyqtSignal, QObject, QThreadPool, QTimer

# Assumed imports based on previous context
from connectors.farmax.farmax_mapper import FarmaxMapper
from connectors.farmax.farmax_repository import FarmaxRepository
from connectors.farmax.farmax_worker import FarmaxWorker
from connectors.farmax.identity import normalize_farmax_id
from models.farmax_models import FarmaxDelivery, DeliveryLog
from models.velide_delivery_models import Order
from services.tracking_persistence_service import TrackingPersistenceService
from utils.sync_timing import timing


@dataclass
class FarmaxIngestorConfig:
    """Configuration for the polling and retry behavior."""

    poll_interval_ms: int = 30 * 1000  # 30 Seconds
    max_retries: int = 3
    base_backoff_ms: int = 2000  # 2 Seconds


class _CursorState:
    """
    Encapsulates the state of the polling cursor.
    Determines whether the next poll should be based on Time or ID.
    """

    def __init__(self) -> None:
        self.last_log_id: Optional[int] = None
        self.last_check_time: Optional[datetime] = None
        self._pending_id: Optional[int] = None

    def set_initial_time(self, start_time: datetime) -> None:
        """Sets the fallback time for the initial sync."""
        self.last_check_time = start_time
        self.last_log_id = None

    def prepare_pending_cursor(self, logs: List[DeliveryLog]) -> None:
        """Calculates the next potential ID but does not commit it yet."""
        if not logs:
            return
        self._pending_id = max(log.id for log in logs)

    def commit(self) -> None:
        """Moves the pending ID to the permanent state."""
        if self._pending_id is not None:
            self.last_log_id = self._pending_id
            self._pending_id = None

    def rollback(self) -> None:
        """Discards the pending ID (used on critical failure)."""
        self._pending_id = None

    @property
    def is_steady_state(self) -> bool:
        """Returns True if we have a valid ID to poll from."""
        return self.last_log_id is not None


class FarmaxDeliveryIngestor(QObject):
    """
    Responsible for ingesting NEW deliveries from Farmax.

    Flow:
    1. Poll DELIVERYLOG table (Time-based initially, ID-based subsequently).
    2. Filter for 'INSERT' actions that are not yet tracked.
    3. Fetch full details for these IDs (with exponential backoff retry).
    4. Normalize data and emit to the system.
    """

    # Signals
    orders_received = pyqtSignal(list)  # Emits List[Order]
    error_occurred = pyqtSignal(str)
    POLL_ERROR_PREFIX = "Erro na consulta de entregas: "

    def __init__(
        self,
        repository: FarmaxRepository,
        persistence: TrackingPersistenceService,
        config: FarmaxIngestorConfig = FarmaxIngestorConfig(),
    ) -> None:
        super().__init__()
        self._logger = logging.getLogger(__name__)
        self._repository = repository
        self._persistence = persistence
        self._config = config
        self._journal = getattr(persistence, "journal", None)
        self._pending_sale_ids = []
        self._scan_cursor = 0
        self._poll_count = 0
        self._checking_reviews = False

        self._cursor = _CursorState()
        self._thread_pool = QThreadPool.globalInstance()
        self._is_running = False
        self._generation = 0
        self._cycle = 0

        # Retry State
        self._retry_count = 0

        # Used to avoid race conditions with different polling threads
        self._is_processing_cycle = False

        # Timers
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._execute_poll_cycle)

        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)

        # Emergency watchdog timer to prevent stuck processing flag
        self._watchdog_timer = QTimer(self)
        self._watchdog_timer.setSingleShot(True)
        self._watchdog_timer.timeout.connect(self._emergency_release_lock)

    # --- Public Interface ---

    def start(self) -> None:
        """Starts the polling process."""
        if self._is_running:
            self._logger.warning("O ingestor já está em execução.", extra={"diagnostic_only": True})
            return

        self._is_running = True
        self._generation += 1
        self._is_processing_cycle = False  # Reset state on fresh start
        self._cursor.set_initial_time(self._get_midnight_timestamp())

        self._logger.info(
            "Iniciando o ingestor de entregas Farmax...",
            extra={"user_message": "Iniciando a busca de pedidos no Farmax…"},
        )
        self._execute_poll_cycle()  # Immediate first run
        self._poll_timer.start(self._config.poll_interval_ms)

    def stop(self) -> None:
        """Stops polling and pending retries."""
        if self._is_running and self._journal and self._journal.journal.diagnostics:
            timing("poll.stop", cycle=self._cycle, profile=self._journal.journal.profile,
                   interrupted=self._is_processing_cycle)
        self._logger.info(
            "Parando o ingestor de entregas Farmax...",
            extra={"user_message": "Interrompendo a busca de pedidos no Farmax…",
                   "diagnostic_only": not self._is_running},
        )
        self._is_running = False
        self._generation += 1
        self._poll_timer.stop()
        self._retry_timer.stop()
        self._watchdog_timer.stop()
        try:
            self._retry_timer.timeout.disconnect()
        except TypeError:
            pass  # No connection existed

    # --- Step 1: Polling the Log ---

    def _guard(self, callback):
        generation, cycle = self._generation, self._cycle
        def current(*args, **kwargs):
            if self._is_running and generation == self._generation and cycle == self._cycle:
                return callback(*args, **kwargs)
        return current

    def _execute_poll_cycle(self) -> None:
        """Initiates the worker to check the logs."""
        if not self._is_running:
            return

        # Prevent overlap
        if self._is_processing_cycle:
            self._logger.debug("Ciclo anterior ainda em andamento. Pulando poll.")
            return

        self._is_processing_cycle = True
        self._cycle += 1
        if self._journal and self._journal.journal.diagnostics:
            self._started = timing("poll.start", cycle=self._cycle, profile=self._journal.journal.profile)

        # Start emergency watchdog (2 minutes timeout)
        self._watchdog_timer.start(120000)

        if self._journal:
            self._journal.submit("source_state", cycle=self._cycle, success=self._guard(self._on_source_state),
                                 failure=self._guard(self._on_poll_error))
        else:
            self._poll_logs()

    def _on_source_state(self, state):
        if not self._is_running:
            self._finish_cycle()
            return
        self._cursor.last_log_id = state["cursor"]
        self._pending_sale_ids = [int(json.loads(row["payload"])["sale_id"])
                                  for row in state["pending"]]
        self._poll_count += 1
        if self._scan_cursor or self._poll_count % 10 == 1:
            worker = FarmaxWorker(self._repository, "fetch_pending_ids", after_id=self._scan_cursor)
            worker.signals.success.connect(self._guard(self._on_pending_scan))
            worker.signals.error.connect(self._guard(self._on_poll_error))
            self._start_read(worker)
        else:
            self._poll_logs()

    def _on_pending_scan(self, ids):
        self._scan_cursor = max(ids) if len(ids) == 100 else 0
        unknown = [sale_id for sale_id in ids if not self._known_source_id(sale_id)]
        observations = [("farmax:" + normalize_farmax_id(sale_id),
                         {"sale_id": normalize_farmax_id(sale_id)}) for sale_id in unknown]
        def recorded(inserted):
            self._pending_sale_ids.extend(int(payload["sale_id"]) for _, payload in inserted)
            self._poll_logs()

        self._journal.submit("observe_source", observations, None, True, ids, cycle=self._cycle, success=self._guard(recorded),
                             failure=self._guard(self._on_poll_error))

    def _known_source_id(self, sale_id):
        if self._persistence.is_tracked(sale_id):
            return True
        ownership = self._journal.journal.__dict__.get("ownership") if self._journal else None
        if ownership:
            owner = ownership.registry.owner(normalize_farmax_id(sale_id))
            return owner is not None and owner != ownership.name
        return False

    def _start_read(self, worker):
        if self._journal and self._journal.journal.diagnostics:
            worker.trace = dict(cycle=self._cycle, profile=self._journal.journal.profile, op=worker.method_name)
            worker.queued = timing("farmax.queue", **worker.trace)
        self._thread_pool.start(worker)

    def _poll_logs(self):
        if not self._is_running:
            self._finish_cycle()
            return

        # FIX: Grab the value into a local variable first
        last_id = self._cursor.last_log_id

        if last_id is not None:
            self._logger.debug(f"Consultando logs > ID {last_id}...")
            worker = FarmaxWorker.for_fetch_recent_changes_by_id(
                self._repository,
                 # Mypy is happy now: it knows this is 'int', not 'Optional[int]'
                last_id=last_id, 
            )
        else:
            # Ensure we have a valid fallback if time is None 
            # (though logic implies it won't be)
            check_time = self._cursor.last_check_time or self._get_midnight_timestamp()

            self._logger.debug(f"Consultando logs >= Hora {check_time}...")
            worker = FarmaxWorker.for_fetch_recent_changes(
                self._repository, last_check_time=check_time
            )

        worker.signals.success.connect(self._guard(self._on_logs_retrieved))
        worker.signals.error.connect(self._guard(self._on_poll_error))

        # Check if thread pool is valid (Optional safety)
        if self._thread_pool:
            self._start_read(worker)
        else:
            self._logger.critical(
                "ThreadPool não inicializado!",
                extra={"user_message": "Não foi possível buscar novos pedidos no Farmax. Acione o suporte."},
            )

    def _on_logs_retrieved(self, logs: List[DeliveryLog]) -> None:
        try:
            self._process_logs(logs)
        except Exception as error:
            self._logger.exception("Falha ao processar lote de logs Farmax", extra={"diagnostic_only": True})
            self._cursor.rollback()
            self._on_poll_error(str(error))

    def _process_logs(self, logs: List[DeliveryLog]) -> None:
        """
        Callback for Step 1.
        Filters logs and decides if we need to fetch details.
        """
        if not self._is_running:
            self._is_processing_cycle = False  # Release
            self._watchdog_timer.stop()
            return

        if not logs:
            if self._pending_sale_ids:
                self._fetch_details_payload(tuple(self._pending_sale_ids))
                return
            # Nothing happened, wait for next cycle
            self._finish_cycle()
            return

        # 1. Identify relevant IDs (INSERT + Not Tracked)
        # It just asks the mapper: "Give me the IDs I don't know about."
        ids_to_fetch = FarmaxMapper.filter_new_insert_ids(
            logs, is_tracked_check=self._known_source_id
        )

        # 2. Update the pending cursor (Highest ID found in logs)
        self._cursor.prepare_pending_cursor(logs)

        if self._journal:
            observations = [("farmax:" + normalize_farmax_id(sale_id),
                             {"sale_id": normalize_farmax_id(sale_id)})
                            for sale_id in ids_to_fetch]
            self._journal.submit("observe_source", observations, max(log.id for log in logs), True, cycle=self._cycle,
                                 success=self._guard(self._source_recorded),
                                 failure=self._guard(self._on_poll_error))
            return

        # 3. Branching logic
        if not ids_to_fetch:
            # We found logs (e.g., updates), but no new inserts we care about.
            # Safe to advance cursor immediately.
            self._cursor.commit()
            self._is_processing_cycle = False  # Release lock
            self._watchdog_timer.stop()
            return

        if len(ids_to_fetch) == 1:
            self._logger.info(
                "Detectado uma nova entrega potencial.",
                extra={"user_message": "Verificando uma possível entrega no Farmax."},
            )
        else:
            self._logger.info(
                f"Detectadas {len(ids_to_fetch)} novas entregas potenciais.",
                extra={"user_message": f"Verificando {len(ids_to_fetch)} possíveis entregas no Farmax."},
            )

        # 4. Trigger Step 2 (Fetch Details)
        self._fetch_details_payload(tuple(ids_to_fetch))

    # --- Step 2: Fetching Details (With Retry) ---

    def _source_recorded(self, inserted):
        self._cursor.commit()
        ids = tuple(sorted(set(self._pending_sale_ids).union(int(payload["sale_id"]) for _, payload in inserted)))
        if self._is_running and ids:
            self._fetch_details_payload(ids)
        else:
            self._finish_cycle()

    def _fetch_details_payload(self, sale_ids: Tuple[float, ...]) -> None:
        """Initiates the worker to fetch full order details."""
        if not self._is_running:
            return
        self._watchdog_timer.start(120000)
        worker = FarmaxWorker.for_fetch_deliveries_by_id(
            self._repository, cd_vendas=sale_ids
        )

        worker.signals.success.connect(self._guard(self._on_details_retrieved))
        # Use partial to pass the payload to the error handler for retry context
        worker.signals.error.connect(
            self._guard(partial(self._on_fetch_details_error, payload=sale_ids))
        )

        if self._thread_pool:
            self._start_read(worker)

    def _on_details_retrieved(self, deliveries: List[FarmaxDelivery]) -> None:
        """
        Callback for Step 2.
        Normalizes data and commits the transaction.
        """
        if not self._is_running:
            self._is_processing_cycle = False  # Release lock
            self._watchdog_timer.stop()
            return

        processed_orders: List[Order] = []

        if self._journal:
            self._persist_details(deliveries)
            return

        try:
            for delivery in deliveries:
                # Double check reservation to prevent race conditions or duplicates
                if self._persistence.reserve_id(delivery.sale_id):
                    # Handling validation isn't needed:
                    # 'FarmaxDelivery' can ALWAYS be converted to 'Order', by design.
                    order = FarmaxMapper.to_order(delivery)
                    processed_orders.append(order)
                    label = str(delivery.sale_id)
                    if label.endswith(".0"):
                        label = label[:-2]
                    self._logger.info(
                        f"Ingerindo novo pedido: {delivery.sale_id}",
                        extra={"user_message": f"Lendo o pedido {label} do Farmax."},
                    )

            if processed_orders:
                self.orders_received.emit(processed_orders)

            # CRITICAL: Only advance cursor after successful processing
            self._cursor.commit()

            # Reset retry logic
            self._retry_count = 0

        except Exception as e:
            self._logger.exception("Erro crítico ao processar detalhes da entrega.")
            self.error_occurred.emit(str(e))
            # Do NOT commit cursor. Next poll cycle will pick this up again.
        finally:
            # ALWAYS Release lock so the next timer tick can work
            self._is_processing_cycle = False
            self._watchdog_timer.stop()

            # Detail retries pause the regular timer. Resume even if normalization
            # failed: the uncommitted cursor must be collected again.
            if self._is_running and not self._poll_timer.isActive():
                self._poll_timer.start(self._config.poll_interval_ms)

    def _on_fetch_details_error(
        self, error_msg: str, payload: Tuple[float, ...]
    ) -> None:
        """
        Handles network/db failures during details fetch.
        Implements Exponential Backoff.
        """
        if not self._is_running:
            self._is_processing_cycle = False  # Release lock
            self._watchdog_timer.stop()
            return

        if len(payload) == 1:
            try:
                pending = f"Pedido {normalize_farmax_id(payload[0])}: leitura pendente no Farmax."
            except ValueError:
                pending = "Farmax: leitura pendente de um pedido."
        else:
            pending = f"Farmax: leitura pendente de {len(payload)} pedidos."

        # Pause the main poll to prevent overlapping "catch-up" queries
        self._poll_timer.stop()

        if self._retry_count < self._config.max_retries:
            # DO NOT set self._is_processing = False here.
            # We are still technically "processing" this batch, just waiting.
            self._retry_count += 1
            delay = self._config.base_backoff_ms * (2 ** (self._retry_count - 1))

            seconds = f"{delay / 1000:.3f}".rstrip("0").rstrip(".").replace(".", ",")
            self._logger.warning(
                "Falha ao ler detalhes no Farmax (tentativa %d, nova consulta em %d ms): %s",
                self._retry_count, delay, error_msg,
                extra={"user_message": f"{pending} Nova tentativa em {seconds} s."},
            )

            # Re-schedule the specific payload
            try:
                self._retry_timer.timeout.disconnect()
            except TypeError:
                pass

            self._retry_timer.timeout.connect(
                self._guard(partial(self._fetch_details_payload, sale_ids=payload))
            )
            self._watchdog_timer.stop()  # Scheduled backoff is not a stuck worker.
            self._retry_timer.start(delay)
        else:
            # The strategy displays the signal. The journal retains unresolved
            # sources even when its checkpoint already includes this batch.
            self._logger.debug("Falha após %d consulta(s) ao Farmax: %s", self._retry_count + 1, error_msg)
            self.error_occurred.emit(f"{pending} A consulta será repetida automaticamente.")

            # Reset retry state
            self._retry_count = 0
            self._cursor.rollback()

            self._is_processing_cycle = False  # <--- Release Lock Here
            self._watchdog_timer.stop()

            # Restart main loop; the system acts as a
            # Dead Letter Queue (tries again later)
            self._poll_timer.start(self._config.poll_interval_ms)

    def _persist_details(self, deliveries):
        orders = []
        for delivery in deliveries:
            try:
                orders.append(FarmaxMapper.to_order(delivery))
            except Exception as error:
                self.error_occurred.emit(str(error))
        if not orders:
            self._finish_cycle()
            return
        remaining = [len(orders)]

        def finished():
            remaining[0] -= 1
            if remaining[0] == 0:
                self._finish_cycle()
            else:
                self._watchdog_timer.start(120000)

        def accepted(order, row):
            if self._is_running and row["submission"] != "TERMINAL" and row["cancellation"] != "ACKNOWLEDGED":
                if self._persistence.reserve_id(order.internal_id):
                    self.orders_received.emit([order])
            self._journal.submit("resolve_source", "farmax:" + order.internal_id, cycle=self._cycle,
                                 success=self._guard(lambda _: finished()), failure=self._guard(failed))

        def failed(error):
            self.error_occurred.emit(error)
            finished()

        for order in orders:
            order.internal_id = normalize_farmax_id(order.internal_id)
            payload = order.model_dump(mode="json", by_alias=True)
            payload["internal_id"] = order.internal_id
            self._journal.submit("accept", order.internal_id, payload, None, order.farmax_episode, cycle=self._cycle,
                                 success=self._guard(lambda row, order=order: accepted(order, row)), failure=self._guard(failed))

    def _finish_cycle(self):
        if self._journal and self._is_running and self._checking_reviews:
            # Keep scan freshness independent of a slow optional Firebird read.
            self._journal.submit("scan_completed", False)
        elif self._journal and self._is_running:
            # An optional linked-sale reread must not occupy the serial SQLite
            # queue that acknowledges active routes. Never overlap two rereads.
            self._checking_reviews = True
            worker = FarmaxWorker(self._journal.journal, "scan_completed")
            worker.signals.finished.connect(self._review_finished)
            self._thread_pool.start(worker)
        if self._journal and self._journal.journal.diagnostics and hasattr(self, "_started"):
            timing("poll.end", self._started, cycle=self._cycle, profile=self._journal.journal.profile)
        self._is_processing_cycle = False
        self._watchdog_timer.stop()
        self._retry_count = 0
        if self._is_running and not self._poll_timer.isActive():
            self._poll_timer.start(self._config.poll_interval_ms)

    def _review_finished(self):
        self._checking_reviews = False

    def _on_poll_error(self, error_msg: str) -> None:
        """Handles failure of the initial Log Poll."""
        self._logger.error(
            f"Erro ao consultar adição de entregas: {error_msg}",
            extra={"user_message": "Não foi possível buscar novos pedidos no Farmax."},
        )
        self.error_occurred.emit(f"{self.POLL_ERROR_PREFIX}{error_msg}")
        # The main timer is interval-based, so it will try again automatically.

        # Release the lock so the timer can try again later
        self._is_processing_cycle = False
        self._watchdog_timer.stop()

    # --- Helpers ---

    def _get_midnight_timestamp(self) -> datetime:
        """Returns the datetime for today at 00:00:00."""
        return datetime.combine(date.today(), datetime.min.time())

    def _emergency_release_lock(self) -> None:
        """Emergency watchdog to release stuck processing lock."""
        if self._is_processing_cycle:
            if self._journal and self._journal.journal.diagnostics and hasattr(self, "_started"):
                timing("poll.watchdog", self._started, cycle=self._cycle, profile=self._journal.journal.profile)
            self._logger.warning(
                "O Farmax não concluiu a consulta em dois minutos. A sincronização será retomada.",
                extra={"user_message": "A busca de novos pedidos no Farmax demorou mais de dois minutos. "
                       "A consulta será repetida automaticamente."},
            )
            self._is_processing_cycle = False
            self._cycle += 1
            self._retry_count = 0
            self._cursor.rollback()
            self._retry_timer.stop()
            if self._is_running and not self._poll_timer.isActive():
                self._poll_timer.start(self._config.poll_interval_ms)
