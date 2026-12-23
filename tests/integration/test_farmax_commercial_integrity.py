"""Synthetic sale, register, payment and fiscal evidence across logistics writes."""
import sqlite3

import pytest
from sqlalchemy import event, text

from connectors.farmax.errors import FarmaxEvidenceError
from test_farmax_delivery_repairs import payload, pending
from test_farmax_undo_redo import ZONE, apply, delivery
from test_firebird_dialect import benign_firebird, firebird  # noqa: F401
from test_restored_write_fences import seeded


def financial_rows(engine):
    with engine.connect() as conn:
        return {name: conn.execute(text("SELECT * FROM " + name)).all()
                for name in ("CAIXA", "PAGAMENTOS", "FISCAL")}


def add_financial_rows(engine):
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE PAGAMENTOS(CD_VENDA INTEGER, AMOUNT INTEGER)"))
        conn.execute(text("CREATE TABLE FISCAL(CD_VENDA INTEGER, INVOICE_REF VARCHAR(30))"))
        conn.execute(text("ALTER TABLE VENDAS ADD CUSTOM_TAX INTEGER"))
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO PAGAMENTOS VALUES(123,15)"))
        conn.execute(text("INSERT INTO PAGAMENTOS VALUES(123,15)"))
        conn.execute(text("INSERT INTO FISCAL VALUES(123,'synthetic-reference')"))


@pytest.mark.parametrize("sql,field", [
    ("UPDATE VENDAS SET CUSTOM_TAX=1 WHERE ORDEM=1", "VENDAS.CUSTOM_TAX"),
    ("UPDATE VENDAS SET HORAFINAL=NULL", "VENDAS.HORAFINAL"),
    ("UPDATE VENDAS SET PRECO_TOTAL=0", "VENDAS.PRECO_TOTAL"),
    ("UPDATE VENDAS SET STATUS='V' WHERE ORDEM=2", "sale-item"),
    ("UPDATE ENTREGAS SET ID_OPERADOR_CAIXA_ORIGINAL=1", "ENTREGAS.ID_OPERADOR_CAIXA_ORIGINAL"),
    ("UPDATE CAIXA SET ID_OPERADORCAIXA=1", "CAIXA"),
    ("INSERT INTO PAGAMENTOS VALUES(123,15)", "PAGAMENTOS"),
    ("DELETE FROM FISCAL WHERE CD_VENDA=123", "FISCAL"),
])
def test_delivery_only_trigger_changes_roll_back_on_departure(farmax_stack, sql, field):
    repo, engine = farmax_stack
    pending(engine)
    add_financial_rows(engine)
    before = financial_rows(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TRIGGER SIDE_EFFECT AFTER UPDATE ON ENTREGAS BEGIN " + sql + "; END"))
        sales = conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all()
    with pytest.raises(FarmaxEvidenceError, match=field):
        repo.apply_delivery_effect(123, payload(repo, "IN_ROUTE"), ZONE)
    assert financial_rows(engine) == before
    assert delivery(engine) == ("S", None, None, None)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all() == sales
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 0


def test_firebird_delivery_trigger_cannot_change_linked_fiscal_or_cashier_rows(firebird):  # noqa: F811
    repo, engine = firebird
    pending(engine)
    add_financial_rows(engine)
    before = financial_rows(engine)
    with engine.begin() as conn:
        conn.execute(text("""CREATE TRIGGER INDIRECT_WRITE FOR ENTREGAS ACTIVE AFTER UPDATE AS BEGIN
            UPDATE FISCAL SET INVOICE_REF=NULL WHERE CD_VENDA=NEW.CD_VENDA;
            UPDATE CAIXA SET VALOR=0 WHERE CD_VENDA=NEW.CD_VENDA;
            END"""))
    with pytest.raises(FarmaxEvidenceError, match="FISCAL|CAIXA"):
        repo.update_delivery_as_in_route(123, 5, "12:00:00")
    assert delivery(engine) == ("S", None, None, None)
    assert financial_rows(engine) == before


def test_firebird_undo_preserves_commercial_data_and_item_ownership_on_trigger_failure(
        tmp_path, benign_firebird, remote_state):  # noqa: F811
    repo, engine = benign_firebird
    journal = seeded(tmp_path, repo)
    journal.native_states([remote_state()])
    apply(journal, repo)
    before = delivery(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TRIGGER VENDAS_BIU0 FOR VENDAS ACTIVE BEFORE INSERT OR UPDATE POSITION 0 "
                          "AS BEGIN NEW.CHEQUE=''; END"))
        rows = conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all()
        versions = conn.execute(text("SELECT * FROM VELIDE_ITEM_GUARD ORDER BY ORDEM")).all()
    journal.native_states([remote_state("IN_TRANSIT", revision="2")])
    with pytest.raises(FarmaxEvidenceError, match=r"VENDAS\.CHEQUE"):
        apply(journal, repo)
    assert delivery(engine) == before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).all() == rows
        assert conn.execute(text("SELECT * FROM VELIDE_ITEM_GUARD ORDER BY ORDEM")).all() == versions
        assert conn.execute(text("SELECT COUNT(*) FROM VELIDE_PROJECTION_APPLY")).scalar() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 1


def test_native_status_only_through_reopen_and_new_item_audit(tmp_path, farmax_stack, remote_state):
    repo, engine = farmax_stack
    pending(engine)
    add_financial_rows(engine)
    before = financial_rows(engine)
    journal = seeded(tmp_path, repo)
    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cur, sql, *args: statements.append(sql))
    with engine.connect() as conn:
        original = [dict(row) for row in conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).mappings()]
    for revision, state in enumerate(("IN_TRANSIT", "COMPLETED", "PENDING", "COMPLETED"), 1):
        request = remote_state(state, revision=str(revision))
        if state == "PENDING":
            request["execution"] = None
        journal.native_states([request])
        assert apply(journal, repo)["outcome"] == "MATCHED"
        assert financial_rows(engine) == before
        with engine.connect() as conn:
            assert conn.execute(text("SELECT * FROM VENDAS ORDER BY ORDEM")).mappings().all() == [
                dict(row, STATUS="V" if state == "COMPLETED" else "S") for row in original]
    assert all(sql.startswith("UPDATE VENDAS SET STATUS=") for sql in statements
               if sql.startswith(("UPDATE VENDAS", "INSERT INTO VENDAS", "DELETE FROM VENDAS")))
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO VENDAS SELECT CD_VENDA,CD_FILIAL,CD_CLIENTE,103,3,
            CD_PRODUTO,ID_VENDA,DATA_CAIXA,HORA,TEMPENDERECO,TEMPREFERENCIA,'S',CONCLUIDO,ENTREGA,
            TIPO_VENDA,TROCA,PRECO_TOTAL,HORAFINAL,'new payment',11 FROM VENDAS WHERE ORDEM=1"""))
        conn.execute(text("""CREATE TRIGGER NEW_ITEM_PAYMENT AFTER UPDATE ON VENDAS
            WHEN OLD.ORDEM=3 BEGIN UPDATE VENDAS SET CHEQUE=NULL WHERE ORDEM=3; END"""))
    with sqlite3.connect(journal.path) as conn:
        conn.execute("UPDATE SyncEffects SET verified_at=0")
    journal.native_states([request])
    with pytest.raises(FarmaxEvidenceError, match=r"VENDAS\.CHEQUE"):
        apply(journal, repo)
    assert financial_rows(engine) == before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT STATUS,CHEQUE,CUSTOM_TAX FROM VENDAS WHERE ORDEM=3")).one() == (
            "S", "new payment", 11)
