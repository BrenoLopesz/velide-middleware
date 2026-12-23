import json
import time
from collections import deque
from typing import NamedTuple
from PyQt5.QtCore import QObject, pyqtSignal, QThreadPool, QTimer, Qt
from config import TargetSystem
from services.reconciliation_cooldown import ReconciliationCooldown
from workers.native_api_worker import NativeApiWorker
from models.velide_delivery_models import Order
from models.delivery_table_model import sync_row_status


class ReadRequest(NamedTuple):
    changed: list
    jobs: list
    poll: bool
    audit: bool


class NativeReconciliationService(QObject):
    # Keep presentation wiring shared; native ERP effects come from committed facts.
    delivery_in_route = pyqtSignal(str, str)
    delivery_route_fact = pyqtSignal(str, str, dict)
    delivery_missing = pyqtSignal(str)
    order_state = pyqtSignal(dict)
    order_restored = pyqtSignal(Order, object)
    sync_error = pyqtSignal(str)
    sync_finished = pyqtSignal(int)
    recovery_ready = pyqtSignal()

    def __init__(self, gateway, journal, target):
        super().__init__()
        self.gateway, self.journal, self.target = gateway, journal, target
        self.timer = QTimer(self)
        self.timer.setInterval(gateway.config.native.reconcile_interval_ms)
        self.timer.timeout.connect(self._periodic)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setTimerType(Qt.PreciseTimer)
        self._refresh_timer.timeout.connect(self._run)
        self._cooldown = ReconciliationCooldown()
        self._refresh_pending = False
        self._changed = set()
        self._jobs = set()
        self._reading = None
        self._audit = None
        self._audit_due = True
        self._last_audit = None
        self._busy = False
        self._active_ticket = None
        self._batches = deque()
        self._running = False
        self._generation = 0
        self._bootstrap_after = ""
        self._bootstrapped = False
        self._lifecycle = 0
        self._initialized = False
        self._initializing = False
        self._rollout_paused = False
        self.change_feed = None
        self._audit_ok = False
        self._feed_current = False
        self._read_count = 0
        self._recovery_announced = False
        self._recovery_check = None
        self._recovery_recheck = False
        self._recovery_revision = 0
        self._recovery_retry_after = 0
        self.timer.timeout.connect(self.check_recovery)

    def invalidate_pending_reads(self, internal=None):
        """Fence this order, allowing unrelated reads to finish their batches."""
        self._recovery_revision += 1
        if not self._running:
            return
        if internal:
            self._changed.add(internal)
        if not internal or not self._bootstrapped:
            # An unscoped invalidation or an inventory change still retires
            # the pass: skipping an inventory row would lose bootstrap coverage.
            self._generation += 1
            self._refresh_pending = True
        self._schedule()

    def job_changed(self, job):
        if self._running and job:
            self._jobs.add(job)
            self._schedule()

    def _schedule(self):
        # A fixed window from the first signal bounds latency during a burst.
        # Never replace a queued wakeup, especially a failure cooldown.
        if (self._running and not self._busy and not self._refresh_timer.isActive()
                and (self._refresh_pending or self._changed or self._jobs)):
            self._refresh_timer.start(0 if self._refresh_pending else 100)

    def _periodic(self):
        self._audit_due = True
        self.trigger_reconciliation()

    def start_service(self):
        if self._rollout_paused or self._running:
            return
        self._running = True
        if self._last_audit is None or time.monotonic() - self._last_audit >= self.timer.interval() / 1000:
            self._audit_due = True
        self._audit_ok = self._feed_current = False
        self._generation += 1
        self._lifecycle += 1
        self._initialized = self._initializing = False
        self._recovery_announced = False
        self._recovery_retry_after = 0
        # Periodic recovery is owned by the running service, not a read callback.
        self.timer.start()
        if self.change_feed:
            self.change_feed.start()
        self._load_bootstrap()

    def ensure_recovered(self):
        """Reannounce durable recovery after scope validation, if already read.

        Startup wiring may have started reconciliation before authentication.
        Keep this separate from start_service(): Farmax calls that method while
        opening intake, so reannouncing there would recurse through scope_ready.
        """
        if self._rollout_paused:
            return
        if self._running and self._initialized and self._bootstrapped:
            self._recovery_announced = False
            self.check_recovery()
        else:
            self.start_service()

    def check_recovery(self):
        """Open intake only after both inventory and feed recovery are durable."""
        if (not self._running or self._rollout_paused or not self._initialized
                or not self._bootstrapped or self._recovery_announced):
            return
        if self.change_feed is None:
            self._recovery_announced = True
            self.recovery_ready.emit()
            return
        if self._recovery_check is not None:
            # A feed completion can supersede a queued SQLite result.
            self._recovery_recheck = True
            return
        feed = self.change_feed
        if (feed.busy or feed.pending
                or time.monotonic() < self._recovery_retry_after):
            return
        ticket = (self._lifecycle, self.gateway.generation,
                  self._recovery_revision, feed.generation)
        request = object()
        self._recovery_check = request
        self._recovery_recheck = False

        def finished(ready, error=None):
            if self._recovery_check is not request:
                return
            self._recovery_check = None
            if not self._running or self._rollout_paused:
                return
            current = (self._lifecycle, self.gateway.generation,
                       self._recovery_revision, feed.generation)
            if ticket != current:
                self.check_recovery()
                return
            if error is not None:
                # Do not release the independent reconciliation pass or turn
                # feed wakeups into immediate retries on a storage failure.
                self._recovery_retry_after = (
                    time.monotonic() + self.timer.interval() / 1000)
                self.sync_error.emit(error)
                return
            if self._recovery_recheck:
                self.check_recovery()
                return
            if ready and not feed.busy and not feed.pending:
                self._recovery_announced = True
                self.recovery_ready.emit()

        self.journal.submit(
            "native_recovery_ready", success=lambda ready: finished(ready),
            failure=lambda error: finished(False, error))

    def _load_bootstrap(self):
        if self._initializing or not self._running:
            return
        self._initializing = True
        lifecycle = self._lifecycle
        self.journal.submit(
            "bootstrap_status",
            success=lambda state: self._bootstrap_loaded(state, lifecycle),
            failure=lambda error: self._bootstrap_failed(error, lifecycle))

    def _bootstrap_failed(self, error, lifecycle):
        if lifecycle == self._lifecycle and self._running:
            self._initializing = False
            self._error(error)

    def _bootstrap_loaded(self, state, lifecycle):
        if lifecycle == self._lifecycle and self._running:
            self._initializing = False
            self._initialized = True
            self._bootstrap_after, self._bootstrapped = state["after"], state["complete"]
            if self._bootstrapped:
                self.check_recovery()
            if lifecycle == self._lifecycle and self._running:
                self.trigger_reconciliation()

    def stop_service(self):
        self._running = False
        self._lifecycle += 1
        self._generation += 1
        self._finish_pass(retry=True)
        self._refresh_pending = False
        self._recovery_check = None
        self._recovery_recheck = False
        self._recovery_announced = False
        self._refresh_timer.stop()
        self.timer.stop()
        if self.change_feed:
            self.change_feed.stop()

    def pause_for_rollout(self):
        if self._rollout_paused:
            return
        self._resume_running = self._running
        self._rollout_paused = True
        self.stop_service()

    def resume_after_rollout(self):
        self._rollout_paused = False
        if self._resume_running:
            self.start_service()

    def trigger_reconciliation(self):
        if self._rollout_paused or not self._running:
            return
        self._refresh_pending = True
        self._run()

    def _run(self):
        if not self._running or self._rollout_paused or self._busy or self._refresh_timer.isActive():
            return
        remaining = self._cooldown.remaining_ms()
        if remaining:
            self._refresh_timer.start(remaining)
            return
        if not self._initialized:
            self._load_bootstrap()
            return
        if not self.gateway.is_ready():
            return
        self._busy = True
        self._generation += 1
        ticket = (self._lifecycle, self._generation, self.gateway.generation)
        self._active_ticket = ticket
        if not self._bootstrapped:
            worker = NativeApiWorker(self.gateway, "list_orders", self._bootstrap_after)
            worker.signals.result.connect(
                lambda states: self._bootstrap_received(states, ticket))
            worker.signals.failed.connect(
                lambda error: self._read_failed(error["message"], ticket))
            QThreadPool.globalInstance().start(worker)
        else:
            # Snapshot hints before the asynchronous lookup. Newer mutations of
            # the same ID stay queued and fence only that ID in this pass.
            audit = self._refresh_pending and self._audit_due
            self._reading = ReadRequest(sorted(self._changed), sorted(self._jobs), self._refresh_pending, audit)
            self._changed.clear()
            self._jobs.clear()
            self._refresh_pending = False
            if audit:
                self._audit_due = False
                self._last_audit = time.monotonic()
            self.journal.submit(
                "active_orders", *self._reading,
                success=lambda plan: self._loaded(plan, ticket),
                failure=lambda error: self._read_failed(error, ticket))

    def _current(self, ticket):
        if not self._running or ticket != self._active_ticket:
            return False
        expected = (self._lifecycle, self._generation, self.gateway.generation)
        if ticket != expected or not self.gateway.is_ready():
            self._finish_pass(retry=True)
            return False
        return True

    def _finish_pass(self, retry=False):
        if retry and self._reading:
            self._changed.update(self._reading.changed)
            self._jobs.update(self._reading.jobs)
            self._refresh_pending |= self._reading.poll
            # Reconnects leave the audit cursor for the next periodic tick.
        self._reading = self._audit = None
        self._busy = False
        self._active_ticket = None
        self._batches.clear()
        self._schedule()

    def _read_failed(self, error, ticket):
        if self._current(ticket):
            self._error(error)

    def _bootstrap_received(self, states, ticket):
        if not self._current(ticket):
            return
        def committed(rows):
            if not self._current(ticket):
                return
            self._publish(states, rows)
            if not self._current(ticket):
                return
            complete = len(states) < 100
            after = states[-1]["externalOrderId"] if states else self._bootstrap_after
            def saved(_):
                # An old lifecycle must not alter a replacement's recovery gate.
                if not self._running or ticket != self._active_ticket:
                    return
                if not self._current(ticket):
                    # Recover the committed checkpoint on the queued fresh pass.
                    self._initialized = False
                    return
                self._bootstrap_after, self._bootstrapped = after, complete
                self._bootstrap_page_finished(ticket)
            self.journal.submit(
                "bootstrap_progress", after, complete,
                success=saved,
                failure=lambda error: self._read_failed(error, ticket))
        self.journal.submit(
            "native_states", states, self.target == TargetSystem.FARMAX,
            success=committed,
            failure=lambda error: self._read_failed(error, ticket))

    def _bootstrap_page_finished(self, ticket):
        if self._current(ticket):
            if self._bootstrapped:
                self.check_recovery()
            # Recovery listeners can synchronously pause or replace this pass.
            if not self._current(ticket):
                return
            self._refresh_pending = True
            self._finish_pass()

    def _loaded(self, plan, ticket):
        if not self._current(ticket):
            return
        ids, self._audit = plan
        if self._reading.poll:
            self._read_count = len(ids)
        self._batches.extend(ids[i:i+100] for i in range(0, len(ids), 100))
        self._next(ticket)

    def _next(self, ticket):
        if not self._current(ticket):
            return
        if not self._batches:
            poll = self._reading.poll
            self._finish_pass()
            if not poll:
                return  # A targeted read does not certify overall freshness.
            self._audit_ok = True
            if ((self.change_feed is None and self._read_count)
                    or (self._feed_current and self._recovery_announced)):
                self.sync_finished.emit(self._read_count)
            return
        worker = NativeApiWorker(self.gateway, "order_states", self._batches.popleft())
        worker.signals.result.connect(lambda states: self._received(states, ticket))
        worker.signals.failed.connect(
            lambda error: self._read_failed(error["message"], ticket))
        QThreadPool.globalInstance().start(worker)

    def _received(self, states, ticket):
        if not self._current(ticket):
            return
        states = [state for state in states if state["externalOrderId"] not in self._changed]
        if not states:
            self._next(ticket)
            return
        audit = self._audit if not self._batches else None
        if audit and not audit.ids.isdisjoint(self._changed):
            audit = None  # Revisit an interrupted page at the next audit tick.
        self.journal.submit(
            "native_states", states, self.target == TargetSystem.FARMAX, None, audit,
            success=lambda rows: self._committed(states, rows, ticket),
            failure=lambda error: self._read_failed(error, ticket))

    def _committed(self, states, rows, ticket):
        if not self._current(ticket):
            return
        self._publish([state for state in states if state["externalOrderId"] not in self._changed], rows)
        self._next(ticket)

    def _publish(self, states, rows):
        by_id = {row["internal_id"]: row for row in rows}
        for state in states:
            if not self.journal.journal.owns(state["externalOrderId"]):
                continue
            row = by_id.get(state["externalOrderId"])
            if row is None:
                continue  # An unknown identity's read may have been invalidated.
            if (row.get("source_review") and state.get("found") and not row.get("external_id")
                    and not row.get("job_id") and row.get("payload") and self.target == TargetSystem.FARMAX):
                # Do not publish an unverified link to the in-memory tracking cache.
                order = Order.model_validate(json.loads(row["payload"]))
                order.ui_status_hint = sync_row_status(row)
                order.sync_details = json.loads(row["source_review"]).get("message")
                self.order_restored.emit(order, None)
                continue
            if row and row["remote_state"]:
                accepted = json.loads(row["remote_state"])
                if accepted != state:
                    continue  # SQLite rejected an older authoritative response.
                state = dict(accepted, error=row["last_error"] or accepted.get("error"))
            if row and row.get("source_review"):
                state = dict(state, _sync_review=json.loads(row["source_review"]))
            if row:
                state = dict(state, _sync_status=sync_row_status(row), _projection_outcome=row.get("projection_outcome"),
                             _projection_blocker=row.get("projection_blocker"),
                             _projection_reason=row.get("projection_reason"))
            from api.address_cases import rejection
            if (self.target == TargetSystem.FARMAX and row.get("cancellation") == "NONE"
                    and not row.get("source_review") and rejection(row)):
                self.order_state.emit(dict(state, _address_case=True))
                continue
            if row and row["payload"] and (
                (row["submission"] != "TERMINAL"
                 and row["cancellation"] != "ACKNOWLEDGED")
                or row["last_error"] or row.get("source_review")
                or row.get("projection_outcome") in ("PARTIAL", "UNSUPPORTED")
            ):
                order = Order.model_validate(json.loads(row["payload"]))
                order.ui_status_hint = sync_row_status(row)
                from models.delivery_table_model import projection_details
                order.sync_details = projection_details(row)
                self.order_restored.emit(order, row["external_id"])
            if (not state.get("found") and row.get("dispatch_state")
                    and not row.get("job_id") and not row.get("external_id")):
                # A negative read cannot replace the local wait/reconciliation
                # reason with "missing from the board".
                continue
            self.order_state.emit(state)

    def feed_freshness(self, current):
        self._feed_current = current
        if current and self._audit_ok and self._recovery_announced and self._running:
            self.sync_finished.emit(self._read_count)

    def _error(self, error):
        self._audit_ok = False
        if self._reading and self._reading.audit:
            self._audit_due = True
        self._refresh_timer.start(self._cooldown.fail(self.timer.interval()))
        self._finish_pass(retry=True)
        self.sync_error.emit(error)
