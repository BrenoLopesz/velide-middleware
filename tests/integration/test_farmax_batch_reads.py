"""Statement budgets and evidence isolation for the two Farmax readers."""
from collections import Counter
from contextlib import contextmanager

import pytest
from sqlalchemy import event, text

from api.sync_journal import SyncJournal
from connectors.farmax.cancellation import cancellation_progress
from connectors.farmax.farmax_repository import FarmaxRepository
from test_firebird_dialect import firebird  # noqa: F401


def seed_sales(engine, count):
    ids = tuple(range(123, 123 + count))
    copies = [{"id": key} for key in ids[1:]]
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=NULL,HORA_SAIDA=NULL"))
        if copies:
            db.execute(text("""INSERT INTO ENTREGAS (CD_VENDA,CD_FILIAL,CD_CLIENTE,NOME,BAIRRO,DATA,STATUS)
                SELECT :id,CD_FILIAL,CD_CLIENTE,NOME,BAIRRO,DATA,STATUS FROM ENTREGAS WHERE CD_VENDA=123"""), copies)
            db.execute(text("""INSERT INTO VENDAS
                SELECT :id,CD_FILIAL,CD_CLIENTE,ID_PRODUTO,ORDEM,CD_PRODUTO,ID_VENDA,DATA_CAIXA,HORA,
                TEMPENDERECO,TEMPREFERENCIA,STATUS,CONCLUIDO,ENTREGA,TIPO_VENDA,TROCA,PRECO_TOTAL,HORAFINAL,CHEQUE
                FROM VENDAS WHERE CD_VENDA=123"""), copies)
    return ids


@contextmanager
def selects(engine):
    counts = Counter()

    def record(conn, cursor, statement, *args):
        sql = statement.upper().split()
        if sql[0] == "SELECT":
            counts[sql[sql.index("FROM") + 1]] += 1

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield counts
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("backend", ["farmax_stack", "firebird"])
def test_status_reads_one_delivery_set_for_a_full_tracker_batch(request, backend):
    repo, engine = request.getfixturevalue(backend)
    ids = seed_sales(engine, 50)[::-1]
    with selects(engine) as queries:
        rows = repo.fetch_sales_statuses_by_id(ids)
    assert queries == {"PARAMETROS": 1, "VENDAS": 1, "ENTREGAS": 1}
    assert [row.id for row in rows] == [key for key in ids for _ in range(2)]
    assert all(row.evidence_complete and row.pending_delivery and row.snapshot_item_count == 2 for row in rows)


def test_status_groups_keep_ambiguities_and_log_evidence_local(farmax_stack):
    repo, engine = farmax_stack
    seed_sales(engine, 6)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ENTREGAS(CD_VENDA, CD_FILIAL) VALUES(124,2)"))
        db.execute(text("UPDATE ENTREGAS SET CD_FILIAL=2 WHERE CD_VENDA=125"))
        db.execute(text("UPDATE VENDAS SET STATUS='C' WHERE CD_VENDA=123 AND ORDEM=1"))
        db.execute(text("UPDATE VENDAS SET STATUS='I' WHERE CD_VENDA IN (126,127)"))
        db.execute(text("DELETE FROM ENTREGAS WHERE CD_VENDA IN (126,127)"))
        db.execute(text("INSERT INTO DELIVERYLOG VALUES(1,126,'DELETE','2026-11-11 12:00:00')"))
        db.execute(text("INSERT INTO DELIVERYLOG VALUES(2,127,'DELETE','2026-11-11 12:00:00')"))
        db.execute(text("INSERT INTO DELIVERYLOG VALUES(3,127,'INSERT','2026-11-11 12:01:00')"))
        db.execute(text("DELETE FROM VENDAS WHERE CD_VENDA=128"))
    with selects(engine) as queries:
        rows = repo.fetch_sales_statuses_by_id((128, 125, 123, 126, 124, 127, 123.0))
    assert queries == {"PARAMETROS": 1, "VENDAS": 1, "ENTREGAS": 1, "DELIVERYLOG": 2}
    assert len(rows) == 11 and not rows[0].item_present
    decisions = [cancellation_progress([r for r in rows if r.id == key])["decision"] for key in range(123, 129)]
    assert decisions == ["ACTIVE", "UNRESOLVED", "UNRESOLVED", "CANCEL", "UNRESOLVED", "UNRESOLVED"]


@pytest.mark.parametrize("backend", ["farmax_stack", "firebird"])
def test_intake_and_restoration_read_bounded_pages(request, backend):
    repo, engine = request.getfixturevalue(backend)
    ids = seed_sales(engine, 101)
    with engine.begin() as db:
        db.execute(text("INSERT INTO CLIENTES VALUES(11,1,'222')"))
        for table in ("ENTREGAS", "VENDAS"):
            db.execute(text("UPDATE " + table + " SET CD_CLIENTE=11 WHERE CD_VENDA=124"))
            db.execute(text("UPDATE " + table + " SET CD_CLIENTE=12 WHERE CD_VENDA=125"))
        db.execute(text("UPDATE ENTREGAS SET STATUS='R' WHERE CD_VENDA=223"))
    with selects(engine) as queries:
        orders = repo.fetch_deliveries_by_id(ids[:100])
    assert queries == {"PARAMETROS": 1, "VENDAS": 1, "ENTREGAS": 1, "CLIENTES": 1}
    assert [row.sale_id for row in orders] == list(ids[:100])
    assert [row.customer_contact for row in orders[:4]] == ["111", "222", None, "111"]
    assert orders[1].source_context["customer_id"] == "11"
    with selects(engine) as queries:
        restored = repo.fetch_deliveries_by_id(ids + (123.0,), pending_only=False)
    assert queries == {"PARAMETROS": 1, "VENDAS": 2, "ENTREGAS": 2, "CLIENTES": 2}
    assert [row.sale_id for row in restored] == list(ids)
    assert restored[:100] == orders


def test_detail_review_does_not_poison_valid_neighbors(tmp_path, farmax_stack):
    _, engine = farmax_stack
    ids = seed_sales(engine, 7)
    journal = SyncJournal(str(tmp_path / "intake.db"), "legacy|Farmax")
    repo = FarmaxRepository(engine, journal)
    journal.observe_source([("farmax:" + str(key), {"sale_id": str(key)}) for key in ids], None, True)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ENTREGAS(CD_VENDA, CD_FILIAL) VALUES(124,2)"))
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='other' WHERE CD_VENDA=125 AND ORDEM=2"))
        db.execute(text("DELETE FROM ENTREGAS WHERE CD_VENDA=126"))
        db.execute(text("UPDATE VENDAS SET CD_FILIAL=2 WHERE CD_VENDA=127 AND ORDEM=1"))
        db.execute(text("ALTER TABLE CLIENTES RENAME TO PREVIOUS"))
        db.execute(text("CREATE TABLE CLIENTES AS SELECT * FROM PREVIOUS"))
        db.execute(text("INSERT INTO CLIENTES VALUES(11,1,'222'),(11,1,'333')"))
        db.execute(text("UPDATE ENTREGAS SET CD_CLIENTE=11 WHERE CD_VENDA=128"))
        db.execute(text("UPDATE VENDAS SET CD_CLIENTE=11 WHERE CD_VENDA=128"))
    assert [row.sale_id for row in repo.fetch_deliveries_by_id(ids)] == [123, 129]
    with journal._db() as db:
        failed = dict(db._get_conn().execute("SELECT source_id,last_error FROM SyncSource WHERE last_error IS NOT NULL"))
    assert set(failed) == {"farmax:" + str(i) for i in range(124, 129)}
    assert failed["farmax:128"] == "Ambiguous composite customer identity"
