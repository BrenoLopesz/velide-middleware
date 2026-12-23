import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from graphql import build_schema, graphql_sync

from api.integration_history import IntegrationHistory
from services.integration_recovery import JointRecovery, RecoveryBlocked
from test_integration_history_contract import entry
from test_operation_recovery import setup, state


class History:
    """Execute the adapter's actual document against the documented fields."""

    def __init__(self):
        self.schema = build_schema("""
            scalar JSON
            enum Projection { INTEGRATION }
            type HistoryExecutionRead { success: Boolean!, error: String, data: JSON }
            type Query {
                reconciliationChanges(merchantId: ID!, afterCursor: String,
                    snapshotSequence: String, limit: Int!): HistoryExecutionRead
                historyDeliveryStates(merchantId: ID!, deliveryIds: [ID!]!,
                    snapshotSequence: String!, baselineSnapshotSequence: String): HistoryExecutionRead
                historyEntityEvents(merchantId: ID!, projection: Projection!, deliveryId: ID!,
                    afterCursor: String, snapshotSequence: String!, limit: Int!,
                    baselineSnapshotSequence: String): HistoryExecutionRead
            }
        """)
        self.requests = []
        self.executions = []
        self.states = []
        self.alter = lambda data: None
        self.ready = True

    def respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        assert body["variables"]["merchantId"] == "merchant"
        if "IntegrationChanges" not in body["query"]:
            assert body["variables"]["snapshotSequence"] == "10"
        result = graphql_sync(self.schema, body["query"], root_value=self,
                              variable_values=body["variables"])
        assert result.errors is None
        self.alter(result.data)
        return httpx.Response(200, json={"data": result.data})

    @staticmethod
    def page(cursor, entries=(), exhausted=True):
        return dict(success=True, data=dict(
            installationId="installation", snapshotSequence="10", nextCursor=cursor,
            executionCoverageComplete=True, entries=entries, exhausted=exhausted))

    def reconciliationChanges(self, info, **kwargs):
        return self.page("admin-end")

    def historyDeliveryStates(self, info, deliveryIds, baselineSnapshotSequence, **kwargs):
        self.states.append((deliveryIds, baselineSnapshotSequence))
        return dict(success=True, data=dict(
            installationId="installation", snapshotSequence="10",
            deliveries=[dict(state(key), installationId="installation", archiveSequence="10",
                             executionCoverageComplete=True) for key in reversed(deliveryIds)]))

    def historyEntityEvents(self, info, deliveryId, afterCursor, baselineSnapshotSequence, **kwargs):
        self.executions.append((deliveryId, afterCursor, baselineSnapshotSequence))
        if deliveryId == "d" and afterCursor is None:
            return self.page("next", [entry()], False)
        return self.page(f"end-{deliveryId}")

    async def recover(self, store, baselines=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.respond)) as transport:
            client = SimpleNamespace(
                _client=transport, _api_config=SimpleNamespace(velide_server="https://fixture.invalid"))
            source = IntegrationHistory(client, "merchant", baselines, ready=lambda: self.ready)
            return await JointRecovery(store, source).run()


@pytest.mark.asyncio
async def test_bounded_aliases_distinct_cursors_and_continuations(tmp_path):
    keys = ["d"] + [f"key{i}" for i in range(10)]
    store = setup(tmp_path, keys)
    with store.transaction() as db:
        db.execute("UPDATE IntegrationExecution SET cursor=? WHERE delivery_id='key2'", ('opaque"}',))
    server = History()
    assert await server.recover(store, {"d": "5", "key2": "5"}) == len(keys)
    assert server.states == [(["d", "key2"], "5"),
                             (["key0", "key1"] + keys[4:10], None), (["key9"], None)]
    assert len(server.requests) == 7  # admin + 3 state groups + 2 batches + 1 continuation
    assert ("d", None, "5") in server.executions and ("d", "next", None) in server.executions
    assert ("key2", 'opaque"}', None) in server.executions
    assert all("opaque" not in req["query"] for req in server.requests)
    assert [store.execution_cursor(key) for key in keys] == [f"end-{key}" for key in keys]
    assert store.head() == ("installation", "admin-end", "10")
    assert [effect["deliveryId"] for effect in store.pending()] == ["d"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "missing", "error", "archive", "wrong-id", "duplicate", "coverage", "session", "continuation",
])
async def test_incomplete_history_never_advances_past_uncommitted_effects(tmp_path, failure):
    store = setup(tmp_path, ["d", "other"])
    server = History()

    def alter(data):
        if "historyDeliveryStates" in data:
            states = data["historyDeliveryStates"]["data"]["deliveries"]
            if failure == "duplicate":
                states[0] = states[1]
            if failure == "coverage":
                states[0]["executionCoverageComplete"] = False
        if "events1" in data:
            if failure == "missing":
                del data["events1"]
            if failure == "error":
                data["events1"]["success"] = False
            if failure == "archive":
                data["events1"]["data"]["installationId"] = "different"
            if failure == "wrong-id":
                data["events1"]["data"]["entries"] = [entry()]
            if failure == "session":
                server.ready = False
        if "historyEntityEvents" in data and failure == "continuation":
            data["historyEntityEvents"]["data"]["snapshotSequence"] = "11"

    server.alter = alter
    with pytest.raises(RecoveryBlocked):
        await server.recover(store)
    assert store.head() == (None, None, None)
    assert store.execution_cursor("d") is None and store.execution_cursor("other") is None
    assert store.pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["alias", "unknown", "missing", "alias-and-index"])
async def test_explicit_refusals_only_skip_one_identity_in_a_batch(tmp_path, failure):
    store = setup(tmp_path, ["other", "d"])
    server = History()

    def alter(data):
        if "historyDeliveryStates" in data and failure == "missing":
            states = data["historyDeliveryStates"]["data"]
            states["deliveries"] = [s for s in states["deliveries"] if s["deliveryId"] == "d"]
            states["unavailableDeliveryIds"] = ["other"]
        if "events0" in data:
            error = "Conventional execution source unavailable"
            data["events0"].update(success=False, data=None, error="other" if failure == "unknown" else error)
            if failure == "alias-and-index":
                data["events1"]["data"]["executionCoverageComplete"] = False

    server.alter = alter
    with pytest.raises(RecoveryBlocked):
        await server.recover(store)
    assert store.head()[1:] == (None, None)
    assert store.execution_cursor("other") is None
    if failure in ("alias", "missing"):
        assert store.execution_cursor("d") == "end-d"
        assert len(store.pending()) == 1
    else:
        assert store.execution_cursor("d") is None
        assert store.pending() == []


@pytest.mark.asyncio
async def test_failed_sqlite_commit_cannot_acknowledge_prefetched_history(tmp_path):
    store = setup(tmp_path, ["d", "other"])
    with store.transaction() as db:
        db.execute("""CREATE TRIGGER fail_cursor BEFORE UPDATE OF cursor ON IntegrationExecution
            WHEN NEW.delivery_id='other' BEGIN SELECT RAISE(ABORT,'disk failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="disk failure"):
        await History().recover(store)
    assert store.head()[1:] == (None, None)
    assert store.execution_cursor("d") == "end-d" and store.execution_cursor("other") is None
    assert len(store.pending()) == 1
    with store.transaction() as db:
        db.execute("DROP TRIGGER fail_cursor")
    restarted = History()
    assert await restarted.recover(store) == 2
    assert restarted.executions == [("d", "end-d", None), ("other", None, None)]
    assert store.head()[1:] == ("admin-end", "10")
    assert len(store.pending()) == 1
