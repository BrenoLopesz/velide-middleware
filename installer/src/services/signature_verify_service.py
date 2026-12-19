from PyQt5.QtCore import QObject, pyqtSignal, QThreadPool

from workers.signature_verifier_worker import SignatureVerifierWorker


class SignatureVerifyService(QObject):
    verification_finished = pyqtSignal()
    verification_error = pyqtSignal(str, object)

    def start_verification(self, installer_path, expected_digest):
        worker = SignatureVerifierWorker(installer_path, expected_digest)
        worker.signals.finished.connect(self.verification_finished)
        worker.signals.error.connect(self.verification_error)
        QThreadPool.globalInstance().start(worker)
