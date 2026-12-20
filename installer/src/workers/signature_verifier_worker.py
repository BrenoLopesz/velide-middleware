"""Compare the actual executable to the digest from the authenticated manifest."""
import traceback

from PyQt5.QtCore import QObject, QRunnable, pyqtSignal

from utils.cryptography import get_file_hash


class SignatureVerifierSignals(QObject):
    finished = pyqtSignal()
    error = pyqtSignal(str, object)


class SignatureVerifierWorker(QRunnable):
    def __init__(self, installer_path, expected_digest):
        super().__init__()
        self.signals = SignatureVerifierSignals()
        self.path = installer_path
        self.expected_digest = expected_digest

    def run(self):
        try:
            if get_file_hash(self.path) != self.expected_digest:
                raise ValueError("Installer does not match the signed platform entry")
        except Exception:
            self.signals.error.emit("authenticity", traceback.format_exc())
            return
        self.signals.finished.emit()
