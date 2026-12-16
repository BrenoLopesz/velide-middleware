"""The installed troubleshooting command must not start workers or adopt data."""
import json
import os
from pathlib import Path
import subprocess
import sys

from sqlalchemy import text
import yaml

from api.sync_journal import SyncJournal
from backend_profiles import prepare_profile_state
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
