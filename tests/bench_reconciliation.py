"""Offline: python -B tests/bench_reconciliation.py [checkout]

Uses disposable SQLite files, the checkout's transports and httpx.MockTransport.
Counts JSON body bytes before compression. SQL time is client SQLite execute,
fetch and commit time (including schema checks); no server or ERP is contacted.
"""
import asyncio
import inspect
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx

root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
os.environ["VELIDE_CONFIG_PATH"] = str(root / "tests/fixtures/test_config.yml")
sys.path.insert(0, str(root / "src"))

from api.integration_history import IntegrationHistory
from api.native_velide import NativeVelide
from api.sqlite_manager import DeliveryStatus
from api.sync_journal import SyncJournal
from config import TargetSystem
from services.integration_recovery import JointRecovery, RecoveryStore
from services.native_change_feed_service import NativeFeedWorker


class Measurements:
    def __init__(self):
        self.operations = {}
        self.sql_ns = self.statements = 0
        self.events = 0

    def measure(self, func, *args):
        start = time.perf_counter_ns()
        try:
            return func(*args)
        finally:
            self.sql_ns += time.perf_counter_ns() - start

    def handle(self, request):
        fields = json.loads(request.content)["variables"]
        if "after" in fields:
            op = "integrationOrderChanges"
            rows = [dict(sequence=str(i + 1), externalOrderId=f"h{i:04}", revision="1")
                    for i in range(self.events)]
            data = {op: dict(afterSequence=fields["after"], eventSequence=str(self.events),
                             headSequence=str(self.events), resyncRequired=False, events=rows)}
        elif "refs" in fields:
            op = "integrationOrderStates"
            rows = [dict(externalOrderId=key, found=True, revision="1", deleted=False,
                         jobId=f"job-{key}", importStatus="COMPLETED", cancellation="NONE",
                         deliveryId=f"d-{key}", deliveryStatus="PENDING" if self.events else "COMPLETED",
                         execution=None)
                    if key.startswith("h") else dict(externalOrderId=key, found=False)
                    for key in fields["refs"]]
            data = {op: rows}
        elif "deliveryIds" in fields:
            op = "historyDeliveryStates"
            rows = [dict(deliveryId=key, status="COMPLETED", outcomeReconciliationId=None,
                         fulfilledByCourierId=None, installationId="archive", archiveSequence="10",
                         executionCoverageComplete=True) for key in fields["deliveryIds"]]
            data = {op: dict(success=True, data=dict(
                snapshotSequence="10", installationId="archive", deliveries=rows))}
        else:
            suffixes = [name[len("deliveryId"):] for name in fields if name.startswith("deliveryId")]
            op = "historyEntityEvents" if suffixes else "reconciliationChanges"
            rows = []
            data = {("events" + suffix if suffix else op): dict(success=True, data=dict(
                snapshotSequence="10", installationId="archive", entries=[],
                nextCursor="end", exhausted=True, executionCoverageComplete=True))
                for suffix in suffixes or [""]}
        response = httpx.Response(200, json={"data": data})
        totals = self.operations.setdefault(op, dict(calls=0, rows=0, sent=0, received=0))
        totals["calls"] += 1
        totals["rows"] += len(rows)
        totals["sent"] += len(request.content)
        totals["received"] += len(response.content)
        return response


async def measure(profile, scenario, run, events=0):
    metrics = Measurements()
    metrics.events = events
    connect = sqlite3.connect

    class Cursor(sqlite3.Cursor):
        def fetchall(self):
            return metrics.measure(super().fetchall)

        def fetchone(self):
            return metrics.measure(super().fetchone)

        def __next__(self):
            return metrics.measure(super().__next__)

    class Connection(sqlite3.Connection):
        def execute(self, *args):
            metrics.statements += 1
            return metrics.measure(self.cursor(Cursor).execute, *args)

        def commit(self):
            return metrics.measure(super().commit)

    async with httpx.AsyncClient(transport=httpx.MockTransport(metrics.handle)) as http:
        with patch("sqlite3.connect", lambda path: connect(path, factory=Connection)):
            start = time.perf_counter()
            await run(http)
            elapsed = time.perf_counter() - start
    print(json.dumps(dict(client=profile, scenario=scenario, operations=metrics.operations,
                          sqlite_executes=metrics.statements, sqlite_ms=round(metrics.sql_ns / 1e6, 2),
                          pass_ms=round(elapsed * 1000, 2))), flush=True)


ENDPOINT = "https://fixture.invalid/graphql"


def seed_native(path, target):
    scope = f"fixture|{target.value}|merchant|connection"
    journal = SyncJournal(str(path), scope)
    active = [f"q{i}" for i in range(10)]
    with journal._db() as db:
        conn = db._get_conn()
        conn.executemany("""INSERT INTO SyncOrders(scope,internal_id,external_id,submission)
            VALUES(?,?,?,'TERMINAL')""", [(scope, f"h{i:04}", f"d-h{i:04}") for i in range(1000)])
        conn.executemany("INSERT INTO SyncOrders(scope,internal_id) VALUES(?,?)",
                         [(scope, key) for key in active])
        conn.executemany("""INSERT INTO DeliveryMapping(external_delivery_id,internal_delivery_id,status)
            VALUES(?,?,?)""", [(f"d-h{i:04}", f"h{i:04}", DeliveryStatus.DELIVERED.value)
                               for i in range(1000)])
    return journal, active


CONFIG = SimpleNamespace(velide_server=ENDPOINT, native=SimpleNamespace(
    merchant_id="00000000-0000-0000-0000-000000000001",
    connection_id="00000000-0000-0000-0000-000000000002"))


async def native(directory):
    journal, active = seed_native(directory / "native.db", TargetSystem.CDS)
    client = NativeVelide("fixture", CONFIG, TargetSystem.CDS)
    incremental = "changed" in inspect.signature(journal.active_orders).parameters
    for scenario, changes in (("periodic", []), ("one-change", ["q0"]), ("ten-changes", active)):
        async def run(http):
            client._client = http
            if incremental:
                ids, audit = journal.active_orders(changes, [], not changes, not changes)
            else:
                ids = [row["internal_id"] for row in journal.active_orders()]
            for start in range(0, len(ids), 100):
                states = await client.order_states(ids[start:start + 100])
                if incremental and start + 100 >= len(ids):
                    journal.native_states(states, False, audit=audit)
                else:
                    journal.native_states(states, False)

        await measure("native-cds", scenario, run)


async def farmax(directory, size):
    class OfflineClient(NativeVelide):
        async def __aenter__(self):
            return self  # measure() owns the mock transport.

        async def __aexit__(self, *args):
            pass

    journal, _ = seed_native(directory / f"feed{size}.db", TargetSystem.FARMAX)
    journal.accept_change_page(dict(afterSequence="0", eventSequence="0", headSequence="0",
                                    resyncRequired=False, events=[]))

    async def run(http):
        client = OfflineClient("fixture", CONFIG, TargetSystem.FARMAX)
        client._client = http
        gateway = SimpleNamespace(is_ready=lambda: True, get_client=lambda: client)
        result = await NativeFeedWorker(gateway, journal, lambda: True).reconcile()
        assert not result["debt"] and not result["more"]
        assert len(result["publications"][0][0]) == size

    await measure("native-farmax", f"feed-{size}", run, events=size)


async def legacy(directory, size):
    store = RecoveryStore(str(directory / f"legacy{size}.db"), "merchant", "Farmax", "branch")
    with store.transaction() as db:
        db.executemany("""INSERT INTO DeliveryMapping(external_delivery_id,internal_delivery_id,status)
            VALUES(?,?,?)""", [(f"d{i}", str(i), DeliveryStatus.DELIVERED.value) for i in range(size)])
        db.executemany("INSERT INTO IntegrationExecution VALUES(?,?,'reviewed')",
                       [(f"d{i}", "previous") for i in range(size)])

    async def run(http):
        client = SimpleNamespace(_client=http, _api_config=SimpleNamespace(velide_server=ENDPOINT))
        source = IntegrationHistory(client, "merchant", baselines=store.baselines())
        assert await JointRecovery(store, source).run() == size

    await measure("scoped-legacy", f"no-events-{size}", run)
    assert store.head()[1:] == ("end", "10") and not store.pending()


async def main():
    with tempfile.TemporaryDirectory() as directory:
        await native(Path(directory))
        for size in (1, 10, 100):
            await farmax(Path(directory), size)
        for size in (1, 10, 100, 1000):
            await legacy(Path(directory), size)


if __name__ == "__main__":
    asyncio.run(main())
