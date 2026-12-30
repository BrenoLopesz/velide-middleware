"""Fictional CDS receipts. No database or running watcher required."""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from pydantic import ValidationError

import local_upgrade
import upgrade_inventory
from config import Settings, TargetSystem
from services.strategies.cds_strategy import CdsStrategy
from upgrade_cds import inventory_cds
from utils.source_identity import (
    cds_file_identity,
    configured_scope,
    configured_source_identity,
)
from workers.cds_logs_listener_worker import CdsLogsListenerWorker


def receipt(path, encoding, name="Érica"):
    data = {
        "nome_cliente": name,
        "horario_pedido": "2030-01-02T13:14:15.00Z",
        "contato_cliente": "0000000000",
        "endereco": "Rua A - 1 - PRAÇA - Cidade - 00000.000 - SP",
        "referencia": "PORTÃO DA PRAÇA",
        "valor_pedido": "15,50",
    }
    path.write_bytes(json.dumps(data, ensure_ascii=False).encode(encoding))
    return data


def test_source_binding_is_compatible_by_default_and_distinguishes_cp850(tmp_path):
    values = dict(
        onboarding="native_required",
        target_system=TargetSystem.CDS,
        folder_to_watch=str(tmp_path),
    )
    default = Settings(**values)
    assert default.cds_receipt_encoding == "windows-1252"
    folder = os.path.normcase(os.path.abspath(tmp_path))
    old = hashlib.sha256(json.dumps(["CDS", folder]).encode()).hexdigest()
    assert configured_source_identity(default) == old
    other = Settings(**values, cds_receipt_encoding="cp850")
    assert configured_source_identity(other) != old
    with pytest.raises(ValidationError):
        Settings(**values, cds_receipt_encoding="auto")


@pytest.mark.parametrize("encoding", ["windows-1252", "cp850"])
def test_strategy_passes_encoding_to_baseline_and_read(tmp_path, monkeypatch, encoding):
    history = tmp_path / "ent-history.json"
    receipt(history, encoding)
    strategy = CdsStrategy(MagicMock(), str(tmp_path), receipt_encoding=encoding)
    strategy._thread_pool = MagicMock()
    strategy.start_listening()
    worker = strategy._file_listener_worker
    strategy._thread_pool.start.assert_called_once_with(worker)
    worker._prepare_baseline()
    assert worker._baseline[history.name]["receipt"] == "2030-01-02T13:14:15+00:00"
    path = tmp_path / "ent-new.json"
    expected = receipt(path, encoding)
    monkeypatch.setattr(worker._stop, "wait", lambda _: False)
    observed = []
    strategy.order_normalized.connect(observed.append)
    worker._read_file(str(history))
    assert not observed
    worker._read_file(str(path))
    (order,) = observed
    assert order.customer_name == expected["nome_cliente"]
    assert order.neighbourhood == "PRAÇA"
    assert order.reference == expected["referencia"]
    stamp = datetime.fromisoformat("2030-01-02T13:14:15+00:00")
    assert order.internal_id == cds_file_identity(path.name, stamp)
    strategy.stop_listening()


def test_cp850_handles_ambiguous_byte_without_waiting_for_decode_error(
    tmp_path, monkeypatch
):
    path = tmp_path / "ent-new.json"
    expected = receipt(path, "cp850", name="EXEMPLO")
    assert "PRA€A" in path.read_bytes().decode("windows-1252")
    worker = CdsLogsListenerWorker(str(tmp_path), receipt_encoding="cp850")
    monkeypatch.setattr(worker._stop, "wait", lambda _: False)
    received = []
    worker.signals.new_order.connect(received.append)
    worker._read_file(str(path))
    assert received[0]["endereco"] == expected["endereco"]


def test_cp850_preserves_unreadable_history_hold(tmp_path, monkeypatch):
    path = tmp_path / "ent-old.json"
    receipt(path, "cp850")
    first = CdsLogsListenerWorker(str(tmp_path))
    first._prepare_baseline()
    assert first._baseline[path.name]["receipt"] is None
    worker = CdsLogsListenerWorker(str(tmp_path), receipt_encoding="cp850")
    worker._prepare_baseline()
    monkeypatch.setattr(worker._stop, "wait", lambda _: False)
    received = []
    worker.signals.new_order.connect(received.append)
    worker._read_file(str(path))
    assert not received
    assert worker._baseline == first._baseline


@pytest.mark.parametrize("encoding", ["windows-1252", "cp850"])
def test_inventory_preserves_bytes_and_uses_same_receipt_id(tmp_path, encoding):
    path = tmp_path / "ent-old.json"
    receipt(path, encoding)
    raw = path.read_bytes()
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = None
    inventory_cds(conn, "fixture|CDS", tmp_path, receipt_encoding=encoding)
    (entry,) = [
        call.args[1]
        for call in conn.execute.call_args_list
        if "INSERT INTO UpgradeCdsFiles" in call.args[0]
    ]
    stamp = datetime.fromisoformat("2030-01-02T13:14:15+00:00")
    assert entry[2:6] == (
        hashlib.sha256(raw).hexdigest(),
        cds_file_identity(path.name, stamp),
        raw,
        None,
    )
    assert path.read_bytes() == raw


def installation(tmp_path, encoding):
    fixture = Path(__file__).parents[1] / "fixtures" / "test_config.yml"
    document = yaml.safe_load(fixture.read_text(encoding="utf-8"))
    document.update(
        target_system="CDS",
        folder_to_watch=str(tmp_path),
        cds_receipt_encoding=encoding,
        sqlite_path="unused.db",
    )
    return document


@pytest.mark.parametrize("encoding", ["windows-1252", "cp850"])
def test_upgrade_refuses_reinterpretation_of_bound_source(
    tmp_path, monkeypatch, encoding
):
    original = installation(tmp_path, encoding)
    settings = Settings.model_validate(original)
    other = "windows-1252" if encoding == "cp850" else "cp850"
    changed = Settings.model_validate(dict(original, cds_receipt_encoding=other))
    assert configured_scope(settings) == configured_scope(changed)
    monkeypatch.setattr(local_upgrade, "_has_table", lambda *_: True)
    conn = MagicMock()
    conn.execute.return_value.__iter__.return_value = [
        (0, "scope"),
        (1, "source_identity"),
        (2, "source_timezone"),
    ]
    conn.execute.return_value.fetchone.return_value = (
        configured_scope(settings),
        configured_source_identity(settings),
        None,
    )
    with pytest.raises(ValueError, match="binding changed"):
        local_upgrade._binding(conn, changed)


@pytest.mark.parametrize("encoding", ["windows-1252", "cp850"])
def test_export_uses_bound_encoding_for_retained_bytes(tmp_path, monkeypatch, encoding):
    path = tmp_path / "ent-example.json"
    expected = receipt(path, encoding)
    config = tmp_path / "test.yml"
    config.write_text(
        yaml.safe_dump(installation(tmp_path, encoding)), encoding="utf-8"
    )
    raw = path.read_bytes()
    entry = dict(
        filename=path.name,
        digest=hashlib.sha256(raw).hexdigest(),
        internal_id="example",
        resolution=None,
        error=None,
        original=raw,
    )
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = (None, None)
    monkeypatch.setattr("api.sync_journal.SyncJournal", MagicMock())
    monkeypatch.setattr(upgrade_inventory, "_adopt", MagicMock())
    monkeypatch.setattr(upgrade_inventory, "_connect", MagicMock(return_value=conn))
    monkeypatch.setattr(upgrade_inventory, "installation_binding", lambda *_: {})
    monkeypatch.setattr(upgrade_inventory, "inventory_state_fingerprint", lambda _: "")
    monkeypatch.setattr(upgrade_inventory, "scoped_upgrade_tables", lambda _: ())
    monkeypatch.setattr(
        upgrade_inventory,
        "_rows",
        lambda _, sql: [entry] if "FROM UpgradeCdsFiles" in sql else [],
    )
    result = upgrade_inventory.export_upgrade_inventory(config, tmp_path)
    (file,) = result["cds_files"]
    assert file["receipt"] == expected
    assert file["sha256"] == entry["digest"]
