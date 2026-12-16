"""A shortcut reopens the selected dashboard, even after a live handoff."""
import os
from pathlib import Path
import subprocess
import sys

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QWidget

from utils import instance_lock
from utils.instance_activation import listen_for_reopen, request_reopen


def test_second_process_notifies_only_its_own_gui_and_never_becomes_a_writer(tmp_path, qtbot, monkeypatch):
    class Lifetime(QObject):
        aboutToQuit = pyqtSignal()

    lock = str(tmp_path / "velide.lock")
    monkeypatch.setattr(instance_lock, "LOCK_FILE_PATH", lock)
    app = Lifetime()
    original, replacement = QWidget(), QWidget()
    for widget in (original, replacement):
        qtbot.addWidget(widget)
    selected = original
    instance_lock.acquire_lock()
    listen_for_reopen(app, lock, lambda: selected.showNormal())

    def launch(mode):
        result = subprocess.run([sys.executable, "-c", """
import sys
from utils import instance_lock
from utils.instance_activation import request_reopen
instance_lock.LOCK_FILE_PATH = sys.argv[1]
instance_lock.acquire_lock(on_busy=request_reopen if sys.argv[2] == 'gui' else None)
sys.exit(42)  # A second writer would reach this point.
""", lock, mode], cwd=Path(__file__).parents[2], timeout=15, capture_output=True,
                                env=dict(os.environ, PYTHONPATH="src"))
        return result.returncode

    try:
        assert not request_reopen(str(tmp_path / "other" / "velide.lock"))
        assert launch("maintenance") == 1
        assert launch("gui") == 0
        qtbot.waitUntil(original.isVisible)
        original.close()
        selected = replacement
        assert launch("gui") == 0
        qtbot.waitUntil(replacement.isVisible)
        assert not original.isVisible()
    finally:
        app.aboutToQuit.emit()
        instance_lock.release_lock()
    assert not request_reopen(lock)
    assert launch("maintenance") == 42
