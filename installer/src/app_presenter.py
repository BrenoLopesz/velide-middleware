import logging
import os
import subprocess
import sys

from packaging.version import Version
from PyQt5.QtCore import QObject, QStateMachine, QState, QFinalState, QTimer, pyqtSignal
from PyQt5.QtWidgets import QApplication
from services.batch_executor_service import BatchExecutorService
from services.installer_service import InstallerService
from services.version_retriever_service import VersionRetrieveService
from services.update_downloader_service import UpdateDownloaderService
from services.signature_verify_service import SignatureVerifyService
from services.update_checker_service import UpdateCheckerService
from services.config_load_service import ConfigLoadService
from main_view import MainView
from utils.bundle_dir import BUNDLE_DIR
from utils.update_policy import required_version


UNKNOWN_VERSION = "Não foi possível identificar a versão instalada."
GUIDANCE = {
    "config": "Não foi possível carregar as configurações da atualização. Acione o suporte.",
    "version": "Não foi possível identificar a versão disponível. Tente mais tarde.",
    "check": "Não foi possível consultar as atualizações. Confira a conexão.",
    "incomplete": "A atualização está incompleta. Avise o suporte.",
    "denied": "Acesso à atualização recusado. Acione o suporte.",
    "download": "Não foi possível baixar a atualização. Confira a conexão com a internet.",
    "disk": "Não foi possível salvar a atualização. Confira o espaço e as permissões.",
    "authenticity": "Não foi possível confirmar a autenticidade da atualização. Não instale o arquivo. Acione o suporte.",
    "install": "Não foi possível instalar a atualização. Acione o suporte.",
    "restart": "Não foi possível reiniciar o Velide. Acione o suporte.",
    "mandatory": "Esta versão precisa ser atualizada. Tente novamente ou acione o suporte.",
}


class AppPresenter(QObject):
    configured = pyqtSignal()
    found = pyqtSignal()
    current = pyqtSignal()
    failed = pyqtSignal()

    def __init__(
        self,
        view: MainView,
        config_load_service: ConfigLoadService,
        version_retrieve_service: VersionRetrieveService,
        update_checker_service: UpdateCheckerService,
        downloader_service: UpdateDownloaderService,
        signature_verify_service: SignatureVerifyService,
        installer_service: InstallerService,
        batch_executor_service: BatchExecutorService,
    ):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self._view = view
        self._config_load_service = config_load_service
        self._version_retrieve_service = version_retrieve_service
        self._update_checker_service = update_checker_service
        self._downloader_service = downloader_service
        self._new_version = self._current_version = None
        self._main_exe_path = os.path.join(BUNDLE_DIR, "..", "main.exe")
        self._installer_path = os.path.join(BUNDLE_DIR, "..", "output", "installer", "velide_installer.exe")
        self._opening = False
        self._handoff_pending = False
        self._policy_write_failed = False
        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.setInterval(6000)
        self._fallback = QTimer(self)
        self._fallback.setSingleShot(True)
        self._fallback.timeout.connect(self._open_installed)

        # Start each service only on entering its state. Even synchronous
        # failures (e.g. a missing config) now have an active transition.
        self._machine = QStateMachine(self)
        setup = QState(self._machine)
        checking = QState(self._machine)
        offer = QState(self._machine)
        self.downloading_state = QState(self._machine)
        verifying = QState(self._machine)
        installing = QState(self._machine)
        handoff = QState(self._machine)
        self.error_state = QState(self._machine)
        self.finished_state = QFinalState(self._machine)
        self._machine.setInitialState(setup)

        setup.entered.connect(self._prepare)
        version_retrieve_service.version_found.connect(self._identified)
        version_retrieve_service.error_occurred.connect(self._unknown_version)
        config_load_service.config_found.connect(self._configured)
        config_load_service.error.connect(self._fail)
        setup.addTransition(self.configured, checking)
        checking.entered.connect(self._check)
        update_checker_service.error.connect(self._fail)
        update_checker_service.update_found.connect(self._offer)
        update_checker_service.no_update_found.connect(self._no_update)
        checking.addTransition(self.current, self.finished_state)
        checking.addTransition(self.found, offer)
        offer.entered.connect(self._show_offer)
        offer.exited.connect(self._delay.stop)
        offer.addTransition(self._delay.timeout, self.downloading_state)
        view.update_screen.defer.clicked.connect(self._open_installed)

        self.downloading_state.entered.connect(self._download)
        downloader_service.progress.connect(self._progress)
        downloader_service.error.connect(
            lambda cause, details: self._fail("disk" if cause == "disk" else "download", details)
        )
        self.downloading_state.addTransition(downloader_service.finished, verifying)
        verifying.entered.connect(lambda: view.update_screen.set_status_text("Verificando atualização…"))
        verifying.entered.connect(lambda: signature_verify_service.start_verification(
            self._installer_path, self._digest))
        signature_verify_service.verification_error.connect(self._fail)
        verifying.addTransition(signature_verify_service.verification_finished, installing)
        installing.entered.connect(lambda: self._install(installer_service))
        installer_service.error.connect(lambda detail: self._fail("install", detail))
        installing.addTransition(installer_service.finished, handoff)
        handoff.entered.connect(lambda: self._handoff(batch_executor_service))
        batch_executor_service.error.connect(lambda detail: self._fail("restart", detail))
        handoff.addTransition(batch_executor_service.launched, self.finished_state)

        for state in (setup, checking, offer, self.downloading_state, verifying, installing, handoff):
            state.addTransition(self.failed, self.error_state)
        self.error_state.entered.connect(self._show_error)
        self.error_state.exited.connect(self._fallback.stop)
        self.error_state.addTransition(view.error_screen.retry, setup)
        view.error_screen.skip.connect(self._open_installed)
        self.finished_state.entered.connect(self._show_finished_screen)
        view.finished_screen.quit_app.connect(self.quit_application)

    def run(self):
        self._view.show()
        self._machine.start()

    def _prepare(self):
        self._new_version = self._current_version = None
        self._view.show_screen_by_index(0)
        screen = self._view.update_screen
        screen.set_status_text("Buscando atualização…")
        screen.set_version_text("")
        screen.info_label.setText("Aguarde…")
        screen.defer.hide()
        self._version_retrieve_service.get_current_version()

    def _identified(self, version):
        self._current_version = version
        self._config_load_service.load_config()

    def _unknown_version(self, error):
        self.logger.warning("%s %s", UNKNOWN_VERSION, error)
        self._view.update_screen.set_version_text(UNKNOWN_VERSION)
        self._identified(None)

    def _configured(self, config):
        self._config = config
        self.configured.emit()

    def _check(self):
        self._update_checker_service.check_for_update(self._config, self._current_version or Version("0"))

    def _mandatory(self):
        if self._policy_write_failed:
            return True
        try:
            minimum = required_version()
        except Exception:
            self.logger.exception("Could not verify the saved update policy")
            return True
        return minimum is not None and (self._current_version is None or self._current_version < minimum)

    def _no_update(self):
        if self._mandatory():
            self._fail("mandatory")
        else:
            self.current.emit()

    def _offer(self, installer_url, digest, version):
        self._policy_write_failed = False
        self._installer_url, self._digest, self._new_version = installer_url, digest, version
        self.found.emit()

    def _show_offer(self):
        screen = self._view.update_screen
        screen.set_version_text(f"v{self._new_version}")
        optional = self._can_open()
        screen.defer.setVisible(optional)
        screen.set_status_text("Atualização disponível" if optional else "Preparando atualização…")
        screen.info_label.setText("A atualização começará em 6 segundos." if optional else
                                  "Atualização obrigatória." if self._mandatory() else "Aguarde…")
        self._delay.start(6000 if optional else 0)

    def _download(self):
        screen = self._view.update_screen
        screen.defer.hide()
        screen.info_label.setText("Aguarde…")
        screen.set_status_text("Baixando atualização…")
        self._downloader_service.start_download([(self._installer_url, self._installer_path, True)])

    def _progress(self, received, total):
        if total > 0:
            self._view.update_screen.set_version_text(f"v{self._new_version} ({received / total:.0%})")

    def _install(self, service):
        self._view.update_screen.set_status_text("Instalando…")
        service.start_installation(self._installer_path)

    def _handoff(self, service):
        self._handoff_pending = True
        service.execute()

    def _can_open(self):
        return not self._handoff_pending and not self._mandatory() and os.path.isfile(self._main_exe_path)

    def _fail(self, reason, details=None):
        if reason == "disk" and self._new_version is None:
            self._policy_write_failed = True
        self.logger.error("Update failed: %s (%s)", reason, details)
        self._reason = reason
        self.failed.emit()

    def _show_error(self):
        screen = self._view.error_screen
        message = GUIDANCE.get(self._reason, GUIDANCE["check"])
        allowed = self._can_open()
        if self._mandatory() and self._reason != "mandatory":
            message += "\nAtualização obrigatória."
        if allowed:
            message += "\nAbrindo a versão instalada em 6 segundos."
            self._fallback.start(6000)
        screen.set_error_description(message)
        screen.open_installed.setVisible(allowed)
        self._view.show_screen_by_index(2)

    def _show_finished_screen(self):
        if self._new_version is None:
            message = "Nenhuma atualização disponível.\nAbrindo o Velide…"
            if self._current_version is None:
                message = f"{UNKNOWN_VERSION}\n{message}"
        else:
            message = f"Atualizando o Velide para a versão {self._new_version}…"
        self._view.finished_screen.set_status_text(message)
        self._view.show_screen_by_index(1)
        self._view.finished_screen.wait_to_quit()

    def _open_installed(self):
        if self._can_open() and (self.error_state.active() or self._delay.isActive()
                                 or self.finished_state.active()):
            self._delay.stop()
            self._fallback.stop()
            self._new_version = None
            self.quit_application()

    def quit_application(self):
        if self._opening:
            return
        self._opening = True
        if self._new_version is None:
            flags = 0
            if sys.platform == "win32":
                flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                subprocess.Popen(
                    [self._main_exe_path, "--is-update-checked"],
                    creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
            except OSError:
                self.logger.exception("Failed to launch installed application")
                self._opening = False
                self._view.error_screen.set_error_description(GUIDANCE["restart"])
                self._view.error_screen.button.hide()
                self._view.error_screen.open_installed.setVisible(self._can_open())
                self._view.show_screen_by_index(2)
                return
        QApplication.instance().quit()
