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
        db.executescript("""
            DROP TRIGGER address_case_linked;
            DROP TABLE SyncAddressEvents;
            DROP TABLE SyncAddressCases;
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
    qtbot.waitUntil(lambda: inbox.list.count() == 1)
    assert inbox.list.item(0).text().endswith(" · Velide Legado") and "Rua A, 1" in inbox.details.toPlainText()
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
