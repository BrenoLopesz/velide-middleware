import sqlite3
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from api.backend_ownership import BackendOwnership, ProfileOwnership
from api.sync_journal import SyncJournal
from test_native_change_feed import page
from test_native_sync import client as native_client
from workers.velide_websockets_worker import VelideWebsocketsWorker


SCOPE = "fixture|CDS|merchant|source"


def seed(tmp_path, count=1000):
    journal = SyncJournal(str(tmp_path / "native.db"), SCOPE)
    journal.bootstrap_progress("end", True)
    with sqlite3.connect(journal.path) as db:
        db.executemany("""INSERT INTO SyncOrders(scope,internal_id,external_id,submission,job_id)
            VALUES(?,?,?,'TERMINAL',?)""",
            [(SCOPE, f"h{i:04}", f"d{i}", f"j{i}") for i in range(count)])
        db.executemany("INSERT INTO SyncOrders(scope,internal_id) VALUES(?,?)",
                       [(SCOPE, f"q{i}") for i in range(10)])
        # Retained unlinked tombstones are deliberately outside both sets.
        db.execute("""INSERT INTO SyncOrders(scope,internal_id,submission,job_id)
            VALUES(?,'closed','TERMINAL','closed-job')""", (SCOPE,))
    return journal


def observations(keys, **updates):
    return [dict(dict(externalOrderId=key, found=True, revision="2",
                      deliveryId=f"d{int(key[1:])}", deliveryStatus="COMPLETED",
                      execution=dict(id=f"r{key}", courierId="courier", status="COMPLETED",
                                     startedAt="2026-09-01T12:00:00Z", completedAt="2026-09-01T13:00:00Z"),
                      deleted=False, cancellation="NONE"), **updates) for key in keys]


def test_history_resumes_after_restart_wraps_and_observes_undo_redo(tmp_path):
    journal = seed(tmp_path)
    seen = []
    for i in range(10):
        plan = journal.active_orders()
        assert len(plan.ids) == 110
        assert plan.ids[:10] == [f"q{j}" for j in range(10)]
        history = plan.ids[10:]
        seen.extend(history)
        if i == 0:
            # Additions above the cutoff cannot starve the head of the next sweep.
            with sqlite3.connect(journal.path) as db:
                db.execute("""INSERT INTO SyncOrders(scope,internal_id,external_id,submission)
                    VALUES(?,'h9999','d9999','TERMINAL')""", (SCOPE,))
        states = observations(history)
        if i == 9:
            states[-1]["deliveryStatus"] = "IN_TRANSIT"
            states[-1]["execution"].update(status="IN_PROGRESS", completedAt=None)
        journal.native_states(states, False, audit=plan.audit)
        journal = SyncJournal(journal.path, SCOPE)
        assert journal.active_orders(["q3"], ["j2"], False, False).ids == ["q3", "h0002"]
    assert seen == [f"h{i:04}" for i in range(1000)]
    assert journal.get_order("h0999")["submission"] == "IMPORTED"
    assert "h0999" in journal.active_orders(audit=False).ids
    assert "h0000" in journal.active_orders().audit.ids
    journal.native_states(observations(["h0999"], revision="3"), False)
    assert journal.get_order("h0999")["submission"] == "TERMINAL"
    assert "h0999" not in journal.active_orders(audit=False).ids
    assert journal.bootstrap_status() == {"after": "end", "complete": True}
    assert not journal.feed_status()["initialized"]


def test_failure_rolls_back_audit_and_dirty_event_is_never_consumed(tmp_path):
    journal = seed(tmp_path, 105)
    journal.accept_change_page(page(internal="h0000"))
    first = journal.active_orders(poll=False)
    states = observations(first.ids, revision="10")
    states[-1]["deliveryId"] = "conflict"
    with pytest.raises(ValueError, match="conflicts"):
        journal.native_states(states, False, audit=first.audit)
    assert journal.get_order("h0001")["remote_revision"] is None
    assert journal.active_orders(poll=False) == first
    journal.native_states(observations(first.ids, revision="10"), False, audit=first.audit)
    assert journal.get_order("h0000")["remote_revision"] is None
    assert journal.dirty_orders() == [{"internal_id": "h0000"}]
    assert not journal.native_recovery_ready()
    assert journal.active_orders(poll=False).ids == [f"h{i:04}" for i in range(100, 105)]


def test_v10_upgrade_uses_bounded_indexes_for_poll_history_and_job_burst(tmp_path, monkeypatch):
    journal = seed(tmp_path)
    with sqlite3.connect(journal.path) as db:
        db.executescript("""
            DROP INDEX sync_job;
            DROP INDEX sync_active;
            DROP INDEX sync_history;
            PRAGMA user_version=10;
        """)
    original = journal._db
    statements = []

    @contextmanager
    def trace():
        with original() as manager:
            manager._get_conn().set_trace_callback(statements.append)
            yield manager

    monkeypatch.setattr(journal, "_db", trace)
    plan = journal.active_orders(["q5"], ["j500", "j999"])
    assert plan.ids[:3] == ["q5", "h0500", "h0999"]
    with sqlite3.connect(journal.path) as db:
        plans = [row[-1] for statement in statements if "SELECT internal_id FROM SyncOrders" in statement
                 for row in db.execute("EXPLAIN QUERY PLAN " + statement)]
    assert any("sync_job" in text and "job_id=?" in text for text in plans)
    assert any("sync_history" in text and "internal_id>?" in text for text in plans)
    assert any("sync_active" in text for text in plans)


def test_only_owned_scoped_hints_and_progress_across_transferred_page(tmp_path):
    journal = seed(tmp_path, 102)
    registry = BackendOwnership(tmp_path / "owners.db", "source")
    registry.register("native", SCOPE)
    registry.register("legacy", "legacy|CDS")
    registry.seed("legacy", [f"h{i:04}" for i in range(100)] + ["q1"])
    registry.seed("native", ["h0100", "h0101", "q0", "closed", "absent", "foreign"])
    journal.ownership = ProfileOwnership(registry, "native")
    with sqlite3.connect(journal.path) as db:
        db.execute("INSERT INTO SyncOrders(scope,internal_id,job_id) VALUES('other','foreign','other')")
        db.execute("UPDATE SyncOrders SET submission='IMPORTED',cancellation='ACKNOWLEDGED' WHERE internal_id='h0101'")
    hints = journal.active_orders(
        ["q1", "h0000", "h0100", "absent", "foreign", "closed", "q0"],
        ["j0", "j100", "j101", "closed-job", "other", "unknown"], False, False)
    assert hints.ids == ["h0100", "q0", "h0101"]
    assert journal.active_orders().ids == ["q0"]
    assert journal.active_orders().ids == ["q0", "h0100", "h0101"]
    assert registry.owner("h0000") == "legacy"


@pytest.mark.asyncio
async def test_cds_socket_routes_job_hint_and_falls_back_for_missing_id(monkeypatch):
    class Socket:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def subscribe(self, query, variable_values):
            yield {"integrationJobStatusUpdated": {"jobId": "job", "status": "COMPLETED"}}
            yield {"integrationJobStatusUpdated": {}}

    monkeypatch.setattr("workers.velide_websockets_worker.WebsocketsTransport", MagicMock())
    monkeypatch.setattr("workers.velide_websockets_worker.Client", Socket)
    socket = VelideWebsocketsWorker(native_client().config, MagicMock())
    events = []
    socket.signals.job_changed.connect(events.append)
    socket.signals.refresh_requested.connect(lambda: events.append("fallback"))
    await socket._subscribe_and_listen("test-token")
    assert events == ["job", "fallback"]
