"""Single-delivery failures through the production history adapter and Qt worker."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from api.integration_history import IntegrationHistory
from api.sqlite_manager import DeliveryStatus, SQLiteManager
from services.integration_recovery import JointRecovery, RecoveryBlocked, RecoveryStore
from services.reconciliation_service import RecoveryWorker


def mapped_store(tmp_path, order=("A", "B")):
    store = RecoveryStore(str(tmp_path / "tracking.db"), "merchant", "Farmax", "1")
    with SQLiteManager(store.path) as db:
        for delivery in order:
            assert db.add_delivery_mapping(delivery, {"A": "1.0", "B": "2"}[delivery], DeliveryStatus.ADDED)
    for delivery in order:
        store.establish_execution_checkpoint(delivery, delivery + "-prior", "reviewed")
    with store.transaction() as db:
        db.execute("UPDATE IntegrationScope SET installation='i',admin_cursor='prior',frontier='1'")
    return store


def entry(number, action):
    row = dict(eventId=str(number), deliveryId="B", action=action, publication=str(number),
               archiveSequence=str(number), installationId="i", kind="DELIVERY", payload={})
    if action.startswith("ROUTE_"):
        row.update(kind="ROUTE", routeId="route", conventional=dict(
            executionId="execution", courierId="courier",
            occurredAt=f"2026-10-01T{number + 8}:00:00-03:00",
        ))
    return row


class Archive:
    def __init__(self):
        self.client = Mock()
        self.client.__aenter__ = AsyncMock()
        self.client.__aexit__ = AsyncMock(return_value=False)
        self.client._client.post = AsyncMock(side_effect=self.post)
        self.gateway = Mock()
        self.gateway.get_client.return_value = self.client
        self.failure = "Authoritative conventional execution unavailable"
        self.calls = []
        self.admin = [entry(2, "DELIVERY_RECONCILED"), entry(3, "DELIVERY_REOPENED")]

    async def post(self, url, json):
        variables = json["variables"]
        cursor = variables.get("afterCursor")
        data = dict(snapshotSequence="10", installationId="i")
        error = None
        if "reconciliationChanges" in json["query"]:
            self.calls.append(("admin", cursor))
            field = "reconciliationChanges"
            data.update(entries=self.admin, executionCoverageComplete=True,
                        nextCursor="admin-end", exhausted=True)
        elif "historyDeliveryStates" in json["query"]:
            assert variables["snapshotSequence"] == "10"
            field = "historyDeliveryStates"
            ids = variables["deliveryIds"]
            self.calls.append(("state", ids[0]) if len(ids) == 1 else ("group", tuple(ids)))
            if "A" in ids and self.failure:
                data, error = None, self.failure
            else:
                data.update(deliveries=[dict(
                    deliveryId=delivery, status="COMPLETED" if delivery == "B" else "PENDING",
                    deletedAt=None, outcomeReconciliationId=None, fulfilledByCourierId=None,
                    archiveSequence="10", installationId="i", executionCoverageComplete=True,
                ) for delivery in ids])
        else:
            assert variables["snapshotSequence"] == "10"
            fields = {}
            for suffix in ([""] if "deliveryId" in variables else ["0", "1"]):
                delivery = variables["deliveryId" + suffix]
                cursor = variables["afterCursor" + suffix]
                self.calls.append(("events", delivery, cursor))
                entries = []
                if delivery == "B" and cursor == "B-prior":
                    entries = self.admin + [entry(4, "ROUTE_STARTED"), entry(5, "ROUTE_COMPLETED")]
                result = dict(data, entries=entries, executionCoverageComplete=True,
                              nextCursor=delivery + "-end", exhausted=True)
                fields["events" + suffix if suffix else "historyEntityEvents"] = dict(
                    success=True, error=None, data=result)
            response = Mock()
            response.json.return_value = {"data": fields}
            return response
        response = Mock()
        response.json.return_value = {"data": {field: dict(success=not error, error=error, data=data)}}
        return response


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_unresolved_reference_holds_only_its_checkpoint_across_restart(tmp_path, qtbot, order, caplog):
    archive, connector = Archive(), Mock()
    store = mapped_store(tmp_path, order)
    assert tuple(row[0] for row in store.mappings()) == order
    finished, errors = [], []

    def recover():
        worker = RecoveryWorker(archive.gateway, store, connector)
        worker.signals.done.connect(finished.append)
        worker.signals.error.connect(errors.append)
        worker.run()
        assert not worker.write_failed

    for attempt in range(2):
        recover()
        assert not finished and len(errors) == attempt + 1
        assert "1 (A): Authoritative conventional execution unavailable" in errors[-1]
        assert any("Pedido 1:" in getattr(record, "user_message", "") for record in caplog.records)
        assert store.head() == ("i", "prior", "1")
        assert store.execution_cursor("A") == "A-prior"
        assert store.execution_cursor("B") == "B-end"
        assert archive.calls.count(("group", order)) == attempt + 1
        assert archive.calls.count(("state", "A")) == archive.calls.count(("state", "B")) == attempt + 1
        with store.transaction() as db:
            assert db.execute("SELECT delivery_id FROM IntegrationProjection").fetchall() == [("B",)]
            assert db.execute("SELECT count(*) FROM IntegrationEvent").fetchone() == (4,)
            assert db.execute("SELECT count(*) FROM IntegrationEffect WHERE state='confirmed'").fetchone() == (2,)
        store = RecoveryStore(store.path, "merchant", "Farmax", "1")

    archive.failure = None
    recover()
    assert finished == [2] and len(errors) == 2
    assert store.head() == ("i", "admin-end", "10")
    assert store.execution_cursor("A") == "A-end"
    assert archive.calls.count(("admin", "prior")) == 3
    assert archive.calls.count(("events", "A", "A-prior")) == 1
    assert archive.calls.count(("events", "B", "B-end")) == 2
    assert [call.args[0]["type"] for call in connector.apply_effect.call_args_list] == [
        "START_ROUTE", "COMPLETE_DELIVERY",
    ]
    assert not store.pending()


@pytest.mark.parametrize("problem", ["index", "transport", "installation", "snapshot", "coverage", "graphql"])
def test_shared_or_ambiguous_read_errors_stop_before_next_mapping(tmp_path, problem):
    store, archive = mapped_store(tmp_path), Archive()

    async def fail(url, json):
        if "historyDeliveryStates" in json["query"]:
            if problem == "transport":
                raise OSError("connection lost")
            if problem == "index":
                archive.failure = "History publication index is incomplete at this snapshot"
            if problem in ("snapshot", "installation", "coverage"):
                archive.failure = None
        response = await archive.post(url, json)
        payload = response.json.return_value
        if "historyDeliveryStates" in payload["data"]:
            data = payload["data"]["historyDeliveryStates"]["data"]
            if problem == "graphql":
                payload["errors"] = [{"message": "GraphQL request failed"}]
            if problem in ("snapshot", "installation"):
                data["deliveries"][0]["executionCoverageComplete"] = False
                if problem == "installation":
                    data["installationId"] = data["deliveries"][0]["installationId"] = "other"
                else:
                    data["snapshotSequence"] = "11"
        if "historyEntityEvents" in payload["data"]:
            payload["data"]["historyEntityEvents"]["data"]["executionCoverageComplete"] = False
        return response

    archive.client._client.post.side_effect = fail
    source = IntegrationHistory(archive.client, "merchant")
    source.batch_size = 1
    with pytest.raises(OSError if problem == "transport" else RecoveryBlocked):
        asyncio.run(JointRecovery(store, source).run())
    assert ("state", "B") not in archive.calls
    assert store.head() == ("i", "prior", "1")
    assert store.execution_cursor("B") == "B-prior"
    assert store.pending() == []


@pytest.mark.parametrize("problem", ["baseline", "unavailable", "state", "second-page"])
def test_local_evidence_gaps_do_not_commit_partial_pages_or_discard_obligations(tmp_path, problem):
    store, archive = mapped_store(tmp_path), Archive()
    archive.failure = None
    with store.transaction() as db:
        if problem == "baseline":
            db.execute("DELETE FROM IntegrationExecution WHERE delivery_id='A'")
        store.save_effect(db, "i", "1.0", dict(
            eventId="prior", sourceKind="ROUTE", deliveryId="A", origin="CONVENTIONAL",
            archiveSequence="1", effectOrder=1, routeId="old", executionId="old",
        ), dict(type="START_ROUTE", courierId="c", occurredAt="2026-10-01T10:00:00-03:00"))
    prior, = store.pending()

    async def fail(url, json):
        response = await archive.post(url, json)
        variables = json["variables"]
        payload = response.json.return_value["data"]
        if variables.get("deliveryIds") == ["A"]:
            data = payload["historyDeliveryStates"]["data"]
            if problem == "unavailable":
                data.update(deliveries=[], unavailableDeliveryIds=["A"])
            elif problem == "state":
                data["deliveries"][0].update(status=None, executionCoverageComplete=False)
        if variables.get("deliveryId") == "A":
            result = payload["historyEntityEvents"]
            if variables.get("afterCursor") == "A-prior":
                result["data"].update(entries=[dict(entry(6, "ROUTE_STARTED"), deliveryId="A")],
                                      exhausted=False, nextCursor="A-partial")
            else:
                result.update(success=False, data=None, error="Conventional execution source unavailable")
        return response

    archive.client._client.post.side_effect = fail
    source = IntegrationHistory(archive.client, "merchant")
    source.batch_size = 1
    with pytest.raises(RecoveryBlocked, match=r"1 \(A\)"):
        asyncio.run(JointRecovery(store, source).run())
    assert store.head() == ("i", "prior", "1")
    if problem != "baseline":
        assert store.execution_cursor("A") == "A-prior"
    assert store.execution_cursor("B") == "B-end"
    assert [effect for effect in store.pending() if effect["deliveryId"] == "A"] == [prior]
    assert len(store.pending()) == 3
