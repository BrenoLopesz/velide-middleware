import json
import logging
from os import PathLike
from PyQt5.QtCore import QObject, pyqtSignal, QThreadPool, QTimer

from api.sqlite_manager import SQLiteManager
from connectors.farmax.errors import FarmaxWaitingError
from connectors.farmax.farmax_worker import FarmaxWorker
from connectors.farmax.identity import normalize_farmax_id
from services.integration_recovery import RecoveryBlocked, RecoveryDeferred, RecoveryStore, canonical
from utils.log_messages import log_sync_error
from utils.sync_timing import correlation, timing


class FarmaxDeliveryUpdater(QObject):
    """Apply durable Velide route facts to each related Farmax delivery."""
    update_success = pyqtSignal(str, str)
    update_failed = pyqtSignal(str, str, str)
    projection_changed = pyqtSignal(str)

    def __init__(self, repository, deliverymen_retriever, journal=None,
                 source_timezone="America/Sao_Paulo", *, db_path=None):
        super().__init__()
        # The receipt-backed connector also accepts the SQLite path positionally.
        if isinstance(journal, (str, PathLike)):
            db_path, journal = journal, None
        self._db_path = db_path
        self._logger = logging.getLogger(__name__)
        self._repository = repository
        self._thread_pool = QThreadPool.globalInstance()
        self._deliverymen_retriever = deliverymen_retriever
        self._journal = journal
        self._timezone = source_timezone
        self._busy = False
        self._running = False
        self._generation = 0
        self._rollout_paused = False
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._pump)
        if journal and hasattr(deliverymen_retriever, "mapping_finished"):
            deliverymen_retriever.mapping_finished.connect(self._mapping_saved)

    def _mapping_saved(self):
        if self._journal and not self._rollout_paused:
            self._journal.submit("wake_mapped_effects", success=lambda _: self._pump(), failure=self._storage_error)

    def apply_effect(self, effect):
        # Confirm an uncertain committed dispatch before consulting today's roster.
        # Its courier mapping may have been removed since the original write.
        if self.verify_effect(effect) is True:
            outcome = self._repository.integration_projection_outcome(effect)
            if outcome == "PARTIAL":
                return outcome
            self.update_success.emit(effect["internalId"], effect["type"])
            return
        driver_id = None
        if effect["type"] == "START_ROUTE" or effect.get("startedAt"):
            with SQLiteManager(self._db_path) as db:
                driver_id = db.get_local_id(effect["courierId"])
            if not driver_id:
                # No ERP transaction started. A requeue can safely retire this
                # pending attempt without requiring a nonexistent receipt.
                raise RecoveryDeferred("Recorded courier has no durable Farmax mapping", "WAITING_FOR_MAPPING")
        outcome = self._repository.apply_integration_effect(
            effect, driver_id, source_check=lambda context: self._recovery_source(effect, context)
        )
        if outcome == "PARTIAL":
            return outcome
        self.update_success.emit(effect["internalId"], effect["type"])

    def _recovery_source(self, effect, context):
        # Run against the locked ERP snapshot. Keep this evidence separate from
        # the immutable event: its exact digest identifies pre-upgrade receipts.
        internal = normalize_farmax_id(effect["internalId"])
        with SQLiteManager(self._db_path) as db:
            conn = db._get_conn()
            scope = json.loads(conn.execute("SELECT scope FROM IntegrationScope WHERE id=1").fetchone()[0])
            if scope[1] != "Farmax" or normalize_farmax_id(scope[2]) != context["branch_id"]:
                raise RecoveryBlocked("Recovery scope does not match the Farmax branch")
            if RecoveryStore.mapped_delivery(conn, internal) != (effect["deliveryId"],):
                raise RecoveryBlocked("Recovery delivery mapping changed")
            row = conn.execute(
                "SELECT payload,source_context,external_id,cancellation,source_review,farmax_episode FROM SyncOrders "
                "WHERE scope=(SELECT scope FROM SyncScope WHERE id=1) AND internal_id=?", (internal,)
            ).fetchone()
            if row:
                if row[2] != effect["deliveryId"] or row[3] != "NONE" or row[4]:
                    raise RecoveryBlocked("Recovery sale requires review")
                expected = json.loads(row[1]) if row[1] else json.loads(row[0] or "{}").get("source_context")
                return dict(expected, farmax_episode=row[5]) if expected and row[5] else expected
            # Reviewed legacy mappings predate SyncOrders. Pin the first eligible
            # snapshot even when the completion must wait for cashier checkout.
            conn.execute("INSERT OR IGNORE INTO IntegrationFarmaxSource VALUES(?,?)",
                         (effect["deliveryId"], canonical(context)))
            return json.loads(conn.execute(
                "SELECT source_context FROM IntegrationFarmaxSource WHERE delivery_id=?", (effect["deliveryId"],)
            ).fetchone()[0])

    def verify_effect(self, effect):
        return self._repository.verify_integration_effect(effect)

    def start(self):
        if self._rollout_paused or self._running or self._db_path is not None:
            return
        self._generation += 1
        self._running = True
        self._timer.start()
        # A mapping commit can survive a crash just before mapping_finished.
        self._mapping_saved()

    def stop(self):
        self._generation += 1
        self._running = False
        self._timer.stop()

    def pause_for_rollout(self):
        # Unlike stop(), keep generation/current valid through effect_result.
        self._rollout_paused = True
        self._timer.stop()

    def resume_after_rollout(self):
        self._rollout_paused = False
        if self._running:
            self._timer.start()
            self._pump()

    def mark_as_in_route(self, order, deliveryman_external_id):
        self._enqueue(order, "IN_ROUTE", deliveryman_external_id)

    def mark_as_done(self, order):
        self._enqueue(order, "DONE", None)

    def _enqueue(self, order, operation, courier):
        if self._db_path is not None:
            raise RecoveryBlocked("Dispatch requires canonical recorded execution")
        payload = dict(order.effect_context or {})
        if not payload.get("occurred_at") or not payload.get("execution_id"):
            self._on_error(order.internal_id, operation, "Horário ou execução remota ausente; reconciliação necessária.")
            return
        payload["courier"] = courier or payload.get("courier")
        payload["source_context"] = order.source_context
        internal_id = normalize_farmax_id(order.internal_id)
        key = payload["execution_id"] + ":" + operation
        if not self._journal:
            self._on_error(internal_id, operation, "Durable authoritative observation is required")
            return
        self._journal.submit("enqueue_effect", internal_id, key, operation, payload, payload,
                             success=lambda _: self._queued(internal_id),
                             failure=lambda error: self._on_error(internal_id, operation, error))

    def _queued(self, internal_id):
        self.projection_changed.emit(internal_id)
        self._pump()

    def _pump(self):
        if self._rollout_paused or self._busy or not self._running or not self._journal:
            return
        self._busy = True
        self._journal.submit("next_effect", success=self._next, failure=self._storage_error)

    def _next(self, effect):
        if not effect or not self._running:
            self._busy = False
            return
        self._execute(effect)

    def _execute(self, effect):
        ticket = self._generation
        try:
            request = _ObservationRequest(self._journal.journal, self._repository, effect, self._timezone,
                                          lambda: self._running and ticket == self._generation)
            worker = FarmaxWorker(request, "observe")
            worker.signals.success.connect(lambda match: self._result(effect, ticket, observation=match))
            worker.signals.failure.connect(lambda failure: self._result(effect, ticket, error=failure["message"], error_kind=failure["kind"]))
            self._thread_pool.start(worker)
        except Exception as error:
            self._result(effect, ticket, error=str(error), error_kind=getattr(error,"kind","TRANSIENT"))

    def _result(self, effect, ticket, error=None, observation=None, error_kind="TRANSIENT"):
        if ticket != self._generation or not self._running or (error is None and observation is None):
            self._busy = False
            return
        journal = self._journal.journal if self._journal else None
        trace = None
        if journal and journal.diagnostics is True:
            trace = dict(profile=journal.profile, generation=effect["generation"], sequence=effect["sequence"],
                         **correlation(journal.scope, effect["internal_id"]))
            started = timing("effect.ack_requested", **trace)

        def acknowledged(accepted):
            self._busy = False
            if trace:
                timing("effect.ack_callback", started, accepted=accepted, **trace)
            if not accepted or ticket != self._generation or not self._running:
                return
            if error and error_kind in (FarmaxWaitingError.kind, "MAPPING_MISSING", "CHECKOUT_PENDING", "RETURN_RECORDED",
                                        "HEADER", "ITEMS", "DETAILS", "CLOCKS"):
                self.projection_changed.emit(effect["internal_id"])
                if effect.get("last_error") != error:
                    self._logger.info("Pedido %s: %s", effect["internal_id"], error,
                                      extra={"user_message": f"Pedido {effect['internal_id']}: {error}"})
            elif error:
                self._on_error(effect["internal_id"], effect["operation"], error)
            else:
                matched = observation.get("observation") if isinstance(observation, dict) else observation
                if matched == "RETURN_PRESERVED":
                    self.projection_changed.emit(effect["internal_id"])
                else:
                    self.update_success.emit(effect["internal_id"], "DONE" if matched == "COMPLETED_FIELDS_MATCH" else effect["operation"])
            if trace:
                timing("effect.published", started, **trace)
            self._pump()
        if self._journal and effect["sequence"] is not None:
            self._journal.submit("effect_result", effect["sequence"], error, effect["generation"], observation, error_kind,
                                 success=acknowledged, failure=self._storage_error)
        else:
            acknowledged(False)

    def _storage_error(self, error):
        self.stop()
        self._busy = False
        self._on_error("", "PERSISTENCE", error)

    def _on_error(self, internal_id, operation, error):
        log_sync_error(self._logger, error, internal_id, context="Atualização do Farmax pendente")
        self.update_failed.emit(internal_id, operation, error)


class _ObservationRequest:
    def __init__(self, journal, repository, effect, timezone, current):
        self.journal, self.repository, self.effect = journal, repository, effect
        self.timezone, self.current = timezone, current

    def observe(self):
        if not self.current():
            return None
        return self.journal.apply_effect(self.effect["sequence"], self.effect["generation"],
                                         self.repository, self.timezone, self.current)
