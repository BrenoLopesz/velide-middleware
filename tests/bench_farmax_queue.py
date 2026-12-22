"""Replay synthetic progress bursts against a checkout's actual Qt journal worker.

Run `python -B tests/bench_farmax_queue.py [checkout]`. No configured files,
network or live ERP; measurements include SQLite commit and Qt signal delivery.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from PyQt5.QtCore import QCoreApplication, QEventLoop, QTimer

root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
sys.path.insert(0, str(root / "src"))
os.environ["VELIDE_CONFIG_PATH"] = str(root / "tests/fixtures/test_config.yml")

from connectors.farmax.cancellation import cancellation_progress
from models.farmax_models import FarmaxSale
from services.sync_journal_service import SyncJournalService


def setup(path, count, native):
    scope = "fixture|Farmax" + ("|merchant|source" if native else "")
    service = SyncJournalService(str(path), scope, source_timezone="America/Sao_Paulo")
    observations = []
    with service.journal._db() as db:
        for number in range(1, count + 1):
            key = str(number)
            context = dict(sale_id=key, branch_id="1", customer_id="10", sale_date="2026-11-11",
                           delivery_date="2026-11-11", sale_time="11:00:00", item_keys=[["101", "1"], ["102", "2"]])
            items = [FarmaxSale(cd_venda=number, cd_filial=1, id_produto=100+i, ordem=i,
                                status="S", concluido="S", tipo_venda="V", source_context=context,
                                delivery_exists=True, evidence_complete=True, snapshot_item_count=2) for i in (1, 2)]
            observations.append((key, cancellation_progress(items)))
            db._get_conn().execute("INSERT INTO SyncOrders(scope,internal_id,payload) VALUES(?,?,?)",
                                   (scope, key, json.dumps({"source_context": context})))
    return service, observations


def measure(stacks, stage):
    loop, times = QEventLoop(), {}
    def finished(index):
        times[index] = round(time.monotonic() - start, 3)
        if len(times) == len(stacks):
            loop.quit()
    start = time.monotonic()
    for index, (service, observations) in enumerate(stacks):
        if stage != "idle":
            for observation in observations:
                service.submit("record_farmax_progress", *observation)
        service.submit("source_state", success=lambda _, i=index: finished(i))
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(120000)
    loop.exec_()
    timeout.stop()
    assert len(times) == len(stacks)
    for service, observations in stacks:
        service.pool.waitForDone()
        assert not service.failure_revision and not service._callbacks
        with service.journal._db() as db:
            count = db._get_conn().execute("SELECT COUNT(*) FROM SyncFarmaxEvents").fetchone()[0]
            assert count == (0 if stage == "idle" else len(observations))
    return [times[i] for i in range(len(stacks))]


if __name__ == "__main__":
    app = QCoreApplication([])
    for counts in ((159, 3), (159, 159)):
        with tempfile.TemporaryDirectory() as directory:
            stacks = [setup(Path(directory) / f"{i}.db", count, i) for i, count in enumerate(counts)]
            print(root.name, counts, {stage: measure(stacks, stage) for stage in ("idle", "first", "repeat")})
