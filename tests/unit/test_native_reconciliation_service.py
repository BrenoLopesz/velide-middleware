from types import SimpleNamespace
import json
import pytest
from PyQt5.QtCore import QCoreApplication

from api.velide_gateway import VelideGateway
from api.sync_journal import AuditPage, NativeReadPlan
from config import ApiConfig, NativeApiConfig, TargetSystem
from services.native_reconciliation_service import NativeReconciliationService
from workers.native_api_worker import NativeSignals


class DeferredJournal:
    """Release journal callbacks explicitly to exercise asynchronous boundaries."""

    def __init__(self):
        self.journal = SimpleNamespace(owns=lambda _: True)
        self.pending = []
        self.calls = []

    def submit(self, method, *args, success=None, failure=None):
        call = SimpleNamespace(
            method=method, args=args, success=success, failure=failure
        )
        self.pending.append(call)
        self.calls.append(call)

    def take(self, method):
        matching = [call for call in self.pending if call.method == method]
        assert len(matching) == 1
        self.pending.remove(matching[0])
        return matching[0]

    def complete(self, method, result):
        call = self.take(method)
        if method == "native_states":
            result = [dict(internal_id=value["externalOrderId"], remote_state=json.dumps(value),
                           last_error=None, payload=None) for value in call.args[0]]
        call.success(result)

    def count(self, method):
        return sum(call.method == method for call in self.calls)


@pytest.fixture
def reconciler(qtbot, monkeypatch):
    config = ApiConfig(
        velide_server="https://api.invalid/graphql",
        velide_websockets_server="wss://api.invalid/graphql",
        native=NativeApiConfig(
            merchant_id="00000000-0000-0000-0000-000000000001",
            connection_id="00000000-0000-0000-0000-000000000002",
            timezone="America/Sao_Paulo",
            reconcile_interval_ms=60_000,
        ),
    )
    gateway = VelideGateway(config, TargetSystem.FARMAX)
    gateway.update_token("fixture-token")
    workers = []

    def worker_factory(gateway, operation, *args):
        return SimpleNamespace(
            signals=NativeSignals(), operation=operation, args=args
        )

    monkeypatch.setattr(
        "services.native_reconciliation_service.NativeApiWorker", worker_factory
    )
    pool = SimpleNamespace(start=workers.append)
    monkeypatch.setattr(
        "services.native_reconciliation_service.QThreadPool.globalInstance",
        lambda: pool,
    )
    journal = DeferredJournal()
    service = NativeReconciliationService(gateway, journal, TargetSystem.FARMAX)
    errors, published = [], []
    service.sync_error.connect(errors.append)
    service.order_state.connect(lambda value: published.append(
        {key: item for key, item in value.items() if not key.startswith("_")}))
    harness = SimpleNamespace(
        service=service, journal=journal, gateway=gateway, workers=workers,
        errors=errors, published=published,
    )
    yield harness
    service.stop_service()
    QCoreApplication.processEvents()


def start(harness, bootstrapped=True):
    harness.service.start_service()
    harness.journal.complete(
        "bootstrap_status", {"after": "", "complete": bootstrapped}
    )


def load_orders(harness, count=1):
    harness.journal.complete("active_orders", NativeReadPlan([str(index) for index in range(count)]))
    return harness.workers[-1] if count else None


def state(revision):
    return {"externalOrderId": "0", "revision": str(revision), "error": None}


def complete_read(harness, worker, revision=1):
    worker.signals.result.emit([state(revision)])
    harness.journal.complete("native_states", [])


def test_ten_additions_during_audit_finish_page_then_read_only_changes(reconciler, qtbot):
    h = reconciler
    start(h)
    history = [f"old-{i:03}" for i in range(100)]
    audit = AuditPage(frozenset(history), history[-1], "old-999")
    h.journal.complete("active_orders", NativeReadPlan(["active"] + history, audit))
    additions = [f"new-{i}" for i in range(10)]
    for key in additions:
        h.service.invalidate_pending_reads(key)  # sending
        h.service.invalidate_pending_reads(key)  # durable acceptance
    assert len(h.workers) == 1
    for index in range(2):
        refs, = h.workers[index].args
        assert refs == (["active"] + history)[index * 100:(index + 1) * 100]
        h.workers[index].signals.result.emit([dict(state(1), externalOrderId=key) for key in refs])
        assert h.journal.calls[-1].args[-1] == (audit if index else None)
        h.journal.complete("native_states", [])
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    assert h.journal.calls[-1].args == (additions, [], False, False)
    h.journal.complete("active_orders", NativeReadPlan(additions))
    assert h.workers[-1].args == (additions,)
    h.workers[-1].signals.result.emit([dict(state(2), externalOrderId=key) for key in additions])
    h.journal.complete("native_states", [])
    assert len(h.published) == 111 and len(h.workers) == 3
    h.service.trigger_reconciliation()  # a reconnect doesn't buy another audit
    assert h.journal.calls[-1].args == ([], [], True, False)
    load_orders(h, count=0)
    h.service.timer.timeout.emit()
    assert h.journal.calls[-1].args == ([], [], True, True)


@pytest.mark.parametrize("phase", ["request", "commit"])
def test_changed_id_fenced_without_discarding_neighbor(reconciler, qtbot, phase):
    h = reconciler
    start(h)
    worker = load_orders(h, count=2)
    if phase == "request":
        h.service.invalidate_pending_reads("0")
    other = dict(state(1), externalOrderId="1")
    worker.signals.result.emit([state(1), other])
    if phase == "commit":
        h.service.invalidate_pending_reads("0")
    else:
        assert h.journal.calls[-1].args[0] == [other]
    h.journal.complete("native_states", [])
    assert h.published == [other]
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    assert h.journal.calls[-1].args == (["0"], [], False, False)
    complete_read(h, load_orders(h), revision=2)
    assert h.published == [other, state(2)]


def test_changed_and_job_hints_survive_failure_burst_and_reconnect(reconciler, qtbot, monkeypatch):
    h = reconciler
    start(h)
    load_orders(h, count=0)
    for _ in range(10):
        h.service.invalidate_pending_reads("0")
        h.service.job_changed("job")
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    assert h.journal.calls[-1].args == (["0"], ["job"], False, False)
    failed = load_orders(h)
    h.service.invalidate_pending_reads("0")
    monkeypatch.setattr("services.reconciliation_cooldown.random.randint", lambda low, high: high)
    failed.signals.failed.emit({"message": "offline"})
    deadline = h.service._cooldown.until
    assert h.service._refresh_timer.interval() == 75000
    h.gateway.update_token("replacement-token")
    for i in range(10):
        h.service.invalidate_pending_reads(str(i))
        h.service.trigger_reconciliation()
        h.service.job_changed("job-2")
    assert h.service._cooldown.until == deadline
    assert h.service._refresh_timer.interval() == 75000
    h.service._refresh_timer.stop()
    h.service._refresh_timer.timeout.emit()  # even an early timer cannot bypass it
    assert h.journal.count("active_orders") == 2
    h.service._cooldown.until = 0
    h.service._refresh_timer.stop()
    h.service._refresh_timer.timeout.emit()
    assert h.journal.calls[-1].args == ([str(i) for i in range(10)], ["job", "job-2"], True, False)
    assert h.errors == ["offline"]


def test_reconnect_mid_audit_reloads_hints_and_leaves_page_for_next_tick(reconciler, qtbot):
    h = reconciler
    start(h)
    audit = AuditPage(frozenset(["0"]), "0", "9")
    h.journal.complete("active_orders", NativeReadPlan(["0"], audit))
    old = h.workers[-1]
    h.service.invalidate_pending_reads("new")
    h.gateway.update_token("replacement-token")
    h.service.trigger_reconciliation()
    old.signals.result.emit([state(1)])
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    assert not h.published and not h.journal.count("native_states")
    assert h.journal.calls[-1].args == (["new"], [], True, False)
    load_orders(h, count=0)
    h.service.timer.timeout.emit()
    assert h.journal.calls[-1].args == ([], [], True, True)
    h.journal.complete("active_orders", NativeReadPlan(["0"], audit))
    complete_read(h, h.workers[-1], revision=2)
    assert h.journal.calls[-1].args[-1] == audit
    assert h.published == [state(2)]


@pytest.mark.parametrize("phase", ["active_orders", "order_states", "native_states"])
def test_refresh_burst_during_pass_runs_one_follow_up(reconciler, qtbot, phase):
    h = reconciler
    start(h)
    worker = None
    if phase != "active_orders":
        worker = load_orders(h)
    if phase == "native_states":
        worker.signals.result.emit([state(1)])

    for _ in range(20):
        h.service.trigger_reconciliation()
    assert h.journal.count("active_orders") == 1
    assert len(h.workers) <= 1

    if worker is None:
        worker = load_orders(h)
    if phase != "native_states":
        worker.signals.result.emit([state(1)])
    h.journal.complete("native_states", [])
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)

    complete_read(h, load_orders(h), revision=2)
    QCoreApplication.processEvents()
    assert h.journal.count("active_orders") == 2
    assert len(h.workers) == 2
    assert h.published == [state(1), state(2)]


def test_rejected_unknown_order_is_not_published(reconciler):
    h = reconciler
    start(h)
    load_orders(h).signals.result.emit([state(1)])
    h.journal.take("native_states").success([])
    assert h.published == []


def test_refresh_waits_for_all_batches_before_reloading(reconciler, qtbot):
    h = reconciler
    finished = []
    h.service.sync_finished.connect(finished.append)
    start(h)
    first = load_orders(h, count=101)
    h.service.trigger_reconciliation()
    complete_read(h, first)
    assert h.journal.count("active_orders") == 1
    assert len(h.workers) == 2
    assert h.workers[-1].args == (["100"],)
    assert not finished

    complete_read(h, h.workers[-1], revision=2)
    assert finished == [101]
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    load_orders(h, count=0)
    QCoreApplication.processEvents()
    assert h.journal.count("active_orders") == 2


def test_refresh_during_empty_order_lookup_is_retained(reconciler, qtbot):
    h = reconciler
    start(h)
    h.service.trigger_reconciliation()
    load_orders(h, count=0)
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)


@pytest.mark.parametrize(
    "phase",
    [
        "bootstrap_status", "active_orders", "order_states",
        "native_states", "bootstrap_progress",
    ],
)
def test_failure_retains_refresh_with_delayed_retry(reconciler, qtbot, phase):
    h = reconciler
    if phase == "bootstrap_status":
        h.service.start_service()
    else:
        start(h, bootstrapped=phase != "bootstrap_progress")
    if phase in ("order_states", "native_states"):
        worker = load_orders(h)
        if phase == "native_states":
            worker.signals.result.emit([state(1)])
    if phase == "bootstrap_progress":
        h.workers[-1].signals.result.emit([])
        h.journal.complete("native_states", [])

    for _ in range(20):
        h.service.trigger_reconciliation()
    if phase == "order_states":
        worker.signals.failed.emit({"message": "temporary failure"})
    else:
        h.journal.take(phase).failure("temporary failure")

    assert h.errors == ["temporary failure"]
    assert h.service._refresh_timer.isActive()
    interval = h.service.timer.interval()
    assert interval < h.service._refresh_timer.interval() <= interval * 1.25
    attempts = len(h.journal.calls) + len(h.workers)
    for _ in range(20):
        h.service.trigger_reconciliation()
        QCoreApplication.processEvents()
    assert len(h.journal.calls) + len(h.workers) == attempts

    # Fire the retry deterministically, without a wall-clock sleep.
    h.service._cooldown.until = 0
    h.service._refresh_timer.stop()
    h.service._refresh_timer.timeout.emit()
    qtbot.waitUntil(
        lambda: len(h.journal.calls) + len(h.workers) == attempts + 1
    )


@pytest.mark.parametrize("invalidate", ["mutation", "gateway"])
@pytest.mark.parametrize("outcome", ["result", "failed"])
def test_invalidated_read_drains_before_fresh_pass(
    reconciler, qtbot, invalidate, outcome
):
    h = reconciler
    start(h)
    old = load_orders(h)
    if invalidate == "mutation":
        h.service.invalidate_pending_reads()
    else:
        h.gateway.update_token("replacement-token")
        h.service.trigger_reconciliation()
    QCoreApplication.processEvents()
    assert h.journal.count("active_orders") == 1
    assert len(h.workers) == 1

    if outcome == "result":
        old.signals.result.emit([state(1)])
    else:
        old.signals.failed.emit({"message": "retired session"})
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    assert h.journal.count("native_states") == 0
    assert h.errors == []

    complete_read(h, load_orders(h), revision=2)
    QCoreApplication.processEvents()
    assert h.published == [state(2)]
    assert h.journal.count("active_orders") == 2


@pytest.mark.parametrize("phase", ["active_orders", "order_states", "native_states"])
@pytest.mark.parametrize("outcome", ["result", "failed"])
def test_old_callbacks_cannot_release_restarted_pass(
    reconciler, qtbot, phase, outcome
):
    h = reconciler
    start(h)
    if phase == "order_states":
        old = load_orders(h)
    else:
        if phase == "native_states":
            load_orders(h).signals.result.emit([state(1)])
        old = h.journal.take(phase)

    h.service.stop_service()
    start(h)
    if phase == "order_states":
        if outcome == "result":
            old.signals.result.emit([state(1)])
        else:
            old.signals.failed.emit({"message": "old failure"})
    elif outcome == "result":
        old.success([])
    else:
        old.failure("old failure")

    h.service.trigger_reconciliation()
    QCoreApplication.processEvents()
    assert h.errors == []
    assert h.published == []
    assert h.journal.count("active_orders") == 2

    complete_read(h, load_orders(h), revision=2)
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 3)
    assert h.published == [state(2)]


@pytest.mark.parametrize("failed", [False, True])
def test_stop_cancels_queued_follow_up(reconciler, failed):
    h = reconciler
    start(h)
    worker = load_orders(h)
    h.service.trigger_reconciliation()
    if failed:
        worker.signals.failed.emit({"message": "temporary failure"})
    else:
        complete_read(h, worker)
    h.service.stop_service()
    QCoreApplication.processEvents()
    assert h.journal.count("active_orders") == 1

    start(h)
    QCoreApplication.processEvents()
    if failed:
        assert h.journal.count("active_orders") == 1
        h.service._cooldown.until = 0
        h.service._refresh_timer.stop()
        h.service._refresh_timer.timeout.emit()
    assert h.journal.count("active_orders") == 2


def test_gateway_change_before_journal_callback_discards_old_response(
    reconciler, qtbot
):
    h = reconciler
    start(h)
    old = h.journal.take("active_orders")
    h.gateway.update_token("replacement-token")
    old.success([{"internal_id": "old-order"}])
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    assert h.workers == []
    complete_read(h, load_orders(h), revision=2)
    assert h.published == [state(2)]


def test_scope_change_pauses_work_until_gateway_is_ready(reconciler, qtbot):
    h = reconciler
    start(h)
    old = load_orders(h)
    original = h.gateway.config.native.connection_id
    h.gateway.config.native.connection_id = (
        "00000000-0000-0000-0000-000000000003"
    )
    old.signals.result.emit([state(1)])
    QCoreApplication.processEvents()
    assert h.journal.count("native_states") == 0
    assert h.journal.count("active_orders") == 1

    h.gateway.config.native.connection_id = original
    h.service.trigger_reconciliation()
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 2)
    complete_read(h, load_orders(h), revision=2)
    assert h.published == [state(2)]


def test_bootstrap_refreshes_preserve_pagination_and_initial_audit(
    reconciler, qtbot
):
    h = reconciler
    start(h, bootstrapped=False)
    assert h.workers[0].operation == "list_orders"
    assert h.workers[0].args == ("",)
    for _ in range(20):
        h.service.trigger_reconciliation()
    page = [{"externalOrderId": str(index)} for index in range(100)]
    h.workers[0].signals.result.emit(page)
    h.journal.complete("native_states", [])
    checkpoint = h.journal.take("bootstrap_progress")
    assert checkpoint.args == ("99", False)
    checkpoint.success(None)
    qtbot.waitUntil(lambda: len(h.workers) == 2)
    assert h.workers[1].operation == "list_orders"
    assert h.workers[1].args == ("99",)

    h.service.trigger_reconciliation()
    h.workers[1].signals.result.emit([])
    h.journal.complete("native_states", [])
    checkpoint = h.journal.take("bootstrap_progress")
    assert checkpoint.args == ("99", True)
    checkpoint.success(None)
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 1)
    load_orders(h, count=0)
    QCoreApplication.processEvents()
    assert len(h.workers) == 2
    assert h.journal.count("active_orders") == 1


def test_recovery_waits_for_durable_checkpoint_and_retries_failed_save(reconciler, qtbot):
    h = reconciler
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h, bootstrapped=False)
    h.workers[-1].signals.result.emit([])
    h.journal.complete("native_states", [])
    h.service.ensure_recovered()
    assert not recovered and not h.service._bootstrapped
    h.journal.take("bootstrap_progress").failure("checkpoint unavailable")
    h.service.ensure_recovered()
    assert not recovered and not h.service._bootstrapped

    h.service._cooldown.until = 0
    h.service._refresh_timer.stop()
    h.service._refresh_timer.timeout.emit()
    assert h.workers[-1].operation == "list_orders"
    h.workers[-1].signals.result.emit([])
    h.journal.complete("native_states", [])
    assert not recovered
    h.journal.complete("bootstrap_progress", None)
    assert recovered == [True]
    qtbot.waitUntil(lambda: h.journal.count("active_orders") == 1)


@pytest.mark.parametrize("invalidate", ["mutation", "gateway"])
def test_invalidated_checkpoint_recovers_durable_boundary_before_ready(reconciler, qtbot, invalidate):
    h = reconciler
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h, bootstrapped=False)
    h.workers[-1].signals.result.emit([])
    h.journal.complete("native_states", [])
    checkpoint = h.journal.take("bootstrap_progress")
    if invalidate == "mutation":
        h.service.invalidate_pending_reads()
    else:
        h.gateway.update_token("refreshed")
        h.service.trigger_reconciliation()
    assert len(h.workers) == 1
    checkpoint.success(None)
    assert not recovered and not h.service._initialized
    qtbot.waitUntil(lambda: h.journal.count("bootstrap_status") == 2)
    h.journal.complete("bootstrap_status", {"after": "", "complete": True})
    assert recovered == [True]
    assert h.journal.count("active_orders") == 1


def test_retired_checkpoint_cannot_reset_restarted_recovery(reconciler):
    h = reconciler
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h, bootstrapped=False)
    h.workers[-1].signals.result.emit([])
    h.journal.complete("native_states", [])
    old = h.journal.take("bootstrap_progress")
    h.service.stop_service()
    start(h)
    ticket = h.service._active_ticket
    old.success(None)
    assert h.service._initialized and h.service._bootstrapped
    assert h.service._active_ticket == ticket and h.service._busy
    assert recovered == [True]


def test_recovery_listener_cannot_release_replacement_pass(reconciler):
    h = reconciler
    def restart():
        h.service.stop_service()
        start(h, bootstrapped=False)
    h.service.recovery_ready.connect(restart)
    start(h, bootstrapped=False)
    h.workers[-1].signals.result.emit([])
    h.journal.complete("native_states", [])
    h.journal.complete("bootstrap_progress", None)
    assert len(h.workers) == 2
    assert h.workers[-1].operation == "list_orders"
    assert h.service._busy and h.service._active_ticket is not None
    assert not h.service._refresh_timer.isActive()
    assert not h.service._bootstrapped


@pytest.mark.parametrize("phase", ["order_states", "bootstrap_progress"])
def test_rollout_pause_stops_feed_and_fences_old_callbacks(reconciler, qtbot, phase):
    h = reconciler
    feed = []
    recovered = []
    h.service.change_feed = SimpleNamespace(
        start=lambda: feed.append("start"), stop=lambda: feed.append("stop"),
        busy=False, pending=False, generation=1)
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h, bootstrapped=phase == "order_states")
    if phase == "order_states":
        h.journal.complete("native_recovery_ready", True)
        old = load_orders(h)
    else:
        h.workers[-1].signals.result.emit([])
        h.journal.complete("native_states", [])
        old = h.journal.take("bootstrap_progress")
    before = len(recovered)
    h.service.pause_for_rollout()
    h.service.pause_for_rollout()
    h.service.invalidate_pending_reads()
    h.service.trigger_reconciliation()
    h.service.ensure_recovered()
    h.service.start_service()
    if phase == "order_states":
        old.signals.result.emit([state(1)])
    else:
        old.success(None)
    QCoreApplication.processEvents()
    assert feed == ["start", "stop"]
    assert not h.service._running and not h.service._refresh_timer.isActive()
    assert len(recovered) == before and not h.published
    h.service.resume_after_rollout()
    h.journal.complete("bootstrap_status", {"after": "", "complete": True})
    h.journal.complete("native_recovery_ready", True)
    assert feed == ["start", "stop", "start"]
    assert len(recovered) == before + 1
    complete_read(h, load_orders(h), revision=2)
    qtbot.waitUntil(lambda: h.published == [state(2)])


def attach_feed(h):
    h.service.change_feed = SimpleNamespace(
        start=lambda: None, stop=lambda: None,
        busy=False, pending=False, generation=1)


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_retired_readiness_callback_cannot_open_or_release_restarted_pass(reconciler, outcome):
    h = reconciler
    attach_feed(h)
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h)
    old = h.journal.take("native_recovery_ready")
    h.service.stop_service()
    start(h)
    ticket = h.service._active_ticket
    if outcome == "success":
        old.success(True)
    else:
        old.failure("retired")
    assert not recovered and not h.errors
    assert h.service._busy and h.service._active_ticket == ticket
    h.journal.complete("native_recovery_ready", True)
    assert recovered == [True]


def test_feed_progress_supersedes_pending_readiness_result(reconciler):
    h = reconciler
    attach_feed(h)
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h)
    old = h.journal.take("native_recovery_ready")
    h.service.check_recovery()  # A feed cycle committed after the old snapshot.
    old.success(True)
    assert not recovered
    assert h.journal.count("native_recovery_ready") == 2
    h.journal.complete("native_recovery_ready", False)
    assert not recovered
    h.service.check_recovery()
    h.journal.complete("native_recovery_ready", True)
    assert recovered == [True]
    h.service.check_recovery()
    assert h.journal.count("native_recovery_ready") == 3


def test_readiness_reannouncement_rechecks_feed_and_durable_state(reconciler):
    h = reconciler
    attach_feed(h)
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h)
    h.journal.complete("native_recovery_ready", True)
    h.service.change_feed.busy = True
    h.service.ensure_recovered()
    assert recovered == [True]
    assert h.journal.count("native_recovery_ready") == 1
    h.service.change_feed.busy = False
    h.service.check_recovery()
    h.journal.complete("native_recovery_ready", False)
    assert recovered == [True]
    h.service.check_recovery()
    h.journal.complete("native_recovery_ready", True)
    assert recovered == [True, True]


def test_readiness_failure_backs_off_without_releasing_scheduler(reconciler, monkeypatch):
    h = reconciler
    attach_feed(h)
    start(h)
    ticket = h.service._active_ticket
    for _ in range(20):
        h.service.check_recovery()
    h.journal.take("native_recovery_ready").failure("storage unavailable")
    assert h.errors == ["storage unavailable"]
    assert h.service._busy and h.service._active_ticket == ticket
    for _ in range(20):
        h.service.check_recovery()
    assert h.journal.count("native_recovery_ready") == 1
    monkeypatch.setattr("services.native_reconciliation_service.time.monotonic",
                        lambda: h.service._recovery_retry_after + 1)
    h.service.check_recovery()
    assert h.journal.count("native_recovery_ready") == 2


def test_feed_readiness_listener_can_pause_before_old_pass_continues(reconciler):
    h = reconciler
    attach_feed(h)
    h.service.recovery_ready.connect(h.service.pause_for_rollout)
    start(h)
    h.journal.complete("native_recovery_ready", True)
    assert h.service._rollout_paused and not h.service._running
    assert not h.service._refresh_timer.isActive()
    h.journal.take("active_orders").success([])
    assert not h.service._busy and not h.service._refresh_timer.isActive()


@pytest.mark.parametrize("invalidate", ["mutation", "gateway"])
@pytest.mark.parametrize("outcome", ["ready", "failed"])
def test_invalidated_readiness_result_rechecks_without_releasing_pass(reconciler, invalidate, outcome):
    h = reconciler
    attach_feed(h)
    recovered = []
    h.service.recovery_ready.connect(lambda: recovered.append(True))
    start(h)
    old = h.journal.take("native_recovery_ready")
    ticket = h.service._active_ticket
    if invalidate == "mutation":
        h.service.invalidate_pending_reads()
    else:
        h.gateway.update_token("replacement")
    if outcome == "ready":
        old.success(True)
    else:
        old.failure("retired")
    assert not recovered and not h.errors
    assert h.service._busy and h.service._active_ticket == ticket
    h.journal.complete("native_recovery_ready", False)
    assert not recovered
