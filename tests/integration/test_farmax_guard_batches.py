import logging
from collections import Counter

import pytest
from sqlalchemy import event, text

from api.farmax_dispatch import decision
from api.sync_journal import SyncJournal
from connectors.farmax.errors import FarmaxEvidenceError
from connectors.farmax.projection_ledger import ProjectionLedger
from test_address_cases import SCOPE
from test_farmax_undo_redo import delivery, set_pending
from test_firebird_dialect import firebird  # noqa: F401


def test_firebird_rechecks_ledger_and_trigger_on_each_attempt(firebird):
    _, engine = firebird
    ledger = ProjectionLedger(engine)
    ledger.ensure()
    assert ledger._installed_firebird()
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TRIGGER VELIDE_ITEM_VERSION INACTIVE")
    with pytest.raises(FarmaxEvidenceError, match="trigger"):
        ledger.ensure()
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TRIGGER VELIDE_ITEM_VERSION ACTIVE")
        conn.exec_driver_sql("ALTER TABLE VELIDE_ITEM_GUARD ADD EXTRA BIGINT")
    with pytest.raises(FarmaxEvidenceError, match="ledger"):
        ledger.ensure()


def test_firebird_guard_exact_types_nulls_and_duplicates_across_batches(firebird):
    repo, engine = firebird
    set_pending(engine)
    with engine.begin() as conn:
        for i in range(47):
            conn.exec_driver_sql(f"CREATE TABLE EXTRA{i} (CD_VENDA DOUBLE PRECISION, AMOUNT NUMERIC(14,2), "
                                 "CODE VARCHAR(32), CHECKED_ON DATE)")
    with engine.begin() as conn:
        for i in range(47):
            conn.exec_driver_sql(f"INSERT INTO EXTRA{i} VALUES(123, {i}.05, 'A', '2026-11-11')")
        conn.exec_driver_sql("INSERT INTO EXTRA0 VALUES(123, 0.05, 'A', '2026-11-11')")
        conn.exec_driver_sql("INSERT INTO EXTRA7 VALUES(123, NULL, NULL, NULL)")
        conn.exec_driver_sql("INSERT INTO EXTRA46 VALUES(999, 123.45, 'unrelated', NULL)")
        expected = {table: Counter(tuple(r) for r in conn.exec_driver_sql(
            f"SELECT * FROM {table} WHERE CD_VENDA=123")) for table in ["CAIXA"] + [f"EXTRA{i}" for i in range(47)]}
        statements = []
        event.listen(conn, "before_cursor_execute", lambda c, cur, sql, *args: statements.append(sql))
        before = repo._related_records(conn, 123)
        assert before == expected == repo._related_records(conn, 123, before)
        assert len(statements) == 13  # metadata + six requests per snapshot
    with engine.begin() as conn:
        conn.execute(text("""CREATE TRIGGER EXTRA_SIDE_EFFECT FOR ENTREGAS ACTIVE AFTER UPDATE AS BEGIN
            DELETE FROM EXTRA7 WHERE CD_VENDA=NEW.CD_VENDA AND AMOUNT IS NULL;
            END"""))
    with pytest.raises(FarmaxEvidenceError, match="EXTRA7"):
        repo.update_delivery_as_in_route(123, 5, "12:00:00")
    assert delivery(engine)[0] == "S"
    with engine.begin() as conn:
        assert repo._related_records(conn, 123) == expected


def test_decision_log_is_scoped_sanitized_and_after_commit(tmp_path, caplog):
    j = SyncJournal(str(tmp_path/"journal.db"), SCOPE)
    caplog.set_level(logging.INFO, logger="api.farmax_dispatch")
    with pytest.raises(ValueError):
        with j._db() as db:
            decision(db._get_conn(), SCOPE, "private-sale", "CONFIRMED", outcome="LINK")
            raise ValueError("rollback")
    with j._db() as db:
        conn = db._get_conn()
        conn.execute("SAVEPOINT first")
        decision(conn, SCOPE, "private-sale", "CONFIRMED", outcome="REMOTE_STATE")
        conn.execute("ROLLBACK TO first")
        decision(conn, SCOPE, "private-sale", "CONFIRMED", outcome="JOB", reason="private-destination")
        assert "Farmax committed" not in caplog.text
    assert "outcome=JOB" in caplog.text and "profile=native" in caplog.text
    assert "private-" not in caplog.text and "outcome=LINK" not in caplog.text and "REMOTE_STATE" not in caplog.text


def test_job_failure_link_and_erp_ack_are_distinct(tmp_path, caplog, farmax_stack, remote_state):
    from api.farmax_dispatch import FarmaxDispatch
    from test_address_cases import payload
    from test_farmax_undo_redo import apply, ZONE
    repo, engine = farmax_stack
    set_pending(engine)
    journal = SyncJournal(str(tmp_path/"orders.db"), SCOPE, source_timezone=ZONE)
    journal.farmax_dispatch = FarmaxDispatch(journal, repo)
    journal.accept("123", payload(repo))
    journal.claim(native=True)
    journal.freeze_request("123", {"idempotencyKey": "original"})
    caplog.set_level(logging.INFO, logger="api.farmax_dispatch")
    assert journal.farmax_dispatch.preflight(journal.get_order("123"), lambda: True)
    assert journal.accepted_job("123", "private-job", 1)
    failed = remote_state(None, execution=None, deliveryId=None, jobId="private-job", importStatus="FAILED",
                          code="OUT_OF_DELIVERY_AREA", error="private-address")
    journal.native_states([failed])
    journal.native_states([failed])
    journal.native_states([remote_state("PENDING", execution=None, revision="2")])
    apply(journal, repo)
    events = [line for line in caplog.messages if line.startswith("Farmax committed")]
    assert [line.split("outcome=")[1].split()[0] for line in events] == [
        "TRANSMITTING", "JOB", "JOB_FAILED", "LINK", "MATCHED"]
    assert len({line.split("ref=")[1].split()[0] for line in events}) == 1
    assert "private-" not in str(events)
