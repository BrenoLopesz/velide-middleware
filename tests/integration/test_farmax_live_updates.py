import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from api import sync_journal
from api.sqlite_manager import SQLiteManager
from api.sync_journal import SyncJournal
from connectors.farmax.cancellation import cancellation_progress
from models.delivery_table_model import DeliveryRowStatus, sync_row_status
from test_address_cases import SCOPE
from test_farmax_undo_redo import ZONE, apply, delivery, set_pending
from test_native_change_feed import page
from test_restored_write_fences import seeded


def ack(journal, effect):
    assert journal.prepare_effect(effect["sequence"], effect["generation"])
    observation = {"IN_ROUTE": "DEPARTURE_FIELDS_MATCH", "DONE": "COMPLETED_FIELDS_MATCH",
                   "WAITING": "WAITING_FIELDS_MATCH"}[effect["operation"]]
    assert journal.effect_result(effect["sequence"], generation=effect["generation"], observation=observation)


def test_old_audits_yield_to_current_trips_and_progress_during_live_burst(tmp_path, remote_state, monkeypatch):
    now = 1800000000
    monkeypatch.setattr(sync_journal, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    journal = SyncJournal(str(tmp_path / "queue.db"), SCOPE, source_timezone=ZONE)
    journal.restore()
    with SQLiteManager(journal.path) as db:
        db.add_mapping("courier", "5")

    def states(ids, status, revision):
        return [remote_state(status, revision=str(revision), externalOrderId=str(i), deliveryId="d"+str(i),
                             jobId="j"+str(i), **({"execution": None} if status == "PENDING" else {})) for i in ids]

    old = states(range(101, 119), "COMPLETED", 1)
    current = range(201, 209)
    journal.native_states(old + states(current, "PENDING", 1))
    for _ in range(26):
        ack(journal, journal.next_effect())
    now += 75
    live = states(current, "IN_TRANSIT", 2)
    journal.native_states(live + old)
    journal = SyncJournal(journal.path, SCOPE, source_timezone=ZONE)
    seen, starts = [], []
    for tick in range(0, 180, 5):
        if tick % 15 == 0:
            journal.native_states(live + old, audit=journal.active_orders().audit)
        effect = journal.next_effect()
        now += 5
        if not effect:
            continue
        if effect["audit"]:
            seen.append(effect["internal_id"])
        else:
            starts.append(tick + 5)
        ack(journal, effect)
    assert starts == [5, 10, 15, 20, 25, 35, 40, 45]
    assert seen[:18] == [str(i) for i in range(101, 119)]


@pytest.mark.parametrize("proof", [True, False])
def test_local_change_requires_observation_after_action(tmp_path, farmax_stack, remote_state, proof, monkeypatch):
    now = 1.0
    monkeypatch.setattr(sync_journal, "perf_counter", lambda: now)
    monkeypatch.setattr("connectors.farmax.farmax_repository.perf_counter", lambda: now)
    repo, engine = farmax_stack
    set_pending(engine)
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state("PENDING", execution=None)])
    apply(journal, repo)
    stale = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    now += 0.001
    start = remote_state("IN_TRANSIT", revision="2")
    journal.native_states([start])
    now += 0.001
    journal.record_farmax_progress("123", cancellation_progress(repo.fetch_sales_statuses_by_id((123,))) if proof else stale)
    with engine.begin() as c:
        c.execute(text("UPDATE ENTREGAS SET STATUS='V',CD_ENTREGADOR=5,HORA_SAIDA='12:03:00',HORA_CHEGADA='12:05:00'"))
        c.execute(text("UPDATE VENDAS SET STATUS='V'"))
    journal = SyncJournal(journal.path, journal.scope, source_timezone=ZONE)
    result = apply(journal, repo)
    assert result["outcome"] == ("RETURN_PRESERVED" if proof else "PARTIAL")
    assert delivery(engine)[0] == ("V" if proof else "R")
    with sqlite3.connect(journal.path) as db:
        db.execute("UPDATE SyncEffects SET verified_at=0")
    journal.native_states([start])
    row = journal.get_order("123")
    assert sync_row_status(row).name == result["outcome"] and row["projection_reason"] == result["reason"]
    assert apply(journal, repo)["outcome"] == result["outcome"]
    journal.native_states([remote_state(revision="3")])
    assert apply(journal, repo)["outcome"] == "MATCHED"
    assert delivery(engine)[3] == "13:00:00"
    if not proof:
        with sqlite3.connect(journal.path) as db:
            events = db.execute("SELECT evidence FROM SyncFarmaxDecisions WHERE decision='PROJECTION'")
            assert any(json.loads(e[0])["outcome"] == "PARTIAL" for e in events)


@pytest.mark.parametrize("status", ["IN_TRANSIT", "COMPLETED"])
def test_dirty_restart_keeps_unverified_farmax_status_pending(tmp_path, farmax_stack, remote_state, status):
    repo, engine = farmax_stack
    set_pending(engine)
    journal = seeded(tmp_path, repo, scope=SCOPE)
    journal.native_states([remote_state(status, deliveryId="00000000-0000-0000-0000-000000000003")])
    journal.accept_change_page(page(revision="2"))
    row, = SyncJournal(journal.path, SCOPE, source_timezone=ZONE).restore()
    assert sync_row_status(row) == DeliveryRowStatus.WRITE_PENDING
    assert delivery(engine)[0] == "S"
