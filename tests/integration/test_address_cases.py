import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from api.address_cases import correction_link
from api.backend_ownership import BackendOwnership, ProfileOwnership
from api.sync_journal import SyncJournal
from config import ApiConfig, NativeApiConfig, TargetSystem
from connectors.farmax.farmax_mapper import FarmaxMapper
from repositories.deliveries_repository import DeliveryRepository
from services.deliveries_service import DeliveriesService
from services.sync_journal_service import SyncJournalService
from test_firebird_dialect import firebird  # noqa: F401


LEGACY = "https://legacy.invalid|Farmax"
NATIVE = NativeApiConfig(merchant_id="00000000-0000-0000-0000-000000000001",
                         connection_id="00000000-0000-0000-0000-000000000002", timezone="America/Sao_Paulo")
SCOPE = "https://native.invalid|Farmax|" + NATIVE.merchant_id + "|" + NATIVE.connection_id


def edit(engine, value):
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET TEMPENDERECO=:value WHERE CD_VENDA=123"), {"value": value})


def payload(repo):
    order = FarmaxMapper.to_order(repo.fetch_deliveries_by_id((123,))[0])
    return dict(order.model_dump(mode="json", by_alias=True), internal_id="123")


@pytest.fixture
def rejected(tmp_path, farmax_stack):
    repo, engine = farmax_stack
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S', CD_ENTREGADOR=NULL, HORA_SAIDA=NULL"))
    registry = BackendOwnership(tmp_path / "owners.db", "source")
    registry.register("legacy", LEGACY)
    registry.register("native", SCOPE)
    registry.select("legacy")
    journal = SyncJournal(str(tmp_path / "legacy.db"), LEGACY, ownership=ProfileOwnership(registry, "legacy"))
    journal.accept("123", payload(repo))
    journal.claim()
    journal.freeze_request("123", dict(metadata=dict(integrationName="Farmax", customerName="Fixture"),
                                       address="Rua A, 1", timestamp=1794405600000, idempotencyKey="123"))
    journal.needs_review("123", "ADD", "provider detail", 1, "INVALID_ADDRESS")
    registry.select("native")
    return journal, repo, engine


def test_review_reopen_restart_and_legacy_reread_keep_original_key_and_owner(rejected):
    journal, repo, engine = rejected
    original = journal.get_order("123")
    journal.review_address("123", 1, True)
    resumed = SyncJournal(journal.path, LEGACY, ownership=journal.ownership)
    assert resumed.address_history()[0]["case_state"] == "REVIEWED"
    assert not resumed.claim()
    resumed.review_address("123", 2, False)
    assert resumed.get_order("123") == original and not resumed.claim()
    with pytest.raises(ValueError):
        resumed.retry_work("123")
    with pytest.raises(ValueError, match="Corrija"):
        resumed.reread_address("123", 3, repo)
    edit(engine, "Rua B, 2")
    preview = resumed.reread_address("123", 3, repo)
    assert preview["address"] == "Rua B, 2" and not resumed.claim()
    edit(engine, "Rua C, 3")
    with pytest.raises(ValueError, match="mudaram"):
        resumed.reread_address("123", 3, repo, preview)
    preview = resumed.reread_address("123", 3, repo)
    resumed.reread_address("123", 3, repo, preview)
    with pytest.raises(ValueError):
        resumed.reread_address("123", 3, repo, preview)
    first = resumed.claim()
    assert first["operation"] == "ADD" and first["attempts"] == 2
    assert json.loads(first["request"])["address"] == "Rua C, 3"
    assert json.loads(first["request"])["idempotencyKey"] == "123"
    assert json.loads(first["request"])["timestamp"] == json.loads(original["request"])["timestamp"]
    resumed.failed("123", "ADD", "lost", 2, 3, 0, 2, "TRANSPORT_ERROR")
    edit(engine, "Rua D, 4")
    restarted = SyncJournal(journal.path, LEGACY, ownership=journal.ownership)
    retry = restarted.claim()
    assert retry["request"] == first["request"] and retry["attempts"] == 3
    restarted.imported("123", "delivery")
    assert not restarted.claim()
    assert restarted.get_order("123")["request"] == original["request"]
    assert restarted.address_history()[0]["case_state"] == "LINKED"
    assert journal.ownership.registry.owner("123") == "legacy"
    with sqlite3.connect(journal.path) as db:
        assert [r[0] for r in db.execute("SELECT action FROM SyncAddressEvents ORDER BY sequence")] == [
            "REJECTED", "REVIEWED", "REOPENED", "REREAD", "LINKED"]


def test_cancellation_or_changed_items_fence_a_preview(rejected):
    journal, repo, engine = rejected
    edit(engine, "Rua B, 2")
    preview = journal.reread_address("123", 1, repo)
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET ORDEM=7 WHERE ORDEM=2"))
    with pytest.raises(ValueError, match="itens"):
        journal.reread_address("123", 1, repo, preview)
    journal.cancel("123")
    assert journal.address_history()[0]["case_state"] == "CONFLICT"
    with pytest.raises(ValueError):
        journal.review_address("123", 1, True)
    assert not journal.claim()


def test_firebird_correction_tracks_edited_sale_without_rewriting_the_receipt(firebird, tmp_path):  # noqa: F811
    from connectors.farmax.cancellation import cancellation_progress
    from connectors.farmax.farmax_repository import FarmaxRepository
    _, engine = firebird
    journal = SyncJournal(str(tmp_path / "real.db"), LEGACY)
    repo = FarmaxRepository(engine, journal)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S', CD_ENTREGADOR=NULL, HORA_SAIDA=NULL"))
    journal.accept("123", payload(repo))
    journal.claim()
    journal.freeze_request("123", dict(metadata=dict(integrationName="Farmax", customerName="Fixture"),
                                       address="Rua A, 1", timestamp=1794405600000, idempotencyKey="123"))
    journal.needs_review("123", "ADD", "rejected", 1, "INVALID_ADDRESS")
    original = journal.get_order("123")
    edit(engine, "Rua Nova, 10")
    observation = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    assert not journal.record_farmax_progress("123", observation)["accepted"]
    assert not journal.claim()
    preview = journal.reread_address("123", 1, repo)
    journal.reread_address("123", 1, repo, preview)
    assert journal.record_farmax_progress("123", observation)["accepted"]
    assert journal.get_order("123")["payload"] == original["payload"]
    assert json.loads(journal.claim()["request"])["address"] == "Rua Nova, 10"
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 1
        assert conn.execute(text("SELECT STATUS,ID_OPERADOR_CAIXA_ORIGINAL FROM ENTREGAS")).fetchone() == ("S", 90)


@pytest.mark.parametrize("when", ["preview", "queued", "claimed"])
def test_existing_local_link_prevents_a_second_delivery(rejected, when):
    from api.sqlite_manager import DeliveryStatus
    journal, repo, engine = rejected
    edit(engine, "Rua B, 2")
    preview = journal.reread_address("123", 1, repo)
    if when != "preview":
        journal.reread_address("123", 1, repo, preview)
    if when == "claimed":
        attempt = journal.claim()["attempts"]
    with journal._db() as db:
        assert db.add_delivery_mapping("already-handled", "123", DeliveryStatus.ADDED)
    if when == "preview":
        with pytest.raises(ValueError):
            journal.reread_address("123", 1, repo, preview)
    if when == "claimed":
        assert not journal.dispatch_is_current("123", attempt, "ADD")
    assert journal.address_history()[0]["case_state"] == "CONFLICT"
    assert not journal.claim()


def test_cancel_before_first_corrected_send_never_recovers_the_refusal(rejected):
    journal, repo, engine = rejected
    edit(engine, "Rua B, 2")
    journal.reread_address("123", 1, repo, journal.reread_address("123", 1, repo))
    journal.cancel("123")
    with pytest.raises(ValueError):
        journal.retry_work("123")
    assert journal.address_history()[0]["case_state"] == "CONFLICT"
    assert not journal.claim()


def test_v8_hidden_rejection_is_backfilled_once_without_replay(rejected):
    journal, _, _ = rejected
    with sqlite3.connect(journal.path) as db:
        # Rebuild the pre-v10 shape without ALTER ... DROP COLUMN (SQLite 3.28).
        columns = [row[1] for row in db.execute("PRAGMA table_info(SyncOrders)")]
        retained = ",".join(columns[:columns.index("farmax_episode")])
        db.executescript(f"""
            DROP TABLE SyncFarmaxDecisions;
            DROP TRIGGER address_case_linked;
            DROP TABLE SyncAddressEvents;
            DROP TABLE SyncAddressCases;
            CREATE TABLE OldOrders AS SELECT {retained} FROM SyncOrders;
            DROP TABLE SyncOrders;
            ALTER TABLE OldOrders RENAME TO SyncOrders;
            CREATE UNIQUE INDEX original_orders ON SyncOrders(scope,internal_id);
            PRAGMA user_version=8;
        """)
    assert journal.address_history()[0]["case_state"] == "PENDING"
    journal.restore()
    assert not journal.claim()
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT action FROM SyncAddressEvents").fetchall() == [("REJECTED",)]


def test_offline_web_correction_supersedes_rejection_without_import(tmp_path, rejected, remote_state):
    previous, repo, _ = rejected
    path = str(tmp_path / "native.db")
    journal = SyncJournal(path, SCOPE, source_timezone=NATIVE.timezone)
    journal.accept("123", payload(repo))
    failure = remote_state(None, execution=None, jobId="original", importStatus="FAILED",
                           deliveryId=None, code="ADDRESS_NUMBER_REQUIRED", error="sensitive detail")
    journal.native_states([failure])
    row, = journal.address_history()
    assert row["case_state"] == "PENDING"
    link = correction_link(NATIVE, row)
    assert link.startswith("https://velide.com.br/?")
    assert NATIVE.merchant_id in link and "correctImport=original" in link and "Rua" not in link
    assert not correction_link(NATIVE.model_copy(update={"merchant_id": "other"}), row)
    journal.review_address("123", 1, True)
    journal.native_states([failure])
    assert journal.address_history()[0]["case_state"] == "REVIEWED"
    resumed = SyncJournal(path, SCOPE, source_timezone=NATIVE.timezone)
    resumed.native_states([remote_state("PENDING", revision="5", execution=None, jobId="replacement")])
    resumed.native_states([failure])
    case, = resumed.address_history()
    assert case["case_state"] == "LINKED" and case["original_job"] == "original"
    assert case["external_id"] == "remote" and case["job_id"] == "replacement"
    assert not resumed.claim(native=True)
    resumed.accept("456", dict(payload(repo), internal_id="456"))
    assert resumed.claim(native=True)["internal_id"] == "456"
    assert previous.get_order("123")["external_id"] is None


def test_review_widget_changes_only_case_history(rejected, qtbot, monkeypatch):
    from PyQt5.QtGui import QFont
    from visual.components.address_cases import AddressInbox
    from visual.screens.dashboard_screen import DashboardScreen
    journal, repo, engine = rejected
    monkeypatch.setattr("visual.fonts.fonts", {"regular_small": QFont()})
    config = ApiConfig(velide_server="https://legacy.invalid", velide_websockets_server="wss://legacy.invalid")
    store = SyncJournalService(journal.path, LEGACY, ownership=journal.ownership)
    service = DeliveriesService(SimpleNamespace(config=config), config, TargetSystem.FARMAX,
                                DeliveryRepository(), store)
    dashboard = DashboardScreen()
    qtbot.addWidget(dashboard)
    inbox = AddressInbox(dashboard, service, repo)
    pump = MagicMock()
    monkeypatch.setattr(inbox.dispatcher, "_pump", pump)
    with engine.connect() as db:
        before = db.execute(text("SELECT * FROM ENTREGAS")).fetchall()
    inbox.pending.click()
    qtbot.waitUntil(lambda: inbox.list.count() == 1 and inbox.review.isEnabled())
    assert inbox.list.item(0).text().endswith(" · Velide Legado") and "Rua A, 1" in inbox.details.toPlainText()
    assert not inbox.link.isVisible()
    assert "não vincula" in inbox.details.toPlainText()
    inbox.review.click()
    qtbot.waitUntil(lambda: inbox.pending.text() == "Pendências (0)")
    inbox.archive.click()
    qtbot.waitUntil(lambda: not inbox.busy)
    assert "Nenhuma entrega foi vinculada" in inbox.details.toPlainText()
    assert journal.get_order("123")["external_id"] is None and not journal.next_effect()
    inbox.review.click()
    qtbot.waitUntil(lambda: inbox.pending.text() == "Pendências (1)")
    assert not journal.claim() and not pump.called and not journal.next_effect()
    with engine.connect() as db:
        assert db.execute(text("SELECT * FROM ENTREGAS")).fetchall() == before
    store.pool.waitForDone()


@pytest.fixture
def link_inbox(tmp_path, rejected, remote_state, qtbot, monkeypatch, worker_policy):
    import httpx
    from PyQt5.QtGui import QFont
    from api.velide_gateway import VelideGateway
    from visual.components.address_cases import AddressInbox
    from visual.screens.dashboard_screen import DashboardScreen
    _, repo, engine = rejected
    config = ApiConfig(velide_server="https://native.invalid/graphql",
                       velide_websockets_server="wss://native.invalid/graphql", native=NATIVE)
    scope = SCOPE.replace("native.invalid", "native.invalid/graphql")
    store = SyncJournalService(str(tmp_path / "link.db"), scope, source_timezone=NATIVE.timezone)
    store.journal.accept("123", payload(repo))
    refusal = remote_state(None, execution=None, jobId="failed", importStatus="FAILED",
                           deliveryId=None, code="ADDRESS_NUMBER_REQUIRED")
    store.journal.native_states([refusal])
    gateway = VelideGateway(config, TargetSystem.FARMAX)
    gateway.update_token("original")
    service = DeliveriesService(gateway, config, TargetSystem.FARMAX, DeliveryRepository(), store)
    dispatcher = service._dispatcher
    dispatcher._running = dispatcher._authorized = dispatcher._recovery_ready = True
    dispatcher._authorized_epoch = gateway.generation
    monkeypatch.setattr("visual.fonts.fonts", {"regular_small": QFont()})
    opened = MagicMock()
    monkeypatch.setattr("visual.components.address_cases.QDesktopServices.openUrl", opened)
    dashboard = DashboardScreen()
    qtbot.addWidget(dashboard)
    inbox = AddressInbox(dashboard, service, repo)
    options = dict(connectionName="Loja Centro", externalOrderId="123", deliveries=[
        dict(id=f"0000000{i}-0000-4000-8000-000000000000", address=f"Rua A, {i}", additionalInfo="Casa",
             createdAt="2026-11-11T15:00:00Z", revision=str(i) * 64) for i in range(1, 7)])
    responses = [dict(data=dict(integrationDeliveryLinkOptions=options)), dict(data=dict(linkExistingDelivery={"success": True}))]
    requests = []

    def handle(request):
        requests.append(request)
        result = responses[len(requests) - 1]
        if result is None:
            raise httpx.ReadTimeout("Reply lost")
        return httpx.Response(200, json=result)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))
    inbox.pending.click()
    qtbot.waitUntil(lambda: inbox.link.isVisible() and not inbox.busy)
    yield SimpleNamespace(inbox=inbox, store=store, gateway=gateway, requests=requests, options=options,
                          responses=responses, engine=engine, refusal=refusal, service=service)
    assert not opened.called
    inbox.timer.stop()
    store.pool.waitForDone()


def open_picker(f, qtbot):
    from visual.components.delivery_link import DeliveryLinkDialog
    # The scheduled inbox refresh can run between fixture setup and the test.
    qtbot.waitUntil(lambda: f.inbox.link.isVisible() and f.inbox.link.isEnabled() and not f.inbox.busy)
    f.inbox.link.click()
    picker = f.inbox.dialog.findChild(DeliveryLinkDialog)
    qtbot.waitUntil(lambda: picker.list.count() > 0 or not picker.confirm.isVisible())
    return picker


@pytest.mark.parametrize("lost", [False, True])
def test_link_from_middleware_only_selected_delivery_and_reconcile_after_restart(link_inbox, qtbot, remote_state, lost):
    f = link_inbox
    if lost:
        f.responses[1] = None
    picker = open_picker(f, qtbot)
    assert picker.list.count() == 6 and not picker.confirm.isEnabled()
    assert "12:00" in picker.list.item(0).text() and "Loja Centro" in picker.source.text()
    picker.list.setCurrentRow(0)
    picker.search.setText("Rua A, 4")
    assert picker.list.item(0).isHidden() and not picker.confirm.isEnabled()
    picker.list.setCurrentRow(3)
    assert picker.confirm.isEnabled() and len(f.requests) == 1
    with qtbot.waitSignal(f.inbox.dispatcher.mutation_changed):
        picker.confirm.click()
        picker.confirm.click()
    assert ("sem confirmação" if lost else "Entrega vinculada") in picker.status.text()
    assert len(f.requests) == 2
    order = dict(merchantId=NATIVE.merchant_id, connectionId=NATIVE.connection_id, externalOrderId="123", jobId="failed")
    preview, link = [json.loads(request.content) for request in f.requests]
    assert all(r.headers["Authorization"] == "Bearer original" and
               r.headers["X-Merchant-ID"] == NATIVE.merchant_id for r in f.requests)
    assert "integrationDeliveryLinkOptions" in preview["query"] and preview["variables"] == order
    selected = f.options["deliveries"][3]
    assert "linkExistingDelivery" in link["query"] and "importIntegrationOrder" not in link["query"]
    assert link["variables"] == {"input": dict(order, deliveryId=selected["id"], revision=selected["revision"])}
    assert f.store.journal.address_history()[0]["case_state"] == "PENDING"
    assert not f.store.journal.next_effect() and not f.store.journal.claim(native=True)
    restarted = SyncJournal(f.store.journal.path, f.store.journal.scope, source_timezone=NATIVE.timezone)
    restarted.native_states([remote_state("PENDING", revision="2", execution=None, jobId="link", deliveryId=selected["id"]),
                             f.refusal])
    f.inbox.refresh()
    qtbot.waitUntil(lambda: f.inbox.pending.text() == "Pendências (0)")
    assert restarted.address_history()[0]["external_id"] == selected["id"]
    assert not restarted.claim(native=True)


@pytest.mark.parametrize("change", ["review", "sale", "session", "mapping", "cancel", "back"])
def test_link_rechecks_pending_case_before_http(link_inbox, qtbot, change):
    from api.sqlite_manager import DeliveryStatus
    f = link_inbox
    picker = open_picker(f, qtbot)
    picker.list.setCurrentRow(0)
    if change == "back":
        picker.back.click()
    else:
        if change == "review":
            f.store.journal.review_address("123", 1, True)
        elif change == "sale":
            edit(f.engine, "Rua Nova, 999")
        elif change == "session":
            f.gateway.update_token("replacement")
        elif change == "mapping":
            with f.store.journal._db() as db:
                assert db.add_delivery_mapping(f.options["deliveries"][0]["id"], "456", DeliveryStatus.ADDED)
        else:
            f.store.journal.cancel("123")
        picker.confirm.click()
        qtbot.waitUntil(lambda: not picker.confirm.isVisible())
    assert len(f.requests) == 1 and f.store.journal.get_order("123")["external_id"] is None


@pytest.mark.parametrize("case", ["empty", "wrong-order", "forbidden", "stale"])
def test_link_empty_denied_and_stale_responses_cannot_be_confirmed(link_inbox, qtbot, case):
    f = link_inbox
    if case == "empty":
        f.options["deliveries"] = []
    elif case == "wrong-order":
        f.options["externalOrderId"] = "456"
    elif case == "forbidden":
        f.responses[0] = {"errors": [{"message": "redacted", "extensions": {"code": "FORBIDDEN"}}]}
    else:
        f.responses[1] = dict(data=dict(linkExistingDelivery=dict(success=False, code="STALE_LINK")))
    picker = open_picker(f, qtbot)
    if case == "stale":
        picker.list.setCurrentRow(1)
        picker.confirm.click()
        qtbot.waitUntil(lambda: not picker.confirm.isVisible())
    assert not picker.confirm.isVisible() and picker.status.objectName() == "error"
    assert len(f.requests) == (2 if case == "stale" else 1)
    assert f.store.journal.address_history()[0]["case_state"] == "PENDING"
