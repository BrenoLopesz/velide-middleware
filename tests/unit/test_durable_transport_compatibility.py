import json
from unittest.mock import MagicMock

import httpx
import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont

from api.sqlite_manager import DeliveryStatus, SQLiteManager
from api.sync_journal import SyncJournal
from api.velide_gateway import VelideGateway
from config import ApiConfig, NativeApiConfig, TargetSystem
from models.velide_delivery_models import Order
from services.durable_delivery_dispatcher import DurableDeliveryDispatcher
from utils.log_messages import humanize_error
from workers.legacy_sync_worker import LegacySyncWorker
from workers.native_api_worker import NativeApiWorker


class ImmediateJournal:
    """Real SQLite transactions, with explicit callback timing and no GUI race."""
    def __init__(self, path, scope):
        self.journal = SyncJournal(str(path), scope)
        self.calls, self.errors = [], []

    def submit(self, method, *args, success=None, failure=None):
        self.calls.append((method, args))
        try:
            result = getattr(self.journal, method)(*args)
        except Exception as error:
            self.errors.append(error)
            if failure:
                failure(str(error))
            else:
                raise
        else:
            if success:
                success(result)


class ControlledPool:
    def __init__(self):
        self.jobs = []

    def start(self, job):
        self.jobs.append(job)

    def run_next(self):
        job = self.jobs.pop(0)
        job.run()
        return job


@pytest.fixture
def stack(tmp_path, qtbot, monkeypatch):
    pool = ControlledPool()
    monkeypatch.setattr("services.durable_delivery_dispatcher.QThreadPool.globalInstance", lambda: pool)
    settings = ApiConfig(velide_server="https://dispatch.invalid/graphql",
        velide_websockets_server="wss://dispatch.invalid/graphql", add_delivery_max_retries=3,
        add_delivery_initial_delay=0.25, add_delivery_backoff_factor=3)
    gateway = VelideGateway(settings, TargetSystem.CDS)
    gateway.update_token("Bearer installed-token")
    journal = ImmediateJournal(tmp_path / "legacy.db", settings.velide_server + "|CDS")
    dispatchers = []
    def create():
        dispatcher = DurableDeliveryDispatcher(gateway, journal)
        dispatchers.append(dispatcher)
        return dispatcher
    yield gateway, journal, pool, create
    for dispatcher in dispatchers:
        dispatcher.stop()


def source():
    return Order(internal_id="order-123", customerName="João", address="Rua A, 1",
                 createdAt="2026-11-13T12:00:00-03:00", neighbourhood="Centro")


def transport(monkeypatch, handle):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))


def add_response(external="remote-123"):
    return httpx.Response(200, json={"data": {"addDeliveryFromIntegration": {
        "id": external, "createdAt": "2026-11-13T15:00:00Z"}}})


ADDRESS_ERROR = {
    "message": "Não foi possível encontrar um endereço válido.",
    "locations": [{"line": 12, "column": 13}],
    "path": ["addDeliveryFromIntegration"],
    "extensions": {"code": "INTERNAL_SERVER_ERROR"},
}


def test_explicit_correction_reaches_http_once_with_the_original_key(tmp_path, farmax_stack, qtbot, monkeypatch, caplog):
    from sqlalchemy import text
    from connectors.farmax.farmax_mapper import FarmaxMapper
    repo, engine = farmax_stack
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S', CD_ENTREGADOR=NULL, HORA_SAIDA=NULL"))
    pool = ControlledPool()
    monkeypatch.setattr("services.durable_delivery_dispatcher.QThreadPool.globalInstance", lambda: pool)
    config = ApiConfig(velide_server="https://dispatch.invalid/graphql", velide_websockets_server="wss://dispatch.invalid/graphql")
    gateway = VelideGateway(config, TargetSystem.FARMAX)
    gateway.update_token("fixture")
    store = ImmediateJournal(tmp_path / "case.db", config.velide_server + "|Farmax")
    requests = []

    def handle(request):
        requests.append(json.loads(request.content)["variables"])
        if len(requests) == 1:
            return httpx.Response(200, json={"errors": [ADDRESS_ERROR], "data": None})
        return add_response()

    transport(monkeypatch, handle)
    dispatcher = DurableDeliveryDispatcher(gateway, store)
    dispatcher.start()
    try:
        dispatcher.queue_add("123", FarmaxMapper.to_order(repo.fetch_deliveries_by_id((123,))[0]))
        pool.run_next()
        assert not pool.jobs
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET TEMPENDERECO='Rua Nova, 52'"))
        preview = store.journal.reread_address("123", 1, repo)
        store.journal.reread_address("123", 1, repo, preview)
        dispatcher._pump()
        dispatcher._pump()
        pool.run_next()
        assert not pool.jobs
        assert [request["address"] for request in requests] == ["Rua A, 1", "Rua Nova, 52"]
        assert requests[0]["timestamp"] == requests[1]["timestamp"]
        assert requests[0]["idempotencyKey"] == requests[1]["idempotencyKey"] == "123"
        assert store.journal.address_history()[0]["case_state"] == "LINKED"
        assert "Rua Nova" not in caplog.text
    finally:
        dispatcher.stop()


@pytest.mark.parametrize("body", [{"errors": [ADDRESS_ERROR], "data": None}, {"errors": [ADDRESS_ERROR]}])
def test_legacy_address_rejection_waits_for_explicit_retry_across_restart(stack, monkeypatch, body):
    _, journal, pool, create = stack
    requests, failures = [], []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=body) if len(requests) == 1 else add_response()

    transport(monkeypatch, handle)
    dispatcher = create()
    dispatcher.task_failed.connect(lambda *args: failures.append(args))
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    row = journal.journal.get_order("order-123")
    assert row["submission"] == "NEEDS_REVIEW" and row["attempts"] == 1
    assert failures == [("order-123", humanize_error(row["last_error"]))]
    assert failures[0][1].startswith(ADDRESS_ERROR["message"])
    assert not row["external_id"] and row["cancellation"] == "NONE"
    dispatcher.stop()
    journal.journal = SyncJournal(journal.journal.path, journal.journal.scope)
    restarted = create()
    restarted.start()
    restarted._pump()
    assert not pool.jobs and len(requests) == 1
    journal.journal.retry_work("order-123")
    restarted._pump()
    pool.run_next()
    assert len(requests) == 2 and requests[1] == requests[0]
    assert journal.journal.get_order("order-123")["external_id"] == "remote-123"


@pytest.mark.parametrize("details_first", [True, False])
def test_farmax_dashboard_omits_rejected_addresses_and_keeps_monitoring(
        tmp_path, qtbot, monkeypatch, farmax_stack, details_first):
    from sqlalchemy import text
    from config import FarmaxConfig
    from connectors.farmax.farmax_repository import FarmaxRepository
    from connectors.farmax.cancellation import cancellation_progress
    from connectors.farmax.farmax_mapper import FarmaxMapper
    from presenters.dashboard_presenter import DashboardPresenter
    from repositories.deliveries_repository import DeliveryRepository
    from services.deliveries_service import DeliveriesService
    from services.strategies.farmax_strategy import FarmaxStrategy
    from services.tracking_persistence_service import TrackingPersistenceService
    from visual.screens.dashboard_screen import DashboardScreen

    pool = ControlledPool()
    monkeypatch.setattr("services.durable_delivery_dispatcher.QThreadPool.globalInstance", lambda: pool)
    config = ApiConfig(velide_server="https://dispatch.invalid/graphql",
                       velide_websockets_server="wss://dispatch.invalid/graphql")
    gateway = VelideGateway(config, TargetSystem.FARMAX)
    gateway.update_token("Bearer fixture")
    path, scope = tmp_path / "farmax.db", config.velide_server + "|Farmax"
    requests = []

    def handle(request):
        key = json.loads(request.content)["variables"]["idempotencyKey"]
        requests.append(key)
        if key in {"123", "125", "127"}:
            return httpx.Response(200, json={"errors": [ADDRESS_ERROR], "data": None})
        return add_response("remote-" + key)

    transport(monkeypatch, handle)
    repo, engine = farmax_stack
    details, = repo.fetch_deliveries_by_id((123,), pending_only=False)
    original = DurableDeliveryDispatcher(gateway, ImmediateJournal(path, scope))
    original.journal.journal.bind_farmax_branch("1")
    original.start()
    original.queue_add("123", FarmaxMapper.to_order(details))
    pool.run_next()
    original.queue_add("127", source())
    pool.run_next()
    original.request_cancel("127")
    original.stop()
    rejected = original.journal.journal.get_order("123")
    assert rejected["submission"] == "NEEDS_REVIEW" and rejected["attempts"] == 1
    with SQLiteManager(str(path)) as db:
        assert db.add_delivery_mapping("remote-124", "124", DeliveryStatus.IN_PROGRESS)
        mappings = db.get_all_deliveries()

    store = ImmediateJournal(path, scope)
    tracking = TrackingPersistenceService(MagicMock(), journal=store)
    tracking._on_initial_data_loaded(mappings)
    tracking._cleanup_service.stop_routine()
    assert set(tracking.get_active_monitored_ids()) == {123, 124, 127}
    assert not tracking.reserve_id("123.0")
    farmax = FarmaxConfig(host="fixture", file="test", user="user", password="test")
    store.journal.source_timezone = farmax.timezone
    repo = FarmaxRepository(engine, store.journal)
    strategy = FarmaxStrategy(farmax, repo, tracking, MagicMock(), MagicMock(), MagicMock())
    service = DeliveriesService(gateway, config, TargetSystem.FARMAX, DeliveryRepository(), store)
    service.set_strategy(strategy)
    monkeypatch.setattr("visual.fonts.fonts", {"regular_small": QFont()})
    dashboard = DashboardScreen()
    qtbot.addWidget(dashboard)
    services = MagicMock(deliveries=service, tracking_persistence=tracking)
    _presenter = DashboardPresenter(MagicMock(dashboard_screen=dashboard), services, MagicMock(), strategy)
    view = dashboard.deliveries_table
    table = view.model()
    shown, failures = [], []
    service.delivery_acknowledged.connect(lambda key, order: shown.append(key))
    service.delivery_failed.connect(lambda key, error: failures.append(key))

    def visible():
        return {table.data(table.index(i, 0), Qt.UserRole): table.data(table.index(i, 1))
                for i in range(table.rowCount())}

    batch = [details.model_copy(update={"address": "Rua B, 2"}), details.model_copy(update={"sale_id": 124.0})]
    try:
        if details_first:
            strategy._on_restoration_details_fetched(batch)
        service._dispatcher.start()
        if not details_first:
            strategy._on_restoration_details_fetched(batch)
        service._dispatcher._pump()
        assert "123" not in shown  # No transient row, even when Farmax finishes first.
        assert visible() == {"124": "Em Rota", "127": "Rever cancel."}
        assert not pool.jobs and requests == ["123", "127"]
        assert store.journal.get_order("123") == rejected

        # Reject a live order while another is queued behind it. Removing a row
        # must not redirect subsequent updates or context-menu actions.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE ENTREGAS ADD ENDERECO TEXT"))
            conn.execute(text("ALTER TABLE ENTREGAS ADD REFERENCIA TEXT"))
            conn.execute(text("ALTER TABLE VENDAS ADD TEMPBAIRRO TEXT"))
            for key in (125, 126):
                conn.execute(text("""INSERT INTO ENTREGAS(CD_VENDA,CD_FILIAL,CD_CLIENTE,NOME,BAIRRO,DATA,
                    STATUS,ENDERECO,REFERENCIA) VALUES(:key,1,10,'Fixture','Centro','2025-11-11','S',
                    'Rua A, 1','Near square')"""), {"key": key})
                conn.execute(text("""INSERT INTO VENDAS(CD_VENDA,CD_FILIAL,CD_CLIENTE,ID_PRODUTO,ORDEM,DATA_CAIXA,
                    HORA,TEMPENDERECO,TEMPREFERENCIA,TEMPBAIRRO,STATUS,CONCLUIDO,ENTREGA,TIPO_VENDA)
                    VALUES(:key,1,10,101,1,'2025-11-11','11:00:00','Rua A, 1','Near square','Centro','S','S','S','V')"""),
                    {"key": key})
                conn.execute(text("INSERT INTO DELIVERYLOG VALUES(:key,:key,'INSERT','2025-11-11 11:00:00')"),
                             {"key": key})
        for key in ("125", "126"):
            assert tracking.reserve_id(key)
            live, = repo.fetch_deliveries_by_id((int(key),))
            strategy.order_normalized.emit(FarmaxMapper.to_order(live))
        assert visible()["125"] == "Enviando..."
        retries = []
        view.retry_requested.connect(retries.append)

        def reject_while_menu_open(menu, position):
            pool.run_next()
            return menu.actions()[0]

        monkeypatch.setattr("visual.components.deliveries_table.QMenu.exec_", reject_while_menu_open)
        view._retry_menu(view.visualRect(table.index(2, 1)).center())
        assert not retries
        assert "125" not in visible() and failures == ["125"]
        assert table.data(table.index(2, 1), Qt.UserRole) == "126"
        assert store.journal.get_order("125")["submission"] == "NEEDS_REVIEW"
        assert not tracking.reserve_id("125")
        pool.run_next()
        assert not pool.jobs and requests == ["123", "127", "125", "126"]
        assert visible() == {"124": "Em Rota", "127": "Rever cancel.", "126": "No Velide"}
        assert store.journal.get_order("126")["external_id"] == "remote-126"

        # A later Farmax cancellation is a separate conflict. Show it immediately,
        # without replaying the rejected ADD or attempting a DELETE.
        strategy._listening = True
        with engine.begin() as conn:
            conn.execute(text("UPDATE VENDAS SET STATUS='C' WHERE CD_VENDA=123"))
        progress = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
        for _ in range(2):
            strategy._source_progress("123", progress)
        service._dispatcher._pump()
        assert store.journal.get_order("123")["cancellation"] == "CONFLICT"
        assert visible()["123"] == "Rever cancel." and shown.count("123") == 1
        assert not pool.jobs and requests == ["123", "127", "125", "126"]
    finally:
        service.stop_listening()


def test_cancelling_a_rejected_address_never_creates_a_delivery(stack, monkeypatch):
    _, journal, pool, create = stack
    transport(monkeypatch, lambda _: httpx.Response(200, json={"errors": [ADDRESS_ERROR], "data": None}))
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    dispatcher.request_cancel("order-123")
    row = journal.journal.get_order("order-123")
    assert row["cancellation"] == "CONFLICT" and row["attempts"] == 1
    with pytest.raises(ValueError, match="cancelamento"):
        journal.journal.retry_work("order-123")
    assert not pool.jobs


@pytest.mark.parametrize("body", [
    {"errors": [dict(ADDRESS_ERROR, message="Service unavailable")], "data": None},
    {"errors": [dict(ADDRESS_ERROR, path=["deleteDelivery"])], "data": None},
    {"errors": [dict(ADDRESS_ERROR, extensions=dict(ADDRESS_ERROR["extensions"], retryable=True))]},
    {"errors": [ADDRESS_ERROR, {"message": "Timeout"}], "data": None},
    {"errors": [ADDRESS_ERROR], "data": add_response().json()["data"]},
    {"errors": [], "data": None}, {"errors": [None]}, {},
])
def test_ambiguous_graphql_response_retries_frozen_request(stack, monkeypatch, body):
    _, journal, pool, create = stack
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=body) if len(requests) == 1 else add_response()

    transport(monkeypatch, handle)
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    row = journal.journal.get_order("order-123")
    assert row["submission"] == "RETRY" and row["external_id"] is None
    monkeypatch.setattr("api.sync_journal.time.time", lambda: row["retry_at"] + 1)
    dispatcher._pump()
    pool.run_next()
    assert len(requests) == 2 and requests[0] == requests[1]
    assert journal.journal.get_order("order-123")["submission"] == "IMPORTED"


def test_legacy_import_is_automatic_and_mapping_commits_before_success(stack, monkeypatch):
    gateway, journal, pool, create = stack
    calls, successes = [], []
    transport(monkeypatch, lambda request: calls.append(request) or add_response())
    dispatcher = create()
    dispatcher.delivery_success.connect(lambda *result: successes.append((result, journal.journal.get_order(result[0]))))
    dispatcher.start()
    assert dispatcher._authorized and not pool.jobs  # No native/store-ID request.
    dispatcher.queue_add(source().internal_id, source())
    assert isinstance(pool.jobs[0], LegacySyncWorker)
    assert journal.journal.get_order(source().internal_id)["external_id"] is None
    pool.run_next()
    assert not journal.errors
    assert successes[0][0] == ("order-123", "remote-123")
    assert successes[0][1]["external_id"] == "remote-123"
    with SQLiteManager(journal.journal.path) as database:
        assert database.get_delivery_by_internal_id("order-123")[0] == "remote-123"
    assert len(calls) == 1
    body = json.loads(calls[0].content)
    assert "addDeliveryFromIntegration" in body["query"]
    assert body["variables"]["idempotencyKey"] == "order-123"
    assert body["variables"]["timestamp"] == 1794582000000


def test_uncertain_legacy_cancel_restarts_replays_same_add_then_deletes(stack, monkeypatch):
    gateway, journal, pool, create = stack
    calls, server = [], {}
    def handle(request):
        body = json.loads(request.content)
        calls.append(body)
        if "addDeliveryFromIntegration" in body["query"]:
            key = body["variables"]["idempotencyKey"]
            server.setdefault(key, "remote-123")
            if len(calls) == 1:
                raise httpx.ReadTimeout("Response lost after creation", request=request)
            return add_response(server[key])
        assert body["variables"] == {"deliveryId": "remote-123"}
        return httpx.Response(200, json={"data": {"deleteDelivery": True}})
    transport(monkeypatch, handle)
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    row = journal.journal.get_order("order-123")
    assert row["external_id"] is None and row["submission"] == "RETRY"
    frozen = row["request"]
    dispatcher.stop()
    journal.journal.cancel("order-123")
    assert journal.journal.get_order("order-123")["cancellation"] == "REQUESTED"
    monkeypatch.setattr("api.sync_journal.time.time", lambda: row["retry_at"] + 1)
    restarted = create()
    deleted = []
    restarted.deletion_success.connect(lambda *result: deleted.append(result))
    restarted.start()
    assert pool.jobs[0].operation == "ADD"
    pool.run_next()
    assert pool.jobs[0].operation == "DELETE"
    assert not deleted
    pool.run_next()
    assert deleted == [("order-123", "remote-123")]
    assert len(server) == 1 and calls[0] == calls[1]
    assert journal.journal.get_order("order-123")["request"] == frozen
    assert journal.journal.get_order("order-123")["cancellation"] == "ACKNOWLEDGED"
    assert not journal.errors


def test_configured_retry_budget_and_delays_are_persisted_once_per_http_attempt(stack, monkeypatch):
    gateway, journal, pool, create = stack
    calls, now = [], [1000.0]
    monkeypatch.setattr("api.sync_journal.time.time", lambda: now[0])
    def unavailable(request):
        calls.append(request)
        raise httpx.ReadTimeout("Response lost", request=request)
    transport(monkeypatch, unavailable)
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    for attempt, delay in ((1, 0.25), (2, 0.75), (3, None)):
        assert len(pool.jobs) == 1
        pool.run_next()
        row = journal.journal.get_order("order-123")
        assert len(calls) == attempt
        assert not journal.errors
        failed = [args for method, args in journal.calls if method == "failed"][-1]
        assert failed[4:] == (3, 0.25, 3.0, "TRANSPORT_ERROR")
        if delay is not None:
            assert row["retry_at"] == pytest.approx(now[0] + delay)
            dispatcher._pump()
            assert not pool.jobs
            now[0] = row["retry_at"] + 0.001
            dispatcher._pump()
        else:
            assert row["submission"] == "NEEDS_REVIEW"
            now[0] += 1000
            dispatcher._pump()
            assert not pool.jobs


def test_delete_gets_its_own_retry_budget_after_successful_import(stack, monkeypatch):
    gateway, journal, pool, create = stack
    deletes, now = [], [1000.0]
    monkeypatch.setattr("api.sync_journal.time.time", lambda: now[0])
    def handle(request):
        if "addDeliveryFromIntegration" in json.loads(request.content)["query"]:
            return add_response()
        deletes.append(request)
        raise httpx.ReadTimeout("Delete response lost", request=request)
    transport(monkeypatch, handle)
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    dispatcher.request_cancel("order-123")
    for count, delay in ((1, 0.25), (2, 0.75), (3, None)):
        assert len(pool.jobs) == 1
        pool.run_next()
        assert len(deletes) == count
        row = journal.journal.get_order("order-123")
        assert row["cancellation"] != "ACKNOWLEDGED"
        if delay is not None:
            assert row["retry_at"] == pytest.approx(now[0] + delay)
            now[0] = row["retry_at"] + 0.001
            dispatcher._pump()
        else:
            assert row["cancellation"] == "CONFLICT"
            assert not pool.jobs


def test_stopping_before_scheduled_worker_sends_cannot_create_an_unwanted_order(stack, monkeypatch):
    gateway, journal, pool, create = stack
    calls = []
    transport(monkeypatch, lambda request: calls.append(request) or add_response())
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    dispatcher.stop()
    gateway.invalidate_session()
    pool.run_next()
    assert not calls
    assert journal.journal.get_order("order-123")["external_id"] is None


def test_cancellation_recovers_an_exhausted_uncertain_legacy_submission(stack, monkeypatch):
    gateway, journal, pool, create = stack
    gateway.config.add_delivery_max_retries = 1
    calls = []
    def handle(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            raise httpx.ReadTimeout("Created remotely, response lost", request=request)
        if "addDeliveryFromIntegration" in body["query"]:
            return add_response()
        return httpx.Response(200, json={"data": {"deleteDelivery": True}})
    transport(monkeypatch, handle)
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    assert journal.journal.get_order("order-123")["submission"] == "NEEDS_REVIEW"
    dispatcher.request_cancel("order-123")
    # A cancellation starts a separate recovery budget, keeping the original key.
    assert pool.jobs[0].operation == "ADD"
    pool.run_next()
    assert pool.jobs[0].operation == "DELETE"
    pool.run_next()
    assert calls[0] == calls[1]
    assert journal.journal.get_order("order-123")["cancellation"] == "ACKNOWLEDGED"


@pytest.mark.parametrize("reply,expected", [(False, "CONFLICT"), (None, "REQUESTED"), ("false", "REQUESTED")])
def test_only_explicit_false_parks_legacy_cancel_for_review(stack, monkeypatch, reply, expected):
    _, journal, pool, create = stack
    calls = []
    transport(monkeypatch, lambda req: calls.append(req) or httpx.Response(200, json={"data": {"deleteDelivery": reply}}))
    dispatcher = create()
    deleted = []
    dispatcher.deletion_success.connect(lambda *args: deleted.append(args))
    dispatcher.start()
    dispatcher.request_cancel("order-123", "remote-123")
    pool.run_next()
    row = journal.journal.get_order("order-123")
    assert row["cancellation"] == expected and row["external_id"] == "remote-123"
    assert not deleted
    if reply is False:
        dispatcher.stop()
        restarted = create()
        restarted.start()
        restarted.request_cancel("order-123", "remote-123")
        assert not pool.jobs and len(calls) == 1
        journal.journal.retry_work("order-123")
        restarted._pump()
        assert pool.jobs[0].operation == "DELETE"


def test_active_route_deferral_keeps_intent_without_exhausting_transport_budget(stack):
    gateway, journal, pool, create = stack
    journal.journal.accept("order-123", dict(source().model_dump(mode="json", by_alias=True), internal_id="order-123"))
    journal.journal.imported("order-123", "remote-123")
    journal.journal.cancel("order-123")
    for _ in range(6):
        with SQLiteManager(journal.journal.path) as db:
            db._get_conn().execute("UPDATE SyncOrders SET retry_at=0")
        row = journal.journal.claim(native=True)
        assert row["operation"] == "DELETE"
        assert journal.journal.defer_cancellation("order-123", row["attempts"])
        state = journal.journal.get_order("order-123")
        assert state["cancellation"] == "REQUESTED" and state["delete_attempts"] == 0
    assert "rota ativa" in state["last_error"]
    from models.delivery_table_model import sync_row_status
    assert sync_row_status(journal.journal.restore()[0]).value == "Aguarda rota"
    assert sync_row_status(dict(state, last_error="timeout")).value == "Cancelando…"
    assert sync_row_status(dict(state, cancellation="NONE", last_error=None)).value == "No Velide"


def test_only_untouched_queue_can_claim_local_withdrawal(stack):
    from models.delivery_table_model import sync_row_status
    _, journal, _, _ = stack
    journal.journal.accept("order-123", dict(source().model_dump(mode="json", by_alias=True), internal_id="order-123"))
    row = journal.journal.cancel("order-123")
    assert sync_row_status(row).value == "Não enviado"
    assert sync_row_status(journal.journal.cancel("456")).value == "Cancelando…"


def test_permanent_recovery_failure_stops_until_explicit_retry(stack, monkeypatch):
    gateway, journal, pool, create = stack
    gateway.config.add_delivery_max_retries = 1
    calls = []
    def handle(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            raise httpx.ReadTimeout("Created remotely, response lost", request=request)
        return httpx.Response(400, json={"errors": [{"message": "Invalid request"}]})
    transport(monkeypatch, handle)
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    pool.run_next()
    dispatcher.request_cancel("order-123")
    pool.run_next()
    state = journal.journal.get_order("order-123")
    assert state["cancellation"] == "CONFLICT" and state["submission"] == "NEEDS_REVIEW"
    assert calls[0] == calls[1] and len(calls) == 2
    dispatcher._pump()
    assert not pool.jobs
    journal.journal.retry_work("order-123")
    dispatcher._pump()
    assert pool.jobs[0].operation == "ADD"


def test_durable_new_requests_use_idempotency_even_when_old_optional_flag_is_off(stack, monkeypatch):
    gateway, journal, pool, create = stack
    gateway.config.add_delivery_idempotency_enabled = False
    transport(monkeypatch, lambda _: add_response())
    dispatcher = create()
    dispatcher.start()
    dispatcher.queue_add("order-123", source())
    assert json.loads(journal.journal.get_order("order-123")["request"])["idempotencyKey"] == "order-123"
    pool.run_next()
    assert journal.journal.get_order("order-123")["external_id"] == "remote-123"


def test_configured_native_dispatch_still_validates_scope_and_records_job_not_mapping(tmp_path, qtbot, monkeypatch):
    pool = ControlledPool()
    monkeypatch.setattr("services.durable_delivery_dispatcher.QThreadPool.globalInstance", lambda: pool)
    settings = ApiConfig(velide_server="https://native.invalid/graphql", velide_websockets_server="wss://native.invalid/graphql",
        native=NativeApiConfig(merchant_id="00000000-0000-0000-0000-000000000001",
            connection_id="00000000-0000-0000-0000-000000000002", timezone="America/Sao_Paulo"))
    gateway = VelideGateway(settings, TargetSystem.CDS)
    gateway.update_token("Bearer scoped-token")
    journal = ImmediateJournal(tmp_path / "native.db", settings.velide_server + "|CDS|" + settings.native.merchant_id + "|" + settings.native.connection_id)
    calls = []
    def handle(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.headers["X-Merchant-ID"] == settings.native.merchant_id
        if "myMerchants" in body["query"]:
            return httpx.Response(200, json={"data": {"myMerchants": [{"id": settings.native.merchant_id,
                "permissions": ["integration.import", "integration.read", "integration.cancel", "integration.retry", "courier.read"],
                "settings": {"timezone": settings.native.timezone}}]}})
        if "integrationOrderStates" in body["query"]:
            return httpx.Response(200, json={"data": {"integrationOrderStates": []}})
        assert "importIntegrationOrder" in body["query"]
        return httpx.Response(200, json={"data": {"importIntegrationOrder": {"success": True, "jobId": "native-job"}}})
    transport(monkeypatch, handle)
    dispatcher = DurableDeliveryDispatcher(gateway, journal)
    try:
        dispatcher.start()
        assert isinstance(pool.jobs[0], NativeApiWorker)
        assert not dispatcher._authorized
        pool.run_next()
        assert dispatcher._authorized
        dispatcher.queue_add("order-123", source())
        pool.run_next()
        row = journal.journal.get_order("order-123")
        assert row["job_id"] == "native-job" and row["external_id"] is None
        assert len(calls) == 3
        assert not journal.errors
    finally:
        dispatcher.stop()
