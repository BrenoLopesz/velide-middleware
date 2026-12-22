"""The installed troubleshooting command must not start workers or adopt data."""
import json
import os
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
import subprocess
import sys

from sqlalchemy import text
import yaml
import pytest

from api.sync_journal import SyncJournal
from backend_profiles import prepare_profile_state
from connectors.farmax.farmax_repository import FarmaxRepository
from connectors.farmax.inspection import _current_timestamp, _journal
from local_upgrade import upgrade_installation
from test_automatic_upgrade import installed
from test_firebird_dialect import firebird as firebird
from utils.source_identity import configured_scope, configured_source_identity


def inspect(config, *args):
    script = Path(__file__).parents[2] / "src" / "native_migration.py"
    command = [os.environ["VELIDE_UPGRADE_EXE"]] if os.environ.get("VELIDE_UPGRADE_EXE") else [sys.executable, str(script)]
    return subprocess.run(command + ["--inspect-farmax", "123", "--config", str(config), *args],
                          capture_output=True, text=True, timeout=45)


def test_read_only_inspection_of_open_presale_and_unowned_receipt(tmp_path, firebird):  # noqa: F811
    _, engine = firebird
    with engine.begin() as conn:
        conn.execute(text("UPDATE ENTREGAS SET STATUS='S'"))
        conn.execute(text("UPDATE VENDAS SET STATUS='P',CONCLUIDO='N'"))
    config, database, _, document = installed(tmp_path, mappings=False)
    document["farmax"].update(user=engine.url.username, password=engine.url.password, file=engine.url.database)
    config.write_text(yaml.safe_dump(document), encoding="utf8")
    settings = upgrade_installation(config, tmp_path).settings
    registry, _ = prepare_profile_state(settings, tmp_path)
    journal = SyncJournal(str(database), configured_scope(settings), configured_source_identity(settings))
    journal.observe_source([("farmax:123", {"sale_id": "123", "customerName": "PRIVATE"})], 17, True)
    journal.resolve_source("farmax:123", "Unknown sale item status")
    protected = [database, config, Path(registry.path)]
    before = [path.read_bytes() for path in protected]
    result = inspect(config)
    assert result.returncode == 0, result.stdout
    report = json.loads(result.stdout)
    assert report["entrada"] == "legacy" and report["proprietario"] is None
    row = report["conexoes"]["legacy"]
    assert row["origem"]["situacao_desconhecida_rc5"] == 1 and row["origem"]["nova_consulta_utc"]
    assert not row["mapeado"] and row["pedido"] is None
    assert report["farmax"]["entregas_ate_duas"][0]["status"] == "S"
    item, = report["farmax"]["itens"]
    assert (item["status"], item["concluido"], item["tipo_venda"], item["quantidade_itens"]) == ("P", "N", "V", 2)
    assert not any(value in result.stdout + result.stderr for value in ("PRIVATE", "Fixture", "Rua A", "existing.invalid"))
    assert inspect(config, "--automatic").returncode != 0
    assert [path.read_bytes() for path in protected] == before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM DELIVERYLOG")).scalar() == 1


def test_inspection_does_not_create_missing_state_or_print_config_errors(tmp_path):
    config, database, _, document = installed(tmp_path)
    database.unlink()
    assert inspect(config).returncode != 0
    assert not database.exists() and not Path(str(database) + ".ownership.db").exists()
    document["farmax"]["user"] = {"private": "NEVER_ECHO"}
    config.write_text(yaml.safe_dump(document), encoding="utf8")
    result = inspect(config)
    assert result.returncode != 0 and "NEVER_ECHO" not in result.stdout + result.stderr


def test_inspect_distinguishes_recorded_cutoff_from_current_dates(tmp_path, firebird):  # noqa: F811
    _, engine = firebird
    config, database, _, document = installed(tmp_path, mappings=False)
    document["farmax"].update(user=engine.url.username, password=engine.url.password, file=engine.url.database)
    config.write_text(yaml.safe_dump(document), encoding="utf8")
    settings = upgrade_installation(config, tmp_path).settings
    registry, _ = prepare_profile_state(settings, tmp_path)
    with sqlite3.connect(str(database)) as db:
        db.execute("UPDATE UpgradeInstallation SET adopted_at='2026-11-12 01:10:00'")
    with engine.begin() as db:
        db.execute(text("UPDATE ENTREGAS SET STATUS='S',CD_ENTREGADOR=NULL,HORA_SAIDA=NULL"))
        db.execute(text("UPDATE VENDAS SET HORA='22:00:00'"))
    journal = SyncJournal(str(database), configured_scope(settings), configured_source_identity(settings),
                          "America/Sao_Paulo")
    journal.prepare_farmax_intake()
    repo = FarmaxRepository(engine, journal)
    assert repo.fetch_pending_ids() == [123]
    journal.observe_source([("farmax:123", {"sale_id": "123", "private": "NEVER_ECHO"})], None, True)
    assert repo.fetch_deliveries_by_id((123,)) == []
    assert journal.claim() is None and not journal.source_state()["pending"]
    with engine.begin() as db:
        db.execute(text("UPDATE VENDAS SET HORA='22:15:00'"))
    protected = [database, config, Path(registry.path)]
    before = [path.read_bytes() for path in protected]
    result = inspect(config)
    assert result.returncode == 0 and "NEVER_ECHO" not in result.stdout
    row = json.loads(result.stdout)["conexoes"]["legacy"]
    assert row["origem"]["resolvido"] == 1 and not row["pedido"]
    window = row["janela_entrada"]
    assert window["inicio_local"] == "2026-11-11 22:10:00" and window["fuso"] == "America/Sao_Paulo"
    assert window["data_hora_atual_da_venda"] == "2026-11-11 22:15:00"
    assert window["venda_excluida_por_data"] == "2026-11-11 22:00:00"
    assert "Exclusão registrada" in window["orientacao"]
    assert before == [path.read_bytes() for path in protected]


@pytest.mark.parametrize("minute,owner,expected", [
    (9, None, "Pelos dados atuais"), (10, None, "dentro da janela"),
    (11, None, "dentro da janela"), (9, "native", "conexão responsável"),
])
def test_inspection_never_invents_an_old_decision(tmp_path, minute, owner, expected):
    config, database, _, _ = installed(tmp_path, mappings=False)
    settings = upgrade_installation(config, tmp_path).settings
    _, profiles = prepare_profile_state(settings, tmp_path)
    profile = profiles["legacy"]
    scope, identity = configured_scope(profile), configured_source_identity(profile)
    with sqlite3.connect(str(database)) as db:
        db.execute("UPDATE UpgradeInstallation SET adopted_at='2026-11-11 14:10:00'")
    journal = SyncJournal(str(database), scope, identity)
    journal.observe_source([("farmax:123", {"sale_id": "123"})], None, True)
    journal.resolve_source("farmax:123")
    window = _journal(profile, "123", identity, datetime(2026, 11, 11, 11, minute), owner)["janela_entrada"]
    assert expected in window["orientacao"] and window["venda_excluida_por_data"] is None


def test_inspect_reports_late_history_without_exposing_destination(tmp_path):
    config, database, _, _ = installed(tmp_path, mappings=False)
    settings = upgrade_installation(config, tmp_path).settings
    _, profiles = prepare_profile_state(settings, tmp_path)
    profile = profiles["legacy"]
    identity = configured_source_identity(profile)
    journal = SyncJournal(str(database), configured_scope(profile), identity)
    journal.remember_history("123", "V", {"address": "PRIVATE"})
    report = _journal(profile, "123", identity, None, None)
    assert not report["pedido"] and report["origem"]["resolvido"]
    decision, = report["ultimas_decisoes"]
    assert decision["decisao"] == "HISTORY" and decision["observada_utc"]
    assert "PRIVATE" not in str(report)


def test_window_uses_the_earlier_day_and_requires_an_unambiguous_clock():
    delivery = dict(filial=1, data=date(2026, 11, 12))
    item = dict(filial=1, data_caixa=date(2026, 11, 11), hora=time(11))
    snapshot = dict(filiais_locais=[1], entregas_ate_duas=[delivery], itens=[item])
    assert _current_timestamp(snapshot) == datetime(2026, 11, 11, 11)
    for headers in ([], [delivery, delivery], [dict(delivery, filial=2)]):
        assert _current_timestamp(dict(snapshot, entregas_ate_duas=headers)) is None
    assert _current_timestamp(dict(snapshot, itens=[item, dict(item, hora=time(12))])) is None


def test_existing_mapping_takes_precedence_over_current_dates(tmp_path):
    config, database, _, _ = installed(tmp_path, mappings=True)
    settings = upgrade_installation(config, tmp_path).settings
    _, profiles = prepare_profile_state(settings, tmp_path)
    profile = profiles["legacy"]
    with sqlite3.connect(str(database)) as db:
        db.execute("UPDATE UpgradeInstallation SET adopted_at='2026-11-11 14:10:00'")
    report = _journal(profile, "123", configured_source_identity(profile), datetime(2026, 11, 11, 11), None)
    assert report["mapeado"] and "vínculo" in report["janela_entrada"]["orientacao"]
