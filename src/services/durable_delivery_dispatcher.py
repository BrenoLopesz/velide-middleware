import json
import logging

from PyQt5.QtCore import QObject, QTimer, QThreadPool, pyqtSignal
from api.velide_gateway import freeze_gateway
from config import TargetSystem
from models.velide_delivery_models import Order
from models.delivery_table_model import sync_row_status
from workers.native_api_worker import NativeApiWorker
from workers.legacy_sync_worker import LegacySyncWorker
from utils.sync_timing import timing


class DurableDeliveryDispatcher(QObject):
    delivery_success = pyqtSignal(str, str)
    deletion_success = pyqtSignal(str, str)
    cancellation_progress = pyqtSignal(str, object)
    task_failed = pyqtSignal(str, str)
    address_rejected = pyqtSignal(str)
    order_restored = pyqtSignal(Order, object)
    import_accepted = pyqtSignal(str, str)
    import_staged = pyqtSignal(str)
    scope_ready = pyqtSignal()
    scope_invalidated = pyqtSignal()
    mutation_changed = pyqtSignal(str)

    def __init__(self, gateway, journal):
        super().__init__()
        self.gateway, self.journal = gateway, journal
        self.logger = logging.getLogger(__name__)
        self.native = gateway.config.native
        self._running = self._authorized = self._busy = False
        self._generation = 0
        self._authorized_epoch = None
        self._busy_ticket = None
        self._validating = False
        self._validation_ticket = None
        self._blocked_epoch = None
        self._rollout_paused = False
        self._requires_recovery = False  # Enabled by DeliveriesService's graph gate.
        self._recovery_ready = True
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._pump)

    def _ticket(self):
        return self._generation, self.gateway.generation

    def _current(self, ticket):
        return self._running and ticket == self._ticket()

    def start(self):
        if self._rollout_paused:
            return
        self._generation += 1
        self._running = True
        self._recovery_ready = not self._requires_recovery
        self._authorized = self._validating = False
        self._blocked_epoch = None
        self._timer.start()
        self._validate_scope()

    def stop(self):
        self._generation += 1
        self._recovery_ready = not self._requires_recovery
        self._running = self._authorized = self._validating = False
        self._timer.stop()
        self.scope_invalidated.emit()

    def invalidate_auth(self):
        self._recovery_ready = not self._requires_recovery
        self._generation += 1
        self._authorized = self._validating = self._busy = False
        self._busy_ticket = None
        self.scope_invalidated.emit()

    def _validate_scope(self):
        if self._rollout_paused or not self._running or self._validating or not self.gateway.is_ready():
            return
        if self._blocked_epoch == self.gateway.generation:
            return
        self._validating = True
        ticket = self._ticket()
        self._validation_ticket = ticket
        if not self.native:
            if self.gateway.__dict__.get("ownership"):
                worker = NativeApiWorker(freeze_gateway(self.gateway), "get_deliverymen")
                worker.signals.result.connect(lambda _: self._validated(ticket))
                worker.signals.failed.connect(lambda error: self._validation_failed(ticket, error))
                QThreadPool.globalInstance().start(worker)
                return
            # Legacy uses its installed endpoint/source and current credentials.
            # Local journal restoration verifies the installed source binding;
            # no undeployed store-ID endpoint is required.
            self._validated(ticket)
            return
        worker = NativeApiWorker(freeze_gateway(self.gateway), "validate_scope")
        worker.signals.result.connect(lambda _: self._validated(ticket))
        worker.signals.failed.connect(lambda error: self._validation_failed(ticket, error))
        QThreadPool.globalInstance().start(worker)

    def _validated(self, ticket):
        if self._rollout_paused:
            # Validation is a repeatable read, not a mutation outcome. Defer the
            # synchronous ownership binding until a fresh validation on resume.
            self._validating = False
            return
        if not self._current(ticket):
            if self._validation_ticket == ticket:
                self._validating = False
            return
        ownership = self.gateway.__dict__.get("ownership")
        if ownership:
            try:
                from backend_profiles import token_principal
                token = self.gateway.snapshot().token
                ownership.registry.bind_principal(ownership.name, token_principal(token))
            except ValueError as error:
                self._validation_failed(ticket, {"message": str(error), "retryable": False})
                return
        self.journal.submit("restore", success=lambda rows: self._restored(rows, ticket),
                            failure=lambda error: self._storage_error(error, ticket))

    def _validation_failed(self, ticket, error):
        if not self._current(ticket):
            if self._validation_ticket == ticket:
                self._validating = False
            return
        self._validating = False
        self.task_failed.emit("", error["message"])
        if not error["retryable"]:
            # Park this credential generation, not the whole service lifetime.
            # A successful login with another token must be able to revalidate.
            self._blocked_epoch = ticket[1]
            self._authorized = False
            self.scope_invalidated.emit()

    def _standalone_address_rejection(self, row):
        # An address lookup failed before a legacy delivery was created.
        # Other review obligations still need to be visible on the dashboard.
        from api.address_cases import rejection
        return (self.gateway.target == TargetSystem.FARMAX
                and row["cancellation"] == "NONE" and not row.get("source_review")
                and bool(rejection(row)))

    def _restored(self, rows, ticket):
        if not self._current(ticket):
            if self._validation_ticket == ticket:
                self._validating = False
            return
        self._validating = False
        self._authorized = True
        self._authorized_epoch = ticket[1]
        self.scope_ready.emit()
        for row in rows:
            if row.get("historical_hold"):
                continue
            if self._standalone_address_rejection(row):
                self.address_rejected.emit(row["internal_id"])
                continue
            if row["payload"] and ((row["submission"] != "TERMINAL" and row["cancellation"] != "ACKNOWLEDGED")
                                   or row.get("last_error") or row.get("source_review")
                                   or row.get("projection_outcome") in ("PARTIAL", "UNSUPPORTED")):
                order = Order.model_validate(json.loads(row["payload"]))
                if row.get("source_review") and self.gateway.target == TargetSystem.CDS:
                    from utils.cds_messages import describe_hold
                    notice = describe_hold(order, row)
                    self.logger.warning("CDS hold: %s", row["internal_id"], extra={"user_message": notice})
                order.ui_status_hint = sync_row_status(row)
                from models.delivery_table_model import projection_details
                order.sync_details = projection_details(row)
                self.order_restored.emit(order, row["external_id"])
        self._pump()

    def queue_add(self, internal_id, order):
        payload = order.model_dump(mode="json", by_alias=True)
        payload["internal_id"] = internal_id
        args = (internal_id, payload)
        source_file = getattr(order, "_cds_source_file", None)
        if source_file is not None:
            args += (source_file,)
        elif order.farmax_episode:
            args += (None, order.farmax_episode)
        self.journal.submit("accept", *args, success=lambda _: self._pump(),
                            failure=lambda error: self.task_failed.emit(internal_id, error))

    def resume_cancellation(self, internal_id, intent):
        self.request_cancel(internal_id, intent.get("external_id"),
                            intent["cancellation_request_id"], intent["cancellation_evidence"])

    def request_cancel(self, internal_id, external_id=None, request_id=None, evidence=None):
        self.mutation_changed.emit(internal_id)
        ticket = self._ticket()
        def accepted(row):
            if self._current(ticket) and row and row["cancellation"] == "ACKNOWLEDGED":
                self.deletion_success.emit(internal_id, row["external_id"] or "")
            elif self._current(ticket) and row:
                self.cancellation_progress.emit(internal_id, sync_row_status(row))
            self._pump()
        self.journal.submit("cancel", internal_id, external_id, request_id, evidence, success=accepted,
                            failure=lambda error: self.task_failed.emit(internal_id, error))

    def queue_delete(self, internal_id, external_id):
        self.request_cancel(internal_id, external_id)

    def link_ready(self, ticket):
        return (self.native and self.gateway.target == TargetSystem.FARMAX and self._current(ticket)
                and self._authorized and self._authorized_epoch == ticket[1] and self._recovery_ready
                and not self._rollout_paused and not self.journal._rollout_sealed and self.gateway.is_ready())

    def delivery_link_worker(self, ticket, case, repository, candidate=None):
        """Pin both steps to the session that opened the picker, including time queued in Qt."""
        gateway = freeze_gateway(self.gateway)
        args = (case["internal_id"], case["job_id"])

        def preflight():
            scope = "|".join((gateway.config.velide_server, TargetSystem.FARMAX.value,
                              self.native.merchant_id, self.native.connection_id))
            if scope != case["scope"] or not self.link_ready(ticket):
                return False
            try:
                current = self.journal.journal.check_delivery_link(case, repository, str(candidate.id) if candidate else None)
            except ValueError:
                return False
            return current and self.link_ready(ticket)

        if candidate is None:
            return NativeApiWorker(gateway, "delivery_link_options", *args, preflight=preflight)
        return NativeApiWorker(gateway, "link_existing_delivery", *args, candidate, preflight=preflight)

    def _pump(self):
        if self._rollout_paused or not self._running or not self.gateway.is_ready():
            return
        if not self._authorized or self._authorized_epoch != self.gateway.generation:
            if self._authorized:
                self._recovery_ready = not self._requires_recovery
                self.scope_invalidated.emit()
            self._authorized = False
            self._validate_scope()
            return
        if not self._recovery_ready:
            return
        if self._busy:
            return
        self._busy = True
        ticket, gateway = self._ticket(), freeze_gateway(self.gateway)
        self._busy_ticket = ticket
        self.journal.submit("claim", bool(self.native), lambda: self._current(ticket) and self._recovery_ready,
                            success=lambda row: self._claimed(row, ticket, gateway),
                            failure=lambda error: self._storage_error(error, ticket))

    def _claimed(self, row, ticket, gateway):
        if not row:
            if self._busy_ticket == ticket:
                self._busy = False
                self._busy_ticket = None
            return
        if not self._current(ticket):
            self._release(ticket)
            return
        if row.get("payload"):
            recovered = Order.model_validate(json.loads(row["payload"]))
            recovered.ui_status_hint = sync_row_status(dict(row, submission="SUBMITTING") if row["operation"] == "ADD" else row)
            self.order_restored.emit(recovered, row["external_id"])
        store = getattr(gateway, "recovery_store", None)
        if not self.native and row["operation"] == "ADD" and store is not None:
            # The history worker owns both submission and polling after handoff.
            from api.import_delivery import ImportDelivery
            internal = row["internal_id"]

            def stage():
                if not self.journal.journal.dispatch_is_current(internal, row["attempts"], "ADD"):
                    return False
                store.modern_import_intent(
                    internal, ImportDelivery.build_input(recovered, store.merchant_timezone),
                    journal_claim=(self.journal.journal.scope, row["attempts"]),
                )
                return True

            self.journal.submit(stage,
                success=lambda staged: self._completed(ticket, staged, self.import_staged, internal),
                failure=lambda error: self._failed(row, ticket, {"message": error, "retryable": False}))
            return
        if row["operation"] == "ADD" and row["request"] is None:
            try:
                client = gateway.get_client()
                if client is None:
                    self._release(ticket)
                    return
                request = client._build_variables_to_add_delivery(Order.model_validate(json.loads(row["payload"]))).model_dump(mode="json", by_alias=True)
                if not self.native:
                    # Durable replay must have a stable server key even when the
                    # old no-journal caller opted out of idempotency.
                    request["idempotencyKey"] = row["internal_id"]
                self.journal.submit("freeze_request", row["internal_id"], request,
                    success=lambda frozen: self._send(dict(frozen, operation="ADD", attempts=row["attempts"]), ticket, gateway),
                    failure=lambda error: self._storage_error(error, ticket))
            except Exception as error:
                self._failed(row, ticket, {"message": str(error), "retryable": False})
        else:
            self._send(row, ticket, gateway)

    def _send(self, row, ticket, gateway):
        if not self._current(ticket) or not self._recovery_ready or not gateway.is_ready():
            self._release(ticket)
            return
        internal = row["internal_id"]
        self.mutation_changed.emit(internal)
        def ready():
            return self._current(ticket) and self._recovery_ready and gateway.is_ready() and not self._rollout_paused

        def preflight():
            journal = self.journal.journal
            try:
                if row["operation"] == "ADD" and journal.farmax_dispatch:
                    return journal.farmax_dispatch.preflight(row, ready)
                return ready() and journal.dispatch_is_current(internal, row["attempts"], row["operation"])
            except Exception:
                # A failed journal commit is neither a business decision nor
                # a retryable HTTP failure. Stop this profile in the Qt callback.
                row["preflight_failed"] = True
                raise
        if not self.native:
            self._send_legacy(row, ticket, gateway, preflight)
            return
        args = (json.loads(row["request"]),) if row["operation"] == "ADD" else (internal, row["cancellation_request_id"])
        worker = NativeApiWorker(gateway, "submit_import" if row["operation"] == "ADD" else "cancel_order",
                                  *args, preflight=preflight)
        if self.journal.journal.diagnostics:
            worker.trace_row = row
        if row["operation"] == "ADD":
            worker.signals.result.connect(lambda result: self.journal.submit("accepted_job", internal, result["jobId"], row["attempts"],
                success=lambda accepted: self._completed(ticket, accepted, self.import_accepted, internal, result["jobId"]), failure=self._storage_error))
        else:
            worker.signals.result.connect(lambda result: self._native_cancel_result(row, ticket, result))
        worker.signals.failed.connect(lambda error: self._failed(row, ticket, error, gateway.config))
        QThreadPool.globalInstance().start(worker)

    def _native_cancel_result(self, row, ticket, result):
        if result.get("code") == "CANCELLATION_SUPERSEDED":
            def superseded(_):
                if self._current(ticket):
                    self.mutation_changed.emit(row["internal_id"])
                self._release(ticket)
            self.journal.submit("cancellation_superseded", row["internal_id"], row["attempts"], row["cancellation_request_id"],
                                success=superseded, failure=self._storage_error)
        else:
            self.journal.submit("cancelled", row["internal_id"], row["attempts"], row["cancellation_request_id"],
                success=lambda accepted: self._completed(ticket, accepted is not False, self.deletion_success,
                                                         row["internal_id"], row["external_id"] or ""), failure=self._storage_error)

    def _send_legacy(self, row, ticket, gateway, preflight):
        internal = row["internal_id"]
        try:
            if row["operation"] == "ADD":
                request = json.loads(row["request"])
                if not request.get("idempotencyKey"):
                    raise ValueError("O pedido salvo não tem chave de envio para recuperar uma resposta incerta. Confira a entrega no Velide antes de reenviar.")
                argument = Order.model_validate(json.loads(row["payload"]))
                argument.request_variables = request
            else:
                argument = row["external_id"]
                if not argument:
                    raise ValueError("O cancelamento ainda precisa recuperar a identificação da entrega no Velide.")
            worker = LegacySyncWorker(gateway, row["operation"], argument, preflight=preflight)
            if self.journal.journal.diagnostics:
                worker.trace_row = row
        except (ValueError, TypeError) as error:
            self._failed(row, ticket, {"message": str(error), "retryable": False}, gateway.config)
            return
        if row["operation"] == "ADD":
            worker.signals.result.connect(lambda external: self.journal.submit("imported", internal, external,
                success=lambda accepted: self._completed(ticket, bool(accepted), self.delivery_success, internal, external),
                failure=lambda error: self._storage_error(error, ticket)))
        else:
            worker.signals.result.connect(lambda external: self.journal.submit("cancelled", internal,
                success=lambda accepted: self._completed(ticket, accepted is not False, self.deletion_success, internal, external),
                failure=lambda error: self._storage_error(error, ticket)))
        worker.signals.failed.connect(lambda error: self._failed(row, ticket, error, gateway.config))
        QThreadPool.globalInstance().start(worker)

    def _completed(self, ticket, accepted, signal, *args):
        if self.journal.journal.diagnostics:
            timing("dispatch.commit", profile=self.journal.journal.profile, sale=args[0], accepted=bool(accepted))
        if accepted and self._current(ticket):
            self.mutation_changed.emit(args[0])
            signal.emit(*args)
        self._release(ticket)

    def _failed(self, row, ticket, error, config=None):
        if self.journal.journal.diagnostics:
            timing("dispatch.failure_callback", profile=self.journal.journal.profile,
                   sale=row["internal_id"], attempt=row["attempts"])
        if row.get("preflight_failed"):
            self._storage_error(error["message"], ticket)
            return
        if error.get("code") == "CANCELLATION_SUPERSEDED" and row["operation"] == "DELETE":
            self._native_cancel_result(row, ticket, error)
            return
        if error.get("code") == "CANCELLATION_DEFERRED" and row["operation"] == "DELETE":
            def deferred(accepted):
                if accepted and self._current(ticket):
                    from models.delivery_table_model import DeliveryRowStatus
                    self.cancellation_progress.emit(row["internal_id"], DeliveryRowStatus.ROUTE_WAIT)
                self._release(ticket)
            self.journal.submit("defer_cancellation", row["internal_id"], row["attempts"], success=deferred,
                                failure=lambda message: self._storage_error(message, ticket))
            return
        if error.get("code") == "LOCAL_PRECONDITION":
            if row["operation"] == "ADD" and self.journal.journal.farmax_dispatch:
                def refresh(current):
                    if current and self._current(ticket) and current["dispatch_reason"]:
                        from models.delivery_table_model import projection_details
                        order = Order.model_validate(json.loads(current["payload"]))
                        order.ui_status_hint = sync_row_status(current)
                        order.sync_details = projection_details(current)
                        self.order_restored.emit(order, current["external_id"])
                    self._release(ticket)
                self.journal.submit("get_order", row["internal_id"], success=refresh,
                                    failure=lambda message: self._storage_error(message, ticket))
                return
            self._release(ticket)
            return  # The journal already has the newer cancellation/source state.
        method = "failed" if error["retryable"] else "needs_review"
        def committed(accepted):
            if accepted and self._current(ticket):
                self.mutation_changed.emit(row["internal_id"])
                if method == "needs_review" and self._standalone_address_rejection(accepted):
                    self.address_rejected.emit(row["internal_id"])
                self.task_failed.emit(row["internal_id"], error["message"])
            self._release(ticket)
        args = (row["internal_id"], row["operation"], error["message"], row["attempts"])
        if error.get("code") and not error["retryable"] and row["operation"] == "ADD":
            args += (error["code"],)
        if error["retryable"]:
            config = config or self.gateway.config
            # Only this reservation is known not to have reached HTTP. A
            # connect failure on a replay cannot rule out an earlier import.
            code = error.get("code")
            if error.get("not_sent") and row.get("dispatch_state") == "RESERVED" and not row.get("dispatch_started_at"):
                code = "NOT_SENT"
            args += (max(1, config.add_delivery_max_retries), config.add_delivery_initial_delay,
                     config.add_delivery_backoff_factor, code)
        self.journal.submit(method, *args, success=committed, failure=lambda message: self._storage_error(message, ticket))

    def _release(self, ticket):
        if self._busy_ticket == ticket:
            self._busy = False
            self._busy_ticket = None
        self._pump()

    def pause_for_rollout(self):
        # Do not invalidate tickets/gateway: a sent mutation must commit its
        # outcome and its normal post-commit callbacks before the barrier.
        self._rollout_paused = True
        self._timer.stop()

    def resume_after_rollout(self):
        self._rollout_paused = False
        if self._running:
            self._timer.start()
            self._pump()

    def _storage_error(self, error, ticket=None):
        if ticket is not None and not self._current(ticket):
            self._release(ticket)
            return
        self.stop()
        self._busy = False
        self.task_failed.emit("", "Sincronização pausada: " + error)
