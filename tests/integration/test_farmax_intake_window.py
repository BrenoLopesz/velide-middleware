"""Exercise the actual installed journal, RC queue replay and discovery paths."""
from datetime import date, datetime
import sqlite3

import pytest
from sqlalchemy import text

from api.sync_journal import SyncJournal
from backend_profiles import ownership_for, prepare_profile_state
from connectors.farmax.farmax_repository import FarmaxRepository
from local_upgrade import upgrade_installation
from main import build_services
from test_automatic_upgrade import installed
from test_firebird_dialect import firebird as firebird
from utils.source_identity import configured_scope, configured_source_identity


def receipt(key, day):
    return {"internal_id": key, "createdAt": day + "T23:30:00-03:00",
            "source_context": {"sale_date": day, "delivery_date": day, "branch_id": "1"}}


@pytest.fixture
def startup(tmp_path, qtbot):
    config, database, _, _ = installed(tmp_path)
    upgrade = upgrade_installation(config, tmp_path)
    with sqlite3.connect(str(database)) as conn:
        # São Paulo is still on the 12th. The boundary must not move at restart.
        conn.execute("UPDATE UpgradeInstallation SET adopted_at='2026-11-13 01:10:00'")
    registry, profiles = prepare_profile_state(upgrade.settings, tmp_path)
    profile = profiles["legacy"]
    owner = ownership_for(registry, "legacy")
    previous = SyncJournal(str(database), configured_scope(profile),
                           configured_source_identity(profile), "America/Sao_Paulo", owner)
    stacks = []

    def start():
        services = build_services(profile, upgrade, owner)
        stacks.append(services)
        return services.tracking_persistence.journal.journal

    yield previous, start
    for services in stacks:
        services.deliveries.stop_listening()
        services.tracking_persistence._cleanup_service.stop_routine()
        services.tracking_persistence.journal.pool.waitForDone()


def test_previous_rc_queue_and_interrupted_ownership_receipt_do_not_replay(startup):
    previous, start = startup
    for key in ("201", "202", "203"):
        previous.accept(key, receipt(key, "2026-11-11"))
    previous.imported("203", "remote-203")
    previous.cancel("203", "remote-203")
    attempted = previous.claim()
    assert attempted["internal_id"] == "201"
    previous.freeze_request("201", {"idempotencyKey": "201"})
    previous.ownership.registry.intake("204", receipt("204", "2026-11-11"))
    previous.accept("205", receipt("205", "2026-11-12"))
    for restart in range(2):
        journal = start()
        assert journal.farmax_since == datetime(2026, 11, 12, 22, 10)
        rows = {row["internal_id"]: row for row in journal.restore()}
        assert {k for k, row in rows.items() if row.get("historical_hold")} == {"201", "202", "203", "204"}
        assert rows["201"]["request"] and rows["201"]["attempts"] == 1
        assert rows["203"]["external_id"] == "remote-203"
        assert rows["123"]["external_id"] == "old-delivery"
        assert not journal.dispatch_is_current("201", 1, "ADD")
        with pytest.raises(ValueError):
            journal.retry_work("202")
        if not restart:
            assert journal.claim()["internal_id"] == "205"
            journal.imported("205", "remote-205")
        assert journal.claim() is None


def test_pending_scan_overlap_and_saved_retries_cannot_revive_history(startup, farmax_stack):
    previous, start = startup
    _, engine = farmax_stack
    previous.observe_source([("farmax:123", {"sale_id": "123"})], 2)
    journal = start()
    repo = FarmaxRepository(engine, journal=journal)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S'"))
        conn.execute(text("INSERT INTO DELIVERYLOG VALUES(1,123,'INSERT','2026-11-11 11:00:00')"))
        conn.execute(text("INSERT INTO DELIVERYLOG VALUES(2,123,'INSERT','2026-11-12 23:00:00')"))
    assert repo.fetch_pending_ids() == []
    assert [item.id for item in repo.fetch_recent_changes_by_id(2)] == [2]
    assert repo.fetch_deliveries_by_id((123,)) == []
    assert journal.source_state()["pending"] == []
    assert repo.fetch_deliveries_by_id((123,), pending_only=False)[0].sale_id == 123
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET DATA='2026-11-12'"))
    assert not repo.fetch_deliveries_by_id((123,))  # Old sale with a newer delivery date.
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET DATA_CAIXA='2026-11-12'"))
    assert not repo.fetch_deliveries_by_id((123,))  # Earlier on the same local day.
    with engine.begin() as conn:
        conn.execute(text("UPDATE VENDAS SET HORA='22:11:00'"))
    assert repo.fetch_pending_ids() == [123]
    assert repo.fetch_deliveries_by_id((123,))[0].sale_id == 123
    assert journal.claim() is None


def test_real_firebird_pending_scan_and_overlapping_log_window(startup, request):
    _, start = startup
    _, engine = request.getfixturevalue("firebird")
    repo = FarmaxRepository(engine, journal=start())
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S'"))
        conn.execute(text("UPDATE DELIVERYLOG SET LOGDATE=:old"), {"old": datetime(2026, 11, 11)})
    assert repo.fetch_pending_ids() == []
    assert repo.fetch_recent_changes_by_id(1) == []
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET DATA=:day"), {"day": date(2026, 11, 12)})
        conn.execute(text("UPDATE DELIVERYLOG SET LOGDATE=:now"), {"now": datetime(2026, 11, 12, 23)})
    assert repo.fetch_pending_ids() == [123]
    assert repo.fetch_recent_changes(datetime(2026, 11, 12))
