import asyncio
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from api.import_delivery import ImportDelivery, ImportFailed, ImportPending
from api.sqlite_manager import SQLiteManager, DeliveryStatus
from models.velide_delivery_models import Order
from services.integration_recovery import RecoveryStore, RecoveryBlocked


def order(**changes):
    return Order.model_validate(dict(customerName="Customer", address="Rua Original, 10",
                                    createdAt="2026-10-01T10:00:00-03:00", internal_id="1", **changes))


class Wire:
    def __init__(self, store):
        self.store, self.requests = store, []
        self.status, self.lost_acceptance = "PENDING", False
        self.mutate = lambda job: None
        self.input = None
        self.client = SimpleNamespace(
            _client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)),
            _api_config=SimpleNamespace(velide_server="https://example.invalid/graphql"),
        )

    def handle(self, request):
        import json
        body = json.loads(request.content)
        self.requests.append(body)
        if "importDelivery(" in body["query"]:
            incoming = body["variables"]["input"]
            if self.input is not None:
                assert self.input == incoming  # Server's immutable request contract.
            self.input = incoming
            if self.lost_acceptance:
                self.lost_acceptance = False
                raise httpx.ReadError("accepted but response lost", request=request)
            data = dict(importDelivery=dict(success=True, jobId="job", idempotencyKey=incoming["idempotencyKey"]))
        else:
            job = dict(id="job", merchantId="merchant", status=self.status,
                       createdAt="2026-10-01T13:01:00Z", payload=deepcopy(self.input),
                       result=dict(deliveryId="delivery", errorCode="ADDRESS_AMBIGUOUS"))
            self.mutate(job)
            data = dict(getJobStatus=dict(success=True, job=job))
        return httpx.Response(200, json={"data": data})

    def api(self):
        return ImportDelivery(self.client, self.store)


@pytest.fixture
def wire(tmp_path):
    return Wire(RecoveryStore(str(tmp_path / "imports.db"), "merchant", "Farmax", "branch"))


def test_lost_acceptance_reuses_exact_command_and_key_across_restart(wire):
    wire.lost_acceptance = True
    with pytest.raises(httpx.ReadError):
        asyncio.run(wire.api().add(order()))
    wire.store = RecoveryStore(wire.store.path, "merchant", "Farmax", "branch")
    with pytest.raises(ImportPending):
        asyncio.run(wire.api().add(order().model_copy(update={"address": "Changed"})))
    assert wire.requests[0] == wire.requests[1]
    assert wire.store.mappings() == []
    assert wire.store.import_job("1")[0:2] == ("job", "PENDING")


def test_accepted_pending_processing_and_completed_resume_without_reimport(wire):
    with pytest.raises(ImportPending):
        asyncio.run(wire.api().add(order()))
    wire.store = RecoveryStore(wire.store.path, "merchant", "Farmax", "branch")
    wire.status = "PROCESSING"
    assert asyncio.run(wire.api().resume_pending()) == ([], [])
    wire.status = "COMPLETED"
    assert asyncio.run(wire.api().resume_pending()) == ([("1", "delivery")], [])
    assert wire.store.mappings() == [("delivery", "1")]
    assert wire.store.execution_cursor("delivery") is None
    assert wire.store.pending() == []
    count = len(wire.requests)
    assert asyncio.run(wire.api().add(order())).id == "delivery"
    assert len(wire.requests) == count
    assert sum("importDelivery(" in r["query"] for r in wire.requests) == 1


@pytest.mark.parametrize("outcome", ["COMPLETED", "FAILED"])
def test_durable_intake_hands_off_once_to_scoped_recovery(wire, qtbot, outcome):
    from config import ReconciliationConfig, config
    from main import build_services

    settings = config.model_copy(update={
        "sqlite_path": wire.store.path,
        "reconciliation": ReconciliationConfig(
            enabled=False, merchant_id="merchant", branch_id="branch",
        ),
    })
    services = build_services(settings)
    dispatcher = services.deliveries._dispatcher
    journal = dispatcher.journal.journal
    dispatcher.gateway.update_token("Bearer isolated")
    dispatcher.start()
    try:
        with qtbot.waitSignal(dispatcher.import_staged, timeout=5000):
            dispatcher.queue_add("1", order())
        assert journal.get_order("1")["submission"] == "ACCEPTED"
        assert journal.claim() is None
        assert asyncio.run(wire.api().resume_pending()) == ([], [])
        assert wire.store.import_job("1")[:2] == ("job", "PENDING")
        wire.store = RecoveryStore(wire.store.path, "merchant", "Farmax", "branch")
        wire.status = outcome
        asyncio.run(wire.api().resume_pending())
        row = journal.get_order("1")
        if outcome == "COMPLETED":
            assert (row["submission"], row["external_id"]) == ("IMPORTED", "delivery")
            assert wire.store.mappings() == [("delivery", "1")]
        else:
            assert (row["submission"], row["last_error"]) == ("NEEDS_REVIEW", "ADDRESS_AMBIGUOUS")
            assert wire.store.mappings() == []
        assert journal.claim() is None
        assert sum("importDelivery(" in r["query"] for r in wire.requests) == 1
    finally:
        dispatcher.stop()
        qtbot.waitUntil(lambda: not dispatcher.journal._callbacks)


def test_failed_job_is_retained_and_never_silently_reimported(wire):
    wire.status = "FAILED"
    with pytest.raises(ImportFailed, match="ADDRESS_AMBIGUOUS"):
        asyncio.run(wire.api().add(order()))
    assert wire.store.import_job("1") == ("job", "FAILED", "ADDRESS_AMBIGUOUS")
    assert asyncio.run(wire.api().resume_pending()) == ([], [])
    before = len(wire.requests)
    with pytest.raises(ImportFailed):
        asyncio.run(wire.api().add(order()))
    assert len(wire.requests) == before


@pytest.mark.parametrize("change", [
    lambda j: j.update(id="another-job"),
    lambda j: j.update(merchantId="other"),
    lambda j: j["payload"].update(idempotencyKey="wrong"),
    lambda j: j["payload"].update(createdAtIntent="2026-10-01T10:00:00Z"),
    lambda j: j.update(result={}),
    lambda j: j.update(status="UNKNOWN"),
])
def test_invalid_job_cannot_install_mapping_or_checkpoint(wire, change):
    wire.status, wire.mutate = "COMPLETED", change
    with pytest.raises(RecoveryBlocked):
        asyncio.run(wire.api().add(order()))
    assert wire.store.mappings() == []
    assert wire.store.import_job("1")[1] != "COMPLETED"


def test_existing_mapping_and_uncertain_legacy_command_forbid_new_import(wire):
    with SQLiteManager(wire.store.path) as db:
        db.add_delivery_mapping("old-delivery", "1", DeliveryStatus.DELIVERED)
    with pytest.raises(RecoveryBlocked, match="forbids"):
        asyncio.run(wire.api().add(order()))
    wire.store.import_intent("2", {"address": "Legacy"})
    with pytest.raises(RecoveryBlocked, match="Legacy import"):
        asyncio.run(wire.api().add(order().model_copy(update={"internal_id": "2"})))
    assert wire.requests == []


def test_naive_erp_time_uses_configured_merchant_zone_not_host(wire):
    naive = order().model_copy(update={"created_at": order().created_at.replace(tzinfo=None)})
    with pytest.raises(RecoveryBlocked, match="merchant_timezone"):
        asyncio.run(wire.api().add(naive))
    wire.store.merchant_timezone = "America/Sao_Paulo"
    with pytest.raises(ImportPending):
        asyncio.run(wire.api().add(naive))
    assert wire.input["createdAtIntent"] == "2026-10-01T10:00:00-03:00"


def test_completion_transaction_rolls_back_if_identity_conflicts(wire):
    with pytest.raises(ImportPending):
        asyncio.run(wire.api().add(order()))
    with SQLiteManager(wire.store.path) as db:
        db.add_delivery_mapping("different", "1", DeliveryStatus.DELIVERED)
    wire.status = "COMPLETED"
    assert asyncio.run(wire.api().resume_pending())[1][0][0] == "1"
    assert wire.store.import_job("1")[1] == "PENDING"
    assert wire.store.mappings() == [("different", "1")]


def test_authenticated_modern_client_sends_bound_merchant_header(wire):
    from api.velide import Velide
    from config import ApiConfig, TargetSystem
    client = Velide("Bearer isolated", ApiConfig(
        velide_server="https://example.invalid/graphql",
        velide_websockets_server="wss://example.invalid/ws"),
        TargetSystem.FARMAX, recovery_store=wire.store)

    async def inspect():
        async with client:
            assert client._client.headers["X-Merchant-ID"] == "merchant"
            assert client._client.headers["Authorization"] == "Bearer isolated"

    asyncio.run(inspect())


def test_mapping_added_after_frozen_intent_still_blocks_unsent_numeric_alias(wire):
    wire.store.modern_import_intent("1", {"createdAtIntent": "2026-10-01T13:00:00Z"})
    with SQLiteManager(wire.store.path) as db:
        db.add_delivery_mapping("old-delivery", "1", DeliveryStatus.DELIVERED)
    with pytest.raises(RecoveryBlocked, match="forbids"):
        asyncio.run(wire.api().add(order().model_copy(update={"internal_id": "1.0"})))
    assert wire.requests == []


def test_uncertain_legacy_numeric_alias_cannot_create_a_second_import(wire):
    with wire.store.transaction() as db:
        db.execute("INSERT INTO IntegrationImportIntent VALUES('1.0','{}',NULL)")
    with pytest.raises(RecoveryBlocked, match="Legacy import"):
        asyncio.run(wire.api().add(order()))
    assert wire.requests == []
    with wire.store.transaction() as db:
        assert db.execute("SELECT internal_id FROM IntegrationImportIntent").fetchall() == [("1.0",)]
