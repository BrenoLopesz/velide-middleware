from types import SimpleNamespace

import pytest
from sqlalchemy import text

from api.sqlite_manager import SQLiteManager
from connectors.farmax.errors import FarmaxMappingMissing
from presenters.deliverymen_mapping_presenter import choices, validate_links
from test_farmax_undo_redo import ZONE, apply, delivery
from test_firebird_dialect import firebird  # noqa: F401
from test_restored_write_fences import seeded


def shared(engine):
    with engine.begin() as db:
        db.execute(text("ALTER TABLE VENDEDORES ADD VENDEOUTRALOJA CHAR(1)"))
    with engine.begin() as db:
        db.execute(text("UPDATE VENDEDORES SET NOME='Ana'"))
        db.execute(text("UPDATE VENDEDORES SET VENDEOUTRALOJA='S' WHERE CD_VENDEDOR=6"))
        for row in ("7,2,'Local only','E','A','N'", "8,2,'Inactive','E','I','S'",
                    "9,2,'Sales','V','A','S'", "10,2,'Unknown','E','A',NULL"):
            db.execute(text("INSERT INTO VENDEDORES VALUES(" + row + ")"))


@pytest.mark.parametrize("backend", ["farmax_stack", "firebird"])
def test_roster_and_new_departure_recheck_permission(request, backend, caplog):
    repo, engine = request.getfixturevalue(backend)
    assert [c.id for c in repo.fetch_deliverymen()] == ["5"]
    assert "VENDEOUTRALOJA" in caplog.text
    shared(engine)
    local = repo.fetch_deliverymen()
    assert choices(local) == {"Ana · 5": "5", "Ana · 6 · Filial 2": "6"}
    remote = [SimpleNamespace(id="remote")]
    selection = {"remote": "Ana · 6 · Filial 2"}
    assert validate_links(selection, {}, remote, local) == {"remote": "6"}
    with pytest.raises(ValueError, match="outro vínculo"):
        validate_links(selection, {"hidden": "6.0"}, remote, local)
    with engine.begin() as db:
        db.execute(text("UPDATE VENDEDORES SET VENDEOUTRALOJA='N' WHERE CD_VENDEDOR=6"))
    assert [c.id for c in repo.fetch_deliverymen()] == ["5"]
    with pytest.raises(FarmaxMappingMissing):
        repo.update_delivery_as_in_route(123, 6, "12:00:00")
    assert delivery(engine)[1] == 5
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=6,HORA_SAIDA=NULL"))
    with pytest.raises(FarmaxMappingMissing):
        repo.update_delivery_as_in_route(123, 6, "12:00:00")
    assert delivery(engine)[:3] == ("S", 6, None)
    with engine.begin() as db:
        db.execute(text("UPDATE VENDEDORES SET VENDEOUTRALOJA='S' WHERE CD_VENDEDOR=6"))
    repo.update_delivery_as_in_route(123, 6, "12:00:00")
    assert delivery(engine)[1] == 6


def test_hidden_duplicate_code_disqualifies_both_records(farmax_stack, caplog):
    repo, engine = farmax_stack
    shared(engine)
    with engine.begin() as db:
        db.execute(text("ALTER TABLE VENDEDORES RENAME TO PREVIOUS"))
        db.execute(text("CREATE TABLE VENDEDORES AS SELECT * FROM PREVIOUS"))
        db.execute(text("INSERT INTO VENDEDORES VALUES(6,3,'Hidden','E','A','N')"))
    assert [c.id for c in repo.fetch_deliverymen()] == ["5"]
    assert "duplicado" in caplog.text
    with pytest.raises(FarmaxMappingMissing):
        repo.update_delivery_as_in_route(123, 6, "12:00:00")


@pytest.mark.parametrize("status,expected", [("IN_TRANSIT", "R"), ("COMPLETED", "V")])
def test_current_execution_resumes_once_with_verified_shared_link(tmp_path, farmax_stack, remote_state, status, expected):
    repo, engine = farmax_stack
    shared(engine)
    with engine.begin() as db:
        db.execute(text("""CREATE TRIGGER COUNT_WRITES AFTER UPDATE ON ENTREGAS BEGIN
            INSERT INTO DELIVERYLOG VALUES(1,NEW.CD_VENDA,'UPDATE',CURRENT_TIMESTAMP); END"""))
    journal = seeded(tmp_path, repo)
    # Confirm a real route transition so this check exercises a queued write
    # over the existing assignment, including a link saved after the attempt.
    journal.native_states([remote_state("PENDING", execution=None)])
    with SQLiteManager(journal.path) as db:
        db.delete_mapping_by_velide_id("courier")
    state = remote_state(status, revision="2")
    journal.native_states([state])
    effect = journal.next_effect()
    with pytest.raises(FarmaxMappingMissing):
        journal.prepare_effect(effect["sequence"], effect["generation"])
    with SQLiteManager(journal.path) as db:
        db.add_many_mappings([("courier", "6.0")])
        with pytest.raises(ValueError):
            db.add_many_mappings([("alias", "6")])
    with engine.begin() as db:
        db.execute(text("UPDATE VENDEDORES SET VENDEOUTRALOJA='N' WHERE CD_VENDEDOR=6"))
    with pytest.raises(FarmaxMappingMissing):
        journal.apply_effect(effect["sequence"], effect["generation"], repo, ZONE, lambda: True)
    assert delivery(engine)[:2] == ("R", 5)
    with engine.begin() as db:
        db.execute(text("UPDATE VENDEDORES SET VENDEOUTRALOJA='S' WHERE CD_VENDEDOR=6"))
    apply(journal, repo)
    journal.native_states([state])
    assert delivery(engine)[:2] == (expected, 6)
    assert journal.next_effect() is None and not journal.claim()
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 1
