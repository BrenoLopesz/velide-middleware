"""Serial SQLite work outside the GUI thread, with post-commit callbacks."""
import logging
import sqlite3
from pathlib import Path
from threading import Lock
from PyQt5.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal, pyqtSlot

from api.sync_journal import SyncJournal
from utils.sync_timing import ticket, timing, trace_scope


class _Signals(QObject):
    done = pyqtSignal(object)


class _Work(QRunnable):
    def __init__(self, journal, method, args):
        super().__init__()
        self.signals = _Signals()
        self.journal, self.method, self.args = journal, method, args
        self.trace = None
        self.batch = [args] if method == "record_farmax_progress" else None
        self._batch_lock = Lock()
        self._started = False

    def append_progress(self, args):
        with self._batch_lock:
            if self._started or len(self.batch) >= 16:
                return False
            self.batch.append(args)
            return True

    def run(self):
        if self.batch:
            with self._batch_lock:
                self._started = True
            if self.trace:
                self.trace.update(size=len(self.batch), sales=",".join(
                    str(key) for key, _ in self.batch if str(key).isdigit()))
        if self.trace:
            started = timing("journal.start", self.queued, **self.trace)
        try:
            with trace_scope(self.trace):
                if self.batch:
                    result = self.journal.record_farmax_batch(self.batch)
                else:
                    method = self.method if callable(self.method) else getattr(self.journal, self.method)
                    result = method(*self.args)
            outcome = (self, result, None)
        except Exception as error:
            logging.getLogger(__name__).exception("Durable synchronization operation failed",
                extra={"profile": getattr(getattr(self.journal, "ownership", None), "name", None)})
            outcome = (self, None, str(error))
        if self.trace:
            if isinstance(outcome[1], dict) and self.method == "claim":
                self.trace.update(sale=result["internal_id"], attempt=result["attempts"])
            self.finished = timing("journal.end", started, failed=bool(outcome[2]), **self.trace)
        self.signals.done.emit(outcome)


class SyncJournalService(QObject):
    error = pyqtSignal(str)

    def __init__(self, path, scope, source_identity=None, source_timezone=None, ownership=None):
        super().__init__()
        self.journal = SyncJournal(path, scope, source_identity, source_timezone, ownership)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self._callbacks = {}
        self._progress_tail = None
        self._rollout_sealed = False
        self.failure_revision = 0

    def submit(self, method, *args, success=None, failure=None, cycle=None):
        if self._rollout_sealed:
            raise RuntimeError("Synchronization journal is sealed for rollout")
        # Only extend the adjacent, not-yet-started tail. A claim, ACK, UI
        # read or cancellation is a hard boundary. Never drop repeated input.
        if (method == "record_farmax_progress" and self._progress_tail is not None
                and self._progress_tail.append_progress(args)):
            self._callbacks[self._progress_tail].append((success, failure))
            return
        work = _Work(self.journal, method, args)
        self._progress_tail = work if work.batch else None
        if self.journal.diagnostics:
            name = method if isinstance(method, str) else "callback"
            sale = args[0] if args and isinstance(args[0], str) and args[0].isdigit() else None
            work.trace = dict(task=ticket(), op=name, profile=self.journal.profile, sale=sale, cycle=cycle)
            work.queued = timing("journal.queue", depth=len(self._callbacks), **work.trace)
        self._callbacks[work] = [(success, failure)]
        work.signals.done.connect(self._done)
        self.pool.start(work)

    @pyqtSlot(object)
    def _done(self, outcome):
        work, result, error = outcome
        if work is self._progress_tail:
            self._progress_tail = None
        callbacks = self._callbacks.pop(work)
        if work.trace:
            started = timing("callback.start", work.finished, depth=len(self._callbacks), **work.trace)
        outcomes = result if work.batch and error is None else [(result, error)] * len(callbacks)
        for (success, failure), (value, message) in zip(callbacks, outcomes):
            if message is not None:
                self.failure_revision += 1
                self.error.emit(message)
                if failure:
                    failure(message)
            elif success:
                success(value)
        if work.trace:
            timing("callback.end", started, **work.trace)

    def pending_effects(self, success, failure):
        """Read ALL pending effects, including deferred/unowned/review work."""
        path = self.journal.path
        def read():
            conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
            try:
                pending = conn.execute("SELECT COUNT(*) FROM SyncEffects WHERE state='PENDING'").fetchone()[0]
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='IntegrationEffect'").fetchone():
                    query = "SELECT COUNT(*) FROM IntegrationEffect WHERE state<>'confirmed'"
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='IntegrationSuperseded'").fetchone():
                        query += " AND (state='inflight' OR effect_key NOT IN (SELECT effect_key FROM IntegrationSuperseded))"
                    pending += conn.execute(query).fetchone()[0]
                return pending
            finally:
                conn.close()
        self.submit(read, success=success, failure=failure)
