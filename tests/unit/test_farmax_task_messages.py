"""Farmax task alerts through the real Qt logger and strategy signal connections."""
import logging
from datetime import datetime
from unittest.mock import Mock

import pytest
from PyQt5.QtCore import QThreadPool

from connectors.farmax.farmax_setup import FarmaxSetup
from connectors.farmax.farmax_worker import FarmaxWorker
from models.farmax_models import DeliveryLog, FarmaxDelivery
from services.strategies.farmax_strategy import FarmaxStrategy
from utils.log_handler import QLogHandler


@pytest.fixture
def dashboard(qapp, caplog):
    caplog.set_level(logging.INFO)
    rows = []
    handler = QLogHandler()
    handler.setLevel(logging.INFO)
    handler.new_log.connect(lambda timestamp, level, text: rows.append((level, text)))
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield rows
    finally:
        root.removeHandler(handler)
        handler.close()


@pytest.fixture
def strategy(qapp, mocker):
    pool = mocker.patch.object(QThreadPool, "globalInstance").return_value
    pool.start.side_effect = lambda worker: worker.run()
    repository = Mock()
    repository.fetch_recent_changes.return_value = []
    repository.fetch_sales_statuses_by_id.return_value = []
    persistence = Mock(journal=None, recovery_store=None)
    persistence.is_tracked.return_value = False
    persistence.get_active_monitored_ids.return_value = []
    persistence.get_tracked_ids.return_value = []
    service = FarmaxStrategy(Mock(), repository, persistence, Mock(), Mock(), Mock())
    service.start_listening()
    try:
        yield service
    finally:
        service.stop_listening()


def test_missing_pool_names_only_new_orders_and_tracking_continues(strategy, dashboard, caplog):
    strategy._ingestor._thread_pool = None
    strategy._persistence.get_active_monitored_ids.return_value = [4310]
    strategy._on_persistence_hydrated()
    strategy._ingestor.start()
    strategy._status_tracker.start()
    strategy.stop_listening()

    strategy._repository.fetch_sales_statuses_by_id.assert_called_once_with(cd_vendas=(4310,))
    assert dashboard == [
        ("Info", "Iniciando a busca de pedidos no Farmax…"),
        ("Crítico", "Não foi possível buscar novos pedidos no Farmax. Acione o suporte."),
        ("Info", "Interrompendo a busca de pedidos no Farmax…"),
    ]
    assert "ThreadPool não inicializado!" in caplog.text
    assert "O ingestor já está em execução." in caplog.text
    assert "O Rastreador de Status já está em execução." in caplog.text


@pytest.mark.parametrize("query_failure", [True, False])
def test_poll_failure_has_one_alert_and_retains_signal_and_traceback(strategy, dashboard, caplog, query_failure):
    if query_failure:
        strategy._repository.fetch_recent_changes.side_effect = RuntimeError("Firebird timeout")
        detail = "Falha ao executar 'fetch_recent_changes' no Farmax: Firebird timeout"
    else:
        strategy._repository.fetch_recent_changes.return_value = [object()]  # Missing log ID.
        detail = "Falha ao processar lote de logs Farmax"
    errors = []
    strategy._ingestor.error_occurred.connect(errors.append)
    strategy._ingestor.start()

    assert dashboard[1:] == [("Erro", "Não foi possível buscar novos pedidos no Farmax.")]
    assert len(errors) == 1 and errors[0].startswith("Erro na consulta de entregas: ")
    assert "Erro no rastreamento: " + errors[0] in caplog.text
    assert any(record.getMessage() == detail and record.exc_info for record in caplog.records)
    assert not strategy._ingestor._is_processing_cycle


def test_reading_an_order_does_not_show_a_decimal_reference(strategy, dashboard, caplog):
    now = datetime.now()
    strategy._repository.fetch_recent_changes.return_value = [
        DeliveryLog(id=1, action="INSERT", cd_venda=4310, logdate=now)
    ]
    strategy._repository.fetch_deliveries_by_id.return_value = [
        FarmaxDelivery(cd_venda=4310, nome="Cliente", tempendereco="Rua A", data=now.date(), hora=now.time())
    ]
    strategy._ingestor.start()

    assert dashboard[1:] == [
        ("Info", "Verificando uma possível entrega no Farmax."),
        ("Info", "Lendo o pedido 4310 do Farmax."),
    ]
    assert "Ingerindo novo pedido: 4310.0" in caplog.text


def test_status_batches_share_one_alert_per_poll_including_processing_errors(strategy, dashboard, caplog):
    strategy._persistence.get_active_monitored_ids.return_value = list(range(1, 52))
    strategy._repository.fetch_sales_statuses_by_id.side_effect = RuntimeError("SQL timeout")
    tracker = strategy._status_tracker
    tracker.start()
    alert = ("Erro", "Não foi possível consultar a situação das entregas no Farmax.")
    assert dashboard == [alert]
    assert caplog.text.count("Erro no worker de status:") == 2
    assert not tracker._is_processing

    strategy._repository.fetch_sales_statuses_by_id.side_effect = None
    strategy._repository.fetch_sales_statuses_by_id.return_value = [object()]
    tracker._execute_poll_cycle()
    assert dashboard == [alert, alert]
    assert "Erro no rastreamento:" in caplog.text


def test_failed_restoration_still_starts_remote_services(strategy, dashboard, caplog):
    strategy._persistence.get_tracked_ids.return_value = [4310]
    strategy._repository.fetch_deliveries_by_id.side_effect = RuntimeError("Firebird offline")
    strategy._on_persistence_hydrated()

    assert dashboard[1:] == [("Erro", "Não foi possível carregar as entregas anteriores do Farmax.")]
    assert "Erro ao restaurar entregas: Falha ao executar 'fetch_deliveries_by_id'" in caplog.text
    strategy._websockets.start_service.assert_called_once()


@pytest.mark.parametrize("notice", [
    "Pedido 123: leitura pendente no Farmax. A consulta será repetida automaticamente.",
    "Farmax: leitura pendente de 2 pedidos. A consulta será repetida automaticamente.",
])
def test_detail_worker_keeps_diagnostics_and_only_the_ingestor_notice_is_shown(strategy, dashboard, caplog, notice):
    strategy._repository.fetch_deliveries_by_id.side_effect = RuntimeError("SQL timeout")
    worker = FarmaxWorker.for_fetch_deliveries_by_id(strategy._repository, (123,))
    failures = []
    worker.signals.failure.connect(failures.append)
    worker.run()
    detail = "Falha ao executar 'fetch_deliveries_by_id' no Farmax: SQL timeout"
    assert failures == [{"message": detail, "kind": "TRANSIENT"}]
    assert detail in caplog.text and "RuntimeError: SQL timeout" in caplog.text
    strategy._ingestor.error_occurred.emit(notice)
    assert dashboard == [("Erro", notice)]


def test_deliverymen_query_has_its_own_alert_and_preserves_callback(strategy, dashboard):
    strategy._repository.fetch_deliverymen.side_effect = RuntimeError("SQL timeout")
    errors = []
    strategy.fetch_deliverymen(Mock(), errors.append)
    assert errors == ["Falha ao executar 'fetch_deliverymen' no Farmax: SQL timeout"]
    assert dashboard == [("Erro", "Não foi possível consultar os entregadores no Farmax.")]


@pytest.mark.parametrize("cause, guidance", [
    ("SQL timeout", "Não foi possível atualizar a entrega no Farmax."),
    ("O entregador ainda não está relacionado ao Farmax. Confira o vínculo de entregadores.",
     "Confira o vínculo em “Configurar Entregadores”."),
])
def test_update_failure_keeps_method_in_journal_but_not_in_alert(strategy, dashboard, cause, guidance):
    updater = strategy._updater
    updater._running = True
    updater._journal = Mock()
    updater._journal.journal.apply_effect.side_effect = RuntimeError(cause)
    updater._execute({"sequence": 1, "generation": 2, "operation": "DONE", "internal_id": "4310"})

    result = updater._journal.submit.call_args
    assert result.args[:3] == ("effect_result", 1, f"Falha ao executar 'observe' no Farmax: {cause}")
    assert dashboard == []
    result.kwargs["success"](True)
    assert dashboard == [("Erro", f"Atualização do Farmax pendente (4310): {guidance}")]


def test_setup_conflict_keeps_object_names_and_report_in_diagnostics(dashboard, caplog):
    setup = FarmaxSetup(Mock())
    setup.inspect_capabilities = Mock(return_value={
        "conflicts": ["DELIVERYLOG possui esquema incompatível"],
        "present_triggers": ["TRG_ADD_DELIVERY"],
    })
    report = setup.initial_setup()
    assert dashboard == [("Aviso", "A leitura de novos pedidos do Farmax precisa de verificação pelo suporte.")]
    assert report["created_objects"] == []
    assert "DELIVERYLOG possui esquema incompatível" in caplog.text
    assert "TRG_ADD_DELIVERY" in caplog.text
