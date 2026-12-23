import logging
from typing import Optional

from PyQt5.QtCore import QObject, pyqtSignal, QThreadPool

from services.auth_service import AuthService
from utils.connection_state import ConnectionState
from workers.velide_websockets_worker import VelideWebsocketsWorker
from config import ApiConfig
from models.velide_websockets_models import LatestAction

class VelideWebsocketsService(QObject):
    """
    Service layer that manages the lifecycle of the WebSocket Worker.
    Acts as a bridge/adapter between the Presenter/FSM and the Worker.
    """

    # FSM Signals
    sig_connecting = pyqtSignal()
    sig_connected = pyqtSignal()
    sig_disconnected = pyqtSignal()
    sig_error = pyqtSignal()
    incomplete_update = pyqtSignal(str)
    access_refused = pyqtSignal(str)

    # Data Signal
    action_received = pyqtSignal(LatestAction)
    refresh_requested = pyqtSignal()
    job_changed = pyqtSignal(str)
    
    # Lifecycle Signals
    started = pyqtSignal()
    service_stopped = pyqtSignal()

    def __init__(self, api_config: ApiConfig, auth_service: AuthService, journal=None):
        """
        Initializes the service with configuration and authentication dependencies.
        """
        super().__init__()
        self.api_config = api_config
        self.auth_service = auth_service 
        self.journal = journal
        
        self._worker: Optional[VelideWebsocketsWorker] = None
        self._thread_pool = QThreadPool.globalInstance()
        self.logger = logging.getLogger(__name__)
        self._rollout_paused = False

    @property
    def is_running(self) -> bool:
        """Returns True if the worker instance exists and is active."""
        return self._worker is not None

    def start_service(self):
        """
        Creates and starts a new WebSocket worker if one is not already running.
        """
        if self._rollout_paused:
            return
        if self.is_running:
            self.logger.debug(
                "Tentativa de iniciar o WebSocket Service, mas ele já foi iniciado."
            )
            return

        self.logger.debug("Iniciando serviço de WebSockets Velide...")
        self.started.emit()
        
        # Inject AuthService and Config into Worker
        self._worker = VelideWebsocketsWorker(self.api_config, self.auth_service, self.journal)
        
        # Connect Data & Lifecycle Signals
        worker = self._worker
        from utils.log_handler import bind_logger
        bind_logger(worker, getattr(self.auth_service, "log_profile", None))
        self._worker.signals.action_received.connect(
            lambda action: self.action_received.emit(action)
            if not self._rollout_paused and worker is self._worker else None)
        self._worker.signals.refresh_requested.connect(
            lambda: self.refresh_requested.emit()
            if not self._rollout_paused and worker is self._worker else None)
        self._worker.signals.job_changed.connect(
            lambda job: self.job_changed.emit(job)
            if not self._rollout_paused and worker is self._worker else None)
        self._worker.signals.finished.connect(self._on_worker_finished)
        
        # Connect Status & Error Signals
        self._worker.signals.connection_state_changed.connect(self._dispatch_status_signal)
        # CHANGED: Connect directly to the signal that accepts string
        self._worker.signals.error_occurred.connect(
            lambda message: self._socket_error(message) if worker is self._worker and not self._rollout_paused else None)
        
        # Launch in background thread
        self._thread_pool.start(self._worker)

    def stop_service(self):
        """
        Signals the running worker to stop. The actual cleanup happens asynchronously
        in `_on_worker_finished`.
        """
        if self._worker:
            self.logger.debug("Solicitando parada do serviço WebSocket...")
            self._worker.stop()
        else:
            self.logger.debug("Stop chamado, mas nenhum worker está ativo.")

    def _socket_error(self, message):
        if message == "INCOMPLETE_UPDATE":
            self.incomplete_update.emit(message)
            notice = "O Velide enviou dados incompletos. A lista pode estar desatualizada."
        else:
            self.sig_error.emit()
            if message == "Acesso ao canal do Velide recusado.":
                notice = "Acesso às atualizações recusado. Confira as permissões da loja."
                self.access_refused.emit(notice)
            else:
                notice = "Atualizações em tempo real interrompidas. Confira a conexão com o Velide."
        self.logger.warning("Socket: %s", message, extra={"user_message": notice})

    def _dispatch_status_signal(self, state: ConnectionState):
        """
        Translates internal ConnectionState enum to specific FSM signals.
        """
        if self._rollout_paused:
            return
        if state == ConnectionState.CONNECTING:
            self.sig_connecting.emit()
        elif state == ConnectionState.CONNECTED: 
            self.sig_connected.emit()
        elif state == ConnectionState.DISCONNECTED: 
            self.sig_disconnected.emit()
        elif state == ConnectionState.ERROR: 
            self.sig_error.emit()

    def _on_worker_finished(self):
        """
        Cleanup callback triggered when the worker thread actually exits.
        """
        self.logger.debug("Worker WebSocket encerrado completamente.")
        self._worker = None
        self.service_stopped.emit()

    def pause_for_rollout(self):
        self._resume_running = self.is_running
        self._rollout_paused = True
        self.stop_service()

    def resume_after_rollout(self):
        self._rollout_paused = False
        if self._resume_running:
            self.start_service()
