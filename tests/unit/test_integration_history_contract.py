import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest

from api.integration_history import IntegrationHistory
from services.integration_recovery import RecoveryBlocked, RecoveryStore


def entry():
    return dict(
        eventId="e", deliveryId="d", kind="ROUTE", action="ROUTE_STARTED",
        publication="8", archiveSequence="10", installationId="installation",
        routeId="r", payload={},
        conventional=dict(executionId="execution", courierId="courier",
                          occurredAt="2026-10-01T12:45:00-03:00"),
    )


def test_wire_adapter_consumes_pinned_identity_and_complete_history():
    client = Mock()
    client._client.post = AsyncMock()
    source = IntegrationHistory(client, "merchant")
    identity = dict(
        deliveryId="d", status="IN_TRANSIT", outcomeReconciliationId=None,
        fulfilledByCourierId=None, execution={"routeId": "r"},
        archiveSequence="10", installationId="installation", executionCoverageComplete=True,
    )
    pages = [
        dict(snapshotSequence="10", installationId="installation", deliveries=[identity]),
        dict(snapshotSequence="10", installationId="installation",
             entries=[entry()], nextCursor="cursor", exhausted=True, executionCoverageComplete=True),
    ]
    responses = []
    for name, data in zip(("historyDeliveryStates", "historyEntityEvents"), pages):
        response = Mock()
        response.json.return_value = dict(data={name: dict(success=True, error=None, data=data)})
        responses.append(response)
    client._client.post.side_effect = responses
    result = asyncio.run(source.history_entity_events("d", "previous", "10", 50))
    assert result["state"] == identity
    assert result["items"][0]["effects"][0] == dict(
        type="START_ROUTE", occurredAt="2026-10-01T12:45:00-03:00", courierId="courier"
    )
    requests = [call.kwargs["json"] for call in client._client.post.await_args_list]
    assert all(request["variables"]["snapshotSequence"] == "10" for request in requests)
    assert "projection: INTEGRATION" in requests[1]["query"]
    assert requests[1]["variables"]["afterCursor"] == "previous"


def test_initial_server_projection_without_execution_facts_is_not_compatible():
    source = IntegrationHistory(Mock(), "merchant")
    old = entry()
    del old["conventional"]
    with pytest.raises(RecoveryBlocked, match="conventional execution facts"):
        source.normalize(dict(installationId="installation", snapshotSequence="10",
                              entries=[old], nextCursor="cursor", exhausted=True,
                              executionCoverageComplete=True))


def test_administrative_before_after_never_becomes_erp_effect():
    source = IntegrationHistory(Mock(), "merchant")
    admin = dict(entry(), kind="DELIVERY", action="DELIVERY_RECONCILED",
                 payload={"after": {"status": "COMPLETED", "outcomeReconciliationId": "r"}})
    result = source.normalize(dict(installationId="installation", snapshotSequence="10",
                                   entries=[admin], nextCursor="cursor", exhausted=True,
                                   executionCoverageComplete=True))
    assert result["items"][0]["effects"] == []
    assert result["items"][0]["origin"] == "ADMINISTRATIVE"


def test_import_command_is_frozen_across_restart_and_response_reused(tmp_path):
    store = RecoveryStore(str(tmp_path / "recovery.db"), "merchant", "Farmax", "branch")
    variables = dict(idempotencyKey="1", offset=10000, address="Original")
    frozen, response = store.import_intent("1.0", variables)
    assert response is None
    assert frozen["idempotencyKey"].startswith("import:")
    assert frozen["offset"] == 10000
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    changed = dict(variables, offset=99999, address="Changed")
    assert restarted.import_intent("1", changed) == (frozen, None)
    response = dict(id="delivery", createdAt="2026-10-01T14:35:00Z")
    restarted.save_import_response("1", response)
    assert restarted.import_intent("1", deepcopy(changed)) == (frozen, response)


def test_existing_mapping_prohibits_import_even_if_no_cached_response(tmp_path):
    from api.sqlite_manager import DeliveryStatus, SQLiteManager
    store = RecoveryStore(str(tmp_path / "recovery.db"), "merchant", "Farmax", "branch")
    with SQLiteManager(store.path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.INDETERMINATE)
    with pytest.raises(RecoveryBlocked, match="forbids"):
        store.import_intent("1", {"idempotencyKey": "1"})
