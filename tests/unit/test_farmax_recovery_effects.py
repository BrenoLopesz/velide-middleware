import sqlite3
from datetime import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from connectors.farmax.farmax_repository import FarmaxRepository
from services.integration_recovery import RecoveryBlocked, digest


@pytest.fixture
def repository():
    # Isolated SQL contract test; never connects to a deployed Firebird/ERP.
    sqlite3.register_adapter(time, lambda value: value.isoformat())
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(text("CREATE TABLE VELIDE_EFFECT_RECEIPTS (EFFECT_KEY TEXT PRIMARY KEY, PAYLOAD_HASH TEXT)"))
        schema = Path(__file__).parents[1] / "fixtures/farmax_observer.sql"
        for statement in schema.read_text().split(";"):
            if statement.strip():
                db.execute(text(statement))
        db.execute(text("INSERT INTO VENDEDORES VALUES(42,1,'Active courier','E','A')"))
        db.execute(text("UPDATE ENTREGAS SET CD_VENDA=1"))
        db.execute(text("UPDATE VENDAS SET CD_VENDA=1"))
    return FarmaxRepository(engine)


def effect(kind="COMPLETE_DELIVERY"):
    return dict(
        origin="CONVENTIONAL", type=kind, effectKey=kind,
        sourceEventId="source", deliveryId="delivery", internalId="1",
        routeId="new-route", executionId="new-execution",
        source_context=dict(sale_id="1", branch_id="1", customer_id="10",
                            delivery_date="2026-11-11", sale_date="2026-11-11",
                            address="Rua A, 1", item_keys=[["101", "1"], ["102", "2"]]),
        occurredAt="2026-10-01T14:35:00-03:00",
    )


def test_idempotent_erp_receipt_and_recorded_time(repository):
    repository.apply_integration_effect(effect("START_ROUTE"), "42")
    repository.apply_integration_effect(effect())
    repository.apply_integration_effect(effect("START_ROUTE"), "42")
    repository.apply_integration_effect(effect())
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT HORA_SAIDA,HORA_CHEGADA,STATUS FROM ENTREGAS")).fetchone() == (
            "14:35:00", "14:35:00", "V"
        )
        assert db.execute(text("SELECT count(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 2
        assert db.execute(text("SELECT CONCLUIDO,STATUS,HORAFINAL FROM VENDAS")).fetchone() == (
            "S", "V", "11:05:00"
        )


def test_missing_sale_rolls_back_business_write_and_receipt(repository):
    with repository._engine.begin() as db:
        db.execute(text("DELETE FROM VENDAS"))
    with pytest.raises(RecoveryBlocked, match="VENDAS"):
        repository.apply_integration_effect(effect())
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "R"
        assert db.execute(text("SELECT count(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 0


def test_admin_and_missing_physical_time_never_write(repository):
    for invalid in (
        dict(effect(), origin="ADMINISTRATIVE"),
        dict(effect(), occurredAt=None),
        dict(effect(), occurredAt="2026-10-01T14:35:00"),
    ):
        with pytest.raises(RecoveryBlocked):
            repository.apply_integration_effect(invalid)
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 0


def test_same_key_different_payload_is_not_an_idempotent_retry(repository):
    repository.apply_integration_effect(effect())
    with pytest.raises(RecoveryBlocked, match="mismatch"):
        repository.apply_integration_effect(dict(effect(), occurredAt="2026-10-01T16:00:00-03:00"))


def test_uncertain_legacy_effect_verification_is_read_only(repository):
    assert repository.verify_integration_effect(effect()) is None
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "R"
    repository.apply_integration_effect(effect())
    assert repository.verify_integration_effect(effect()) is True
    with pytest.raises(RecoveryBlocked, match="differs"):
        repository.verify_integration_effect(dict(effect(), occurredAt="2026-10-01T16:00:00-03:00"))


def test_old_receipt_does_not_certify_a_different_manual_arrival_or_authorize_replay(repository):
    request = dict(effect(), occurredAt="2026-11-11T13:00:00-03:00")
    with repository._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='12:55:00'"))
        db.execute(text("UPDATE VENDAS SET STATUS='V'"))
        db.execute(text("INSERT INTO VELIDE_EFFECT_RECEIPTS VALUES(:key,:payload)"),
                   {"key": request["effectKey"], "payload": digest(request)})
    with pytest.raises(RecoveryBlocked, match="diverge"):
        repository.verify_integration_effect(request)
    with pytest.raises(RecoveryBlocked, match="diverge"):
        repository.apply_integration_effect(request)
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT HORA_CHEGADA FROM ENTREGAS")).scalar() == "12:55:00"
        assert db.execute(text("SELECT PAYLOAD_HASH FROM VELIDE_EFFECT_RECEIPTS")).scalar() == digest(request)


@pytest.mark.parametrize("start,driver", [
    ("2026-10-01T11:00:00-03:00", None),
    ("2026-10-01T15:00:00-03:00", 42),
    ("2026-10-01T11:00:00", 42),
])
def test_unverified_scoped_departure_cannot_replace_a_manual_return(repository, start, driver):
    request = dict(effect(), startedAt=start, courierId="courier")
    with repository._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='V',HORA_CHEGADA='12:55:00'"))
    with pytest.raises(RecoveryBlocked):
        repository.apply_integration_effect(request, driver)
    assert repository.verify_integration_effect(request) is None
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT HORA_CHEGADA FROM ENTREGAS")).scalar() == "12:55:00"


def test_scoped_receipt_compares_available_courier_and_departure_evidence(repository):
    request = dict(effect(), startedAt="2026-10-01T11:00:00-03:00", courierId="courier")
    repository.apply_integration_effect(request, 42)
    assert repository.verify_integration_effect(request, 42) is True
    with repository._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET CD_ENTREGADOR=5"))
    with pytest.raises(RecoveryBlocked, match="diverge"):
        repository.verify_integration_effect(request, 42)
    with repository._engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET CD_ENTREGADOR=42,HORA_SAIDA='11:10:00'"))
    with pytest.raises(RecoveryBlocked, match="diverge"):
        repository.verify_integration_effect(request)


def test_lost_dispatch_reply_can_be_confirmed_after_courier_mapping_removed(repository, tmp_path):
    from api.sqlite_manager import SQLiteManager, DeliveryStatus
    from services.integration_recovery import RecoveryStore
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater

    path = str(tmp_path / "mapping.db")
    RecoveryStore(path, "merchant", "Farmax", "1")
    with SQLiteManager(path) as db:
        db.add_delivery_mapping("delivery", "1", DeliveryStatus.ADDED)
        db.add_mapping("courier", "42")
    dispatch = dict(effect("START_ROUTE"), courierId="courier")
    updater = FarmaxDeliveryUpdater(repository, None, path)
    updater.apply_effect(dispatch)  # ERP committed; caller crashes before local confirmation.
    with SQLiteManager(path) as db:
        db.delete_mapping_by_velide_id("courier")
    # A restart only needs the committed receipt, not today's courier roster.
    FarmaxDeliveryUpdater(repository, None, path).apply_effect(dispatch)
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 1
        assert db.execute(text("SELECT CD_ENTREGADOR,STATUS FROM ENTREGAS")).fetchone() == (
            42, "R",
        )


@pytest.mark.parametrize("change", [
    "UPDATE VENDAS SET CD_FILIAL=2 WHERE ID_PRODUTO=101",
    "UPDATE VENDAS SET STATUS='C'",
    "UPDATE VENDAS SET STATUS='I'",
    "UPDATE VENDAS SET STATUS='D'",
    "UPDATE VENDAS SET ID_PRODUTO=999 WHERE ID_PRODUTO=101",
    "UPDATE VENDAS SET TEMPENDERECO='other'",
    "UPDATE PARAMETROS SET CD_FILIAL=2",
])
def test_ineligible_sale_cannot_commit_a_receipt(repository, change):
    with repository._engine.begin() as db:
        db.execute(text(change))
    with pytest.raises(RecoveryBlocked):
        repository.apply_integration_effect(effect())
    with repository._engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM VELIDE_EFFECT_RECEIPTS")).scalar() == 0
        assert db.execute(text("SELECT STATUS FROM ENTREGAS")).scalar() == "R"
