"""Single-delivery failures through the production history adapter and Qt worker."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from api.integration_history import IntegrationHistory, STOP_REFUSALS
from api.sqlite_manager import DeliveryStatus, SQLiteManager
from services.integration_recovery import JointRecovery, RecoveryBlocked, RecoveryStore
from services.reconciliation_service import RecoveryWorker


def test_scoped_cds_cannot_start_without_receipt_connector(tmp_path):
    from backend_profiles import add_provisioned_profiles
    from config import ReconciliationConfig, TargetSystem, config
    from main import build_services

    path = tmp_path / "cds.db"
    settings = config.model_copy(update={
        "target_system": TargetSystem.CDS, "sqlite_path": str(path),
        "reconciliation": ReconciliationConfig(merchant_id="merchant", branch_id="1"),
    })
    with pytest.raises(ValueError, match="integração nativa do CDS"):
        build_services(settings)
    with pytest.raises(ValueError, match="CDS legado"):
        add_provisioned_profiles({}, settings.model_dump(), tmp_path, path)
    assert not path.exists()


def mapped_store(tmp_path, order=("A", "B")):
    store = RecoveryStore(str(tmp_path / "tracking.db"), "merchant", "Farmax", "1")
    with SQLiteManager(store.path) as db:
        for delivery in order:
            assert db.add_delivery_mapping(delivery, {"A": "1.0", "B": "2"}[delivery], DeliveryStatus.ADDED)
    for delivery in order:
        store.establish_execution_checkpoint(delivery, delivery + "-prior", "reviewed")
    with store.transaction() as db:
        db.execute("UPDATE IntegrationScope SET installation='i',admin_cursor='prior',frontier='1'")
    return store


def entry(number, action):
    row = dict(eventId=str(number), deliveryId="B", action=action, publication=str(number),
               archiveSequence=str(number), installationId="i", kind="DELIVERY", payload={})
    if action.startswith("ROUTE_"):
        row.update(kind="ROUTE", routeId="route", conventional=dict(
            executionId="execution", courierId="courier",
            occurredAt=f"2026-10-01T{number + 8}:00:00-03:00",
        ))
    return row


class Archive:
    def __init__(self):
        self.client = Mock()
        self.client.__aenter__ = AsyncMock()
        self.client.__aexit__ = AsyncMock(return_value=False)
        self.client._client.post = AsyncMock(side_effect=self.post)
        self.gateway = Mock()
        self.gateway.get_client.return_value = self.client
        self.failure = "Authoritative conventional execution unavailable"
        self.removed = None
        self.calls = []
        self.admin = [entry(2, "DELIVERY_RECONCILED"), entry(3, "DELIVERY_REOPENED")]

    async def post(self, url, json):
        variables = json["variables"]
        cursor = variables.get("afterCursor")
        data = dict(snapshotSequence="10", installationId="i")
        error = None
        if "reconciliationChanges" in json["query"]:
            self.calls.append(("admin", cursor))
            field = "reconciliationChanges"
            data.update(entries=self.admin, executionCoverageComplete=True,
                        nextCursor="admin-end", exhausted=True)
        elif "historyDeliveryStates" in json["query"]:
            assert variables["snapshotSequence"] == "10"
            field = "historyDeliveryStates"
            ids = variables["deliveryIds"]
            self.calls.append(("state", ids[0]) if len(ids) == 1 else ("group", tuple(ids)))
            if "A" in ids and self.failure:
                data, error = None, self.failure
            else:
                data.update(deliveries=[dict(
                    deliveryId=delivery, status="COMPLETED" if delivery == "B" else "PENDING",
                    deletedAt=self.removed if delivery == "A" else None,
                    outcomeReconciliationId=None, fulfilledByCourierId=None,
                    archiveSequence="10", installationId="i", executionCoverageComplete=True,
                ) for delivery in ids])
        else:
            assert variables["snapshotSequence"] == "10"
            fields = {}
            for suffix in ([""] if "deliveryId" in variables else ["0", "1"]):
                delivery = variables["deliveryId" + suffix]
                cursor = variables["afterCursor" + suffix]
                self.calls.append(("events", delivery, cursor))
                entries = []
                if delivery == "B" and cursor == "B-prior":
                    entries = self.admin + [entry(4, "ROUTE_STARTED"), entry(5, "ROUTE_COMPLETED")]
                result = dict(data, entries=entries, executionCoverageComplete=True,
                              nextCursor=delivery + "-end", exhausted=True)
                fields["events" + suffix if suffix else "historyEntityEvents"] = dict(
                    success=True, error=None, data=result)
            response = Mock()
            response.json.return_value = {"data": fields}
            return response
        response = Mock()
        response.json.return_value = {"data": {field: dict(success=not error, error=error, data=data)}}
        return response


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_unresolved_reference_holds_only_its_checkpoint_across_restart(tmp_path, qtbot, order, caplog):
    archive, connector = Archive(), Mock()
    store = mapped_store(tmp_path, order)
    assert tuple(row[0] for row in store.mappings()) == order
    finished, errors = [], []

    def recover():
        worker = RecoveryWorker(archive.gateway, store, connector)
        worker.signals.done.connect(finished.append)
        worker.signals.error.connect(errors.append)
        worker.run()
        assert not worker.write_failed

    for attempt in range(2):
        recover()
        assert not finished and len(errors) == attempt + 1
        assert "1 (A): Authoritative conventional execution unavailable" in errors[-1]
        assert any("Pedido 1:" in getattr(record, "user_message", "") for record in caplog.records)
        assert store.head() == ("i", "prior", "1")
        assert store.execution_cursor("A") == "A-prior"
        assert store.execution_cursor("B") == "B-end"
        assert archive.calls.count(("group", order)) == attempt + 1
        assert archive.calls.count(("state", "A")) == archive.calls.count(("state", "B")) == attempt + 1
        with store.transaction() as db:
            assert db.execute("SELECT delivery_id FROM IntegrationProjection").fetchall() == [("B",)]
            assert db.execute("SELECT count(*) FROM IntegrationEvent").fetchone() == (4,)
            assert db.execute("SELECT count(*) FROM IntegrationEffect WHERE state='confirmed'").fetchone() == (2,)
        store = RecoveryStore(store.path, "merchant", "Farmax", "1")

    archive.failure = None
    recover()
    assert finished == [2] and len(errors) == 2
    assert store.head() == ("i", "admin-end", "10")
    assert store.execution_cursor("A") == "A-end"
    assert archive.calls.count(("admin", "prior")) == 3
    assert archive.calls.count(("events", "A", "A-prior")) == 1
    assert archive.calls.count(("events", "B", "B-end")) == 2
    assert [call.args[0]["type"] for call in connector.apply_effect.call_args_list] == [
        "START_ROUTE", "COMPLETE_DELIVERY",
    ]
    assert not store.pending()


@pytest.mark.parametrize("reason", STOP_REFUSALS)
def test_stop_refusal_blocks_previous_outbox_but_not_sibling(tmp_path, reason, qtbot):
    archive, connector = Archive(), Mock()
    store = mapped_store(tmp_path)
    with store.transaction() as db:
        event = dict(deliveryId="A", eventId="before", origin="CONVENTIONAL", sourceKind="ROUTE",
                     routeId="first", executionId="first", archiveSequence="1", effectOrder=1)
        store.save_effect(db, "i", "1.0", event, dict(type="START_ROUTE", occurredAt="2026-10-01T09:00:00Z",
                                                    courierId="courier"))
    archive.failure = reason
    with pytest.raises(RecoveryBlocked, match="Unresolved mappings"):
        asyncio.run(RecoveryWorker(archive.gateway, store, connector).recover())
    assert store.execution_cursor("A") == "A-prior" and store.execution_cursor("B") == "B-end"
    assert store.head()[2] == "1"
    RecoveryStore(store.path, *store.scope).dispatch(connector)
    assert [c.args[0]["deliveryId"] for c in connector.apply_effect.call_args_list] == ["B", "B"]


@pytest.mark.parametrize("problem", ["index", "transport", "installation", "snapshot", "coverage", "graphql"])
def test_shared_or_ambiguous_read_errors_stop_before_next_mapping(tmp_path, problem):
    store, archive = mapped_store(tmp_path), Archive()

    async def fail(url, json):
        if "historyDeliveryStates" in json["query"]:
            if problem == "transport":
                raise OSError("connection lost")
            if problem == "index":
                archive.failure = "History publication index is incomplete at this snapshot"
            if problem in ("snapshot", "installation", "coverage"):
                archive.failure = None
        response = await archive.post(url, json)
        payload = response.json.return_value
        if "historyDeliveryStates" in payload["data"]:
            data = payload["data"]["historyDeliveryStates"]["data"]
            if problem == "graphql":
                payload["errors"] = [{"message": "GraphQL request failed"}]
            if problem in ("snapshot", "installation"):
                data["deliveries"][0]["executionCoverageComplete"] = False
                if problem == "installation":
                    data["installationId"] = data["deliveries"][0]["installationId"] = "other"
                else:
                    data["snapshotSequence"] = "11"
        if "historyEntityEvents" in payload["data"]:
            payload["data"]["historyEntityEvents"]["data"]["executionCoverageComplete"] = False
        return response

    archive.client._client.post.side_effect = fail
    source = IntegrationHistory(archive.client, "merchant")
    source.batch_size = 1
    with pytest.raises(OSError if problem == "transport" else RecoveryBlocked):
        asyncio.run(JointRecovery(store, source).run())
    assert ("state", "B") not in archive.calls
    assert store.head() == ("i", "prior", "1")
    assert store.execution_cursor("B") == "B-prior"
    assert store.pending() == []


@pytest.mark.parametrize("problem", ["baseline", "unavailable", "state", "second-page"])
def test_local_evidence_gaps_do_not_commit_partial_pages_or_discard_obligations(tmp_path, problem):
    store, archive = mapped_store(tmp_path), Archive()
    archive.failure = None
    with store.transaction() as db:
        if problem == "baseline":
            db.execute("DELETE FROM IntegrationExecution WHERE delivery_id='A'")
        store.save_effect(db, "i", "1.0", dict(
            eventId="prior", sourceKind="ROUTE", deliveryId="A", origin="CONVENTIONAL",
            archiveSequence="1", effectOrder=1, routeId="old", executionId="old",
        ), dict(type="START_ROUTE", courierId="c", occurredAt="2026-10-01T10:00:00-03:00"))
    prior, = store.pending()

    async def fail(url, json):
        response = await archive.post(url, json)
        variables = json["variables"]
        payload = response.json.return_value["data"]
        if variables.get("deliveryIds") == ["A"]:
            data = payload["historyDeliveryStates"]["data"]
            if problem == "unavailable":
                data.update(deliveries=[], unavailableDeliveryIds=["A"])
            elif problem == "state":
                data["deliveries"][0].update(status=None, executionCoverageComplete=False)
        if variables.get("deliveryId") == "A":
            result = payload["historyEntityEvents"]
            if variables.get("afterCursor") == "A-prior":
                result["data"].update(entries=[dict(entry(6, "ROUTE_STARTED"), deliveryId="A")],
                                      exhausted=False, nextCursor="A-partial")
            else:
                result.update(success=False, data=None, error="Conventional execution source unavailable")
        return response

    archive.client._client.post.side_effect = fail
    source = IntegrationHistory(archive.client, "merchant")
    source.batch_size = 1
    with pytest.raises(RecoveryBlocked, match=r"1 \(A\)"):
        asyncio.run(JointRecovery(store, source).run())
    assert store.head() == ("i", "prior", "1")
    if problem != "baseline":
        assert store.execution_cursor("A") == "A-prior"
    assert store.execution_cursor("B") == "B-end"
    assert [effect for effect in store.pending() if effect["deliveryId"] == "A"] == [prior]
    assert len(store.pending()) == 3


def test_scoped_dashboard_rehydrates_archived_rows_and_distinguishes_partial_sync(
        tmp_path, qtbot, monkeypatch):
    from types import SimpleNamespace

    from PyQt5.QtCore import QThreadPool, Qt
    from PyQt5.QtGui import QFont

    from config import ReconciliationConfig, config
    from main import build_services
    from models.delivery_table_model import DeliveryRowStatus
    from models.farmax_models import FarmaxDelivery
    from presenters.dashboard_presenter import DashboardPresenter
    from services.integration_recovery import RecoveryDeferred
    from services.strategies.farmax_strategy import FarmaxStrategy
    from visual.screens.dashboard_screen import DashboardScreen

    store, archive, connector = mapped_store(tmp_path), Archive(), Mock()
    archive.failure = None
    archive.removed = "2026-10-02T12:00:00Z"
    with store.transaction() as db:
        db.execute("UPDATE DeliveryMapping SET status='ENTREGUE'")
    pool = Mock()
    pool.start.side_effect = lambda worker: worker.run()
    monkeypatch.setattr(QThreadPool, "globalInstance", lambda: pool)
    monkeypatch.setattr("visual.fonts.fonts", {"regular_small": QFont()})
    now = Mock(return_value=1000.0)
    for module in ("services.integration_recovery", "models.delivery_table_model"):
        monkeypatch.setattr(module + ".time", SimpleNamespace(time=now))
    checkout = RecoveryDeferred("Pré-venda aberta no caixa.", "CHECKOUT_PENDING")
    connector.apply_effect.side_effect = [
        None, checkout, checkout, RecoveryDeferred("Confirme a saída.", "DEPARTURE_PENDING"), None,
    ]

    def details(cd_vendas, pending_only):
        assert not pending_only
        return [FarmaxDelivery(cd_venda=sale, nome="Cliente", tempendereco=f"Rua {sale}",
                               data="2026-10-01", hora="10:00:00") for sale in cd_vendas]

    completed, partial, errors = [], [], []

    def start():
        services = build_services(config.model_copy(update={
            "sqlite_path": store.path, "reconciliation": ReconciliationConfig(
                enabled=False, merchant_id="merchant", branch_id="1",
            ),
        }))
        erp = Mock()
        erp.fetch_deliveries_by_id.side_effect = details
        recovery, tracking = services.reconciliation, services.tracking_persistence
        tracking.journal.journal.checkout_warning_minutes = 5
        strategy = FarmaxStrategy(Mock(), erp, tracking, Mock(), recovery, services.deliverymen_retriever)
        strategy._ingestor.start = Mock()
        services.deliveries.set_strategy(strategy)
        screen = DashboardScreen()
        qtbot.addWidget(screen)
        presenter = DashboardPresenter(SimpleNamespace(dashboard_screen=screen), services, Mock(), strategy)
        presenter.inbox.timer.stop()  # No unrelated address inbox work at Qt teardown.
        recovery._gateway.get_client = archive.gateway.get_client
        recovery._gateway.is_ready = lambda: True
        recovery.connector = connector
        recovery.sync_finished.connect(completed.append)
        recovery.sync_partial.connect(lambda read, pending: partial.append((read, pending)))
        recovery.sync_error.connect(errors.append)
        strategy.start_listening()
        recovery.config.enabled = True
        return presenter, screen, recovery

    def row(sale):
        model = screen.deliveries_table.model()
        index = model.index(model._id_map[sale], 1)
        return index.data(), index.data(Qt.ToolTipRole) or ""

    presenter, screen, recovery = start()
    assert screen.deliveries_table.model().rowCount() == 0
    recovery.trigger_reconciliation()
    assert not recovery._busy and not errors and not completed and partial == [(2, 1)]
    assert "Velide" in screen.footer.freshness.text() and "Farmax: 1" in screen.footer.freshness.text()
    assert screen.footer.last_read is not None
    assert row("1")[0] == "Removida"
    assert row("2")[0] == "Aguardando caixa"
    assert "Velide: Entregue" in row("2")[1] and "retorno das 13:00" in row("2")[1]
    assert "Pré-venda aberta" in row("2")[1] and "0 min" in row("2")[1]
    assert recovery.tracking_service.get_active_monitored_ids() == []
    assert recovery.tracking_service.get_current_status(2) == DeliveryStatus.DELIVERED
    presenter._strategy.stop_listening()

    now.return_value += 6 * 60
    presenter, screen, recovery = start()
    # Before any network read or retry, restore the dashboard from disk.
    assert row("1")[0] == "Removida"
    assert row("2")[0] == "Conferir pré-venda" and "6 min" in row("2")[1]
    recovery.trigger_reconciliation()
    assert partial == [(2, 1)] * 2 and not completed
    assert "6 min" in row("2")[1]
    # A stale import callback cannot overwrite either archived row.
    for sale in ("1", "2"):
        presenter._services.deliveries.delivery_update.emit(sale, DeliveryRowStatus.ADDED)
    assert row("1")[0] == "Removida" and row("2")[0] == "Conferir pré-venda"
    recovery.trigger_reconciliation()
    assert partial == [(2, 1)] * 3 and not completed
    assert row("2")[0] == "Farmax pendente" and "Confirme a saída" in row("2")[1]
    assert "6 min" in row("2")[1] and "caixa" not in row("2")[1]
    recovery.trigger_reconciliation()
    assert completed == [2] and not errors
    assert row("2") == ("Entregue", "") and row("1")[0] == "Removida"
    assert "Lista:" in screen.footer.freshness.text() and "pend." not in screen.footer.freshness.text()
    assert store.outstanding_sales() == {}
    presenter._strategy.stop_listening()
