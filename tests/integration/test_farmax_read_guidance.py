from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from api.sync_journal import SyncJournal
from connectors.farmax.farmax_delivery_ingestor import FarmaxDeliveryIngestor, FarmaxIngestorConfig
from connectors.farmax.farmax_repository import FarmaxRepository
from utils.log_messages import dashboard_message


def test_failed_reads_show_scheduled_delays_then_resume_periodic_checks(qtbot, caplog):
    repository = Mock()
    repository.fetch_deliveries_by_id.side_effect = OSError("database unavailable")
    config = FarmaxIngestorConfig(max_retries=2, base_backoff_ms=1250)
    ingestor = FarmaxDeliveryIngestor(repository, SimpleNamespace(journal=None), config)
    ingestor._thread_pool = SimpleNamespace(start=lambda worker: worker.run())
    ingestor._is_running = ingestor._is_processing_cycle = True
    ingestor._poll_timer.start(config.poll_interval_ms)
    messages = []
    ingestor.error_occurred.connect(messages.append)
    try:
        ingestor._fetch_details_payload((4310.0,))
        for milliseconds, label in [(1250, "1,25 s"), (2500, "2,5 s")]:
            assert not ingestor._poll_timer.isActive()
            assert ingestor._retry_timer.isActive() and ingestor._retry_timer.interval() == milliseconds
            assert not messages
            record = next(r for r in reversed(caplog.records) if r.name == ingestor._logger.name)
            assert "database unavailable" in record.getMessage()
            assert dashboard_message(record) == f"Pedido 4310: leitura pendente no Farmax. Nova tentativa em {label}."
            ingestor._retry_timer.stop()
            ingestor._retry_timer.timeout.emit()
        assert repository.fetch_deliveries_by_id.call_count == 3
        assert messages == ["Pedido 4310: leitura pendente no Farmax. A consulta será repetida automaticamente."]
        assert ingestor._poll_timer.isActive() and not ingestor._is_processing_cycle
    finally:
        ingestor.stop()


@pytest.mark.parametrize("problem,guidance,diagnostic", [
    ("UPDATE VENDAS SET HORA='11:01:00' WHERE ORDEM=2",
     "Confira endereço, referência e horário dos itens", "Conflicting item address/reference/time values"),
    ("UPDATE VENDAS SET CD_CLIENTE=11 WHERE ORDEM=2",
     "Confira se a venda e a entrega têm o mesmo cliente", "Sale and delivery customer identities disagree"),
])
def test_detail_conflict_names_order_and_action_without_losing_evidence(
        tmp_path, farmax_stack, caplog, problem, guidance, diagnostic):
    _, engine = farmax_stack
    journal = SyncJournal(str(tmp_path / "source.db"), "legacy|Farmax")
    journal.observe_source([("farmax:123", {"sale_id": "123"})], 5, True)
    repository = FarmaxRepository(engine, journal=journal)
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S'"))
        conn.execute(text(problem))
    for _ in range(2):
        assert repository.fetch_deliveries_by_id((123,)) == []
    records = [r for r in caplog.records if r.name == repository.logger.name]
    assert len(records) == 1
    assert diagnostic in records[0].getMessage()
    assert dashboard_message(records[0]) == f"Pedido 123: {guidance} no Farmax."
    assert journal.claim() is None
