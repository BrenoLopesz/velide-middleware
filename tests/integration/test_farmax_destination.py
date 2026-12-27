import json

import pytest
from sqlalchemy import text

from api.sync_journal import SyncJournal
from connectors.farmax.cancellation import cancellation_progress
from connectors.farmax.errors import FarmaxEvidenceError
from connectors.farmax.farmax_mapper import FarmaxMapper
from connectors.farmax.farmax_repository import FarmaxRepository
from test_farmax_batch_reads import seed_sales, selects
from test_firebird_dialect import firebird  # noqa: F401


@pytest.mark.parametrize("backend", ["farmax_stack", "firebird"])
def test_destination_precedence_and_sale_identity(request, backend):
    repo, engine = request.getfixturevalue(backend)
    ids = seed_sales(engine, 4)
    assert repo.fetch_deliveries_by_id((123,))[0].address == "Rua A, 1"  # older schema
    with engine.begin() as db:
        db.execute(text("ALTER TABLE ENTREGAS ADD ENDERECO VARCHAR(200)"))
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET ENDERECO=' Rua A, 10 ' WHERE CD_VENDA=123"))
        db.execute(text("UPDATE ENTREGAS SET ENDERECO='  ' WHERE CD_VENDA=124"))
        db.execute(text("UPDATE ENTREGAS SET ENDERECO='Rua A, 1' WHERE CD_VENDA=125"))
    with selects(engine) as queries:
        orders = [FarmaxMapper.to_order(row) for row in repo.fetch_deliveries_by_id(ids)]
    assert sum(queries.values()) == 4
    assert [order.address for order in orders] == ["Rua A, 10", "Rua A, 1", "Rua A, 1", "Rua A, 1"]
    assert (orders[0].neighbourhood, orders[0].reference) == ("Centro", "Near square")
    assert orders[0].source_context["address"] == "Rua A, 1"
    assert repo.fetch_sales_statuses_by_id((123,))[0].source_context == orders[0].source_context
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO=NULL WHERE CD_VENDA=123"))
    assert repo.fetch_deliveries_by_id((123,))[0].address == "Rua A, 10"
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='other' WHERE CD_VENDA=123 AND ORDEM=1"))
    with pytest.raises(FarmaxEvidenceError, match="referência diferente"):
        repo.fetch_deliveries_by_id((123,))


def test_later_edit_does_not_rewrite_a_receipt_or_break_cancellation(tmp_path, farmax_stack):
    repo, engine = farmax_stack
    seed_sales(engine, 1)
    with engine.begin() as db:
        db.execute(text("ALTER TABLE ENTREGAS ADD ENDERECO VARCHAR(200)"))
        db.execute(text("UPDATE ENTREGAS SET ENDERECO='Rua A, 10'"))
    journal = SyncJournal(str(tmp_path / "receipt.db"), "legacy|Farmax")
    order = FarmaxMapper.to_order(repo.fetch_deliveries_by_id((123,))[0])
    journal.accept("123", dict(order.model_dump(mode="json", by_alias=True), internal_id="123"))
    journal.claim()
    journal.imported("123", "delivery")
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET ENDERECO='Rua A, 100'"))
    assert repo.fetch_deliveries_by_id((123,))[0].address == "Rua A, 100"
    progress = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    assert journal.record_farmax_progress("123", progress)["accepted"]
    assert json.loads(journal.get_order("123")["payload"])["address"] == "Rua A, 10"
    assert journal.claim() is None
    with engine.begin() as db:
        db.execute(text("DELETE FROM ENTREGAS"))
        db.execute(text("INSERT INTO DELIVERYLOG VALUES(1,123,'DELETE','2026-11-11 12:00:00')"))
    removed = cancellation_progress(repo.fetch_sales_statuses_by_id((123,)))
    assert journal.record_farmax_progress("123", removed)["request_cancel"]


def test_invalid_destination_is_reviewed_without_logging_input(farmax_stack, tmp_path, caplog):
    _, engine = farmax_stack
    ids = seed_sales(engine, 3)
    journal = SyncJournal(str(tmp_path / "review.db"), "legacy|Farmax")
    journal.observe_source([("farmax:" + str(key), {"sale_id": str(key)}) for key in ids], None, True)
    with engine.begin() as db:
        db.execute(text("ALTER TABLE ENTREGAS ADD ENDERECO VARCHAR(200)"))
        db.execute(text("UPDATE VENDAS SET TEMPENDERECO='  ' WHERE CD_VENDA=123"))
        db.execute(text("UPDATE ENTREGAS SET ENDERECO='NEVER_LOG', NOME=NULL WHERE CD_VENDA=124"))
    rows = FarmaxRepository(engine, journal).fetch_deliveries_by_id(ids)
    assert [row.sale_id for row in rows] == [125]
    assert "Informe o endereço" in caplog.text and "NEVER_LOG" not in caplog.text
