"""Qt startup/discovery/device-login bridge for the headless rollout coordinator."""
import logging
import queue
import threading
import time

from PyQt5.QtCore import QObject, QEventLoop, QThreadPool, QTimer, pyqtSignal
from PyQt5.QtWidgets import QAction, QDialog, QLabel, QPushButton, QVBoxLayout

from config import AuthenticationConfig
from middleware_rollout import RolloutCoordinator, committed_receipt
from middleware_transport import MiddlewareTransport, MiddlewareError, service_url
from services.auth_service import AuthService
from utils.token_storage import read_token_from_file


class QtMiddlewareTransport(MiddlewareTransport):
    """Keep Qt responsive while the bounded transport works off the GUI thread."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cancel_requested = False

    def request(self, *args, **kwargs):
        completed = queue.Queue(maxsize=1)
        def run():
            try:
                completed.put((super(QtMiddlewareTransport, self).request(*args, **kwargs), None))
            except BaseException as error:
                completed.put((None, error))
        threading.Thread(target=run, name="middleware-qt-http", daemon=True).start()
        loop, timer = QEventLoop(), QTimer()
        timer.timeout.connect(lambda: loop.quit() if not completed.empty() or self.cancel_requested else None)
        timer.start(25)
        loop.exec_()
        timer.stop()
        if self.cancel_requested:
            raise MiddlewareError("CANCELLED", "Atualização cancelada; a conexão com o Velide Legado continuará ativa", True)
        result, error = completed.get_nowait()
        if error is not None:
            raise error
        return result


class _AuthGateway:
    def update_token(self, token):
        self.token = token

    def invalidate_session(self):
        self.token = None


class RolloutController(QObject):
    activated = pyqtSignal(object)

    def __init__(self, runtime, config_path, bundle_dir, transport=None):
        super().__init__(runtime)
        self.runtime = runtime
        self.busy = False
        self._retired = False
        self._closed = False
        self.native_auth = None
        self._auth_pool = QThreadPool(self)
        self._retired_auth = []
        self.dialog = QDialog()
        self.dialog.setWindowTitle("Atualização para o Velide")
        self.dialog.setMinimumWidth(370)
        layout = QVBoxLayout(self.dialog)
        self.message = QLabel("Verificando a disponibilidade da conexão com o Velide…")
        self.message.setWordWrap(True)
        self.message.setOpenExternalLinks(True)
        layout.addWidget(self.message)
        self.login = QPushButton("Entrar no Velide")
        self.finish = QPushButton("Concluir atualização")
        self.retry = QPushButton("Verificar novamente")
        self.cancel_button = QPushButton("Cancelar atualização")
        for button in (self.login, self.finish, self.retry, self.cancel_button):
            layout.addWidget(button)
        self.login.clicked.connect(self.start_login)
        self.finish.clicked.connect(self.begin)
        self.retry.clicked.connect(self.discover)
        self.cancel_button.clicked.connect(self.cancel)
        self.dialog.rejected.connect(self.cancel)
        self.login.setEnabled(False)
        self.finish.setEnabled(False)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.tick)
        action = QAction("Configuração / atualização do Velide", runtime.tray.contextMenu())
        action.triggered.connect(self.dialog.show)
        runtime.tray.contextMenu().addAction(action)
        self.action = action
        self.coordinator = None
        try:
            from services.rollout_quiescence import GraphQuiescence
            self.transport = transport or QtMiddlewareTransport(service_url(bundle_dir))
            legacy = runtime.runtimes.get("legacy")
            provider = lambda: legacy.services.auth._bundle_access_token if legacy else None
            self.coordinator = RolloutCoordinator(config_path, bundle_dir, self.transport, provider,
                                                 GraphQuiescence(runtime.runtimes), notify=self.show_state)
            state = self.coordinator.state
            if state["state"] in {"AWAITING_LOGIN", "PREPARED"}:
                # A restarted controller owns no live device-flow worker.
                self.show_state(dict(state, state="AWAITING_LOGIN"))
                self.login.setEnabled(True)
            elif state["state"] in {"APPLIED", "ACK_PENDING"}:
                self.show_state(state)
            if hasattr(getattr(self.coordinator.graph, "resumed", None), "connect"):
                self.coordinator.graph.resumed.connect(self._resumed)
        except (ValueError, OSError):
            logging.getLogger(__name__).exception("Rollout setup failed", extra={"diagnostic_only": True})
            self.message.setText("Não foi possível preparar a atualização da conexão. Acione o suporte.")
            self.cancel_button.setText("Fechar")
            self.retry.setEnabled(False)
            return
        for name, profile in runtime.runtimes.items():
            profile.services.auth.access_token.connect(lambda token, name=name: self.on_token(name, token))
        self.timer.start(1000)

    def on_token(self, name, token):
        if self._retired or self.busy or not self.coordinator:
            return
        if self.coordinator.state["state"] == "ACK_PENDING" and name == "native":
            self._perform(lambda: self.coordinator.acknowledge(token))
            self.schedule()
        elif name == "legacy":
            self.timer.start(100)

    def _handoff_if_committed(self, result=None):
        # Durable ACK_PENDING/APPLIED also describe an already-active native
        # runtime. Only this controller's paused legacy graph needs rebuilding.
        if self._retired or not self.coordinator._paused:
            return False
        if self.coordinator.state["state"] not in {"ACK_PENDING", "APPLIED"} and not committed_receipt(
                self.coordinator.config_path, self.coordinator.bundle_dir, self.coordinator.state):
            return False
        # Retire BEFORE emitting: the synchronous rebuild can shut us down, and
        # queued token/timer callbacks must not rebuild again or rearm this timer.
        self._retired = True
        self.timer.stop()
        self.dialog.hide()
        self.activated.emit(result)
        return True

    def _perform(self, operation):
        if self._retired or self.busy or self.coordinator is None:
            return None
        self.busy = True
        self.transport.cancel_requested = False
        self.retry.setEnabled(False)
        self.login.setEnabled(False)
        self.finish.setEnabled(False)
        succeeded = False
        try:
            result = operation()
            succeeded = True
            self._handoff_if_committed(result)
            return result
        except Exception as error:
            logging.getLogger(__name__).exception("Rollout operation failed", extra={"diagnostic_only": True})
            if not self._handoff_if_committed():
                self._show_failure(error)
            return None
        finally:
            self.busy = False
            self.transport.cancel_requested = False
            if not self._retired:
                state = self.coordinator.state["state"]
                self.retry.setEnabled(state not in {"PAUSING", "WAITING", "READY", "APPLYING", "ACK_PENDING", "APPLIED"} and
                                      getattr(self.coordinator.graph, "state", "running") == "running")
                self.login.setEnabled(state in {"AWAITING_LOGIN", "PREPARED"})
                # PREPARED may be a receipt from a previous session, even
                # when verification of the replacement login just failed.
                self.finish.setEnabled(succeeded and state == "PREPARED")

    def _show_failure(self, error):
        state = self.coordinator.state["state"]
        code = getattr(error, "code", None)
        if state in {"APPLIED", "ACK_PENDING"}:
            # The receipt already committed. Retrying its acknowledgment is
            # independent of activation and must not invite a second migration.
            self.show_state(self.coordinator.state)
            return
        if self.coordinator._paused or state in {"PAUSING", "WAITING", "READY", "APPLYING"}:
            message = "A sincronização continua pausada. Acione o suporte antes de continuar."
        elif code == "ERP_EFFECTS_PENDING":
            message = "Há alterações sem confirmação no sistema da loja. Aguarde antes de tentar de novo."
        elif state == "INVALIDATED" and code in {"ATTEMPT_EXPIRED", "TIMEOUT"}:
            message = "Tempo esgotado. A nova conexão não foi ativada."
        elif code in {"OFFLINE", "TIMEOUT"}:
            message = "Não foi possível verificar a atualização. Confira a conexão e tente novamente."
        elif code in {"LOGIN_REQUIRED", "LOGIN_BUSY", "NOT_PREPARED", "TOKEN_BINDING", "FORBIDDEN", "UNAUTHORIZED"}:
            message = "Confira a conta autorizada para esta loja e entre novamente no Velide."
        elif state in {"AWAITING_LOGIN", "PREPARED"} and code != "TARGET_CHANGED":
            message = "Não foi possível confirmar o acesso. Confira a conta e entre novamente no Velide."
        elif code == "TARGET_CHANGED":
            message = "A configuração mudou. Clique em “Verificar novamente” antes de entrar."
        else:
            message = "Não foi possível atualizar a conexão. Acione o suporte se o problema persistir."
        self.message.setText(message)

    def discover(self):
        if self._retired:
            return
        self._perform(self.coordinator.discover if self.coordinator else lambda: None)
        if self.coordinator:
            state = self.coordinator.state
            # Operators open the pilot from the tray. Background discovery,
            # including the retry after closing it, must not interrupt a sale.
            if not state.get("future_only") and state["state"] in {"AWAITING_LOGIN", "PREPARED"}:
                self.dialog.show()
        self.schedule()

    def schedule(self):
        if self._retired or not self.coordinator:
            return
        state = self.coordinator.state
        if state["state"] == "ACK_PENDING":
            self.timer.start(30000)
        elif state["state"] not in {"APPLIED", "PREPARED", "AWAITING_LOGIN"}:
            self.timer.start(int(max(1, min(300, state.get("retry_after_seconds", 30))) * 1000))
        else:
            self.timer.stop()

    def tick(self):
        if self._retired or self.busy or self.coordinator is None:
            return
        state = self.coordinator.state["state"]
        if state == "INVALIDATED" and getattr(self.coordinator.graph, "state", "running") != "running":
            self.timer.start(100)
            return
        if state in {"WAITING", "READY"}:
            self._perform(self.coordinator.poll)
            self.schedule()
        elif state == "ACK_PENDING":
            native = self.runtime.runtimes.get("native")
            token = native.services.auth._bundle_access_token if native else None
            if token:
                self._perform(lambda: self.coordinator.acknowledge(token))
            self.schedule()
        elif state not in {"APPLIED", "PREPARED", "AWAITING_LOGIN"}:
            self.discover()

    def _resumed(self):
        if self._retired:
            return
        self.message.setText("A sincronização com o Velide Legado foi retomada. Verifique novamente para iniciar outra tentativa.")
        self.retry.setEnabled(True)

    def show_state(self, state):
        labels = {
            "DISABLED": "A conexão com o Velide Legado está ativa. A atualização ainda não foi habilitada. "
                        "O login ficará disponível após a liberação pelo servidor.",
            "AWAITING_LOGIN": "Entre no Velide para preparar a atualização. O Velide Legado continua funcionando.",
            "PREPARED": "Conexão com o Velide autorizada. Clique em “Concluir atualização” para sincronizar o inventário final.",
            "PAUSING": "Preparando a atualização e aguardando as operações em andamento…",
            "WAITING": ("Dados enviados. Aguardando a conferência final…" if state.get("inventory_received")
                        else "Enviando os dados para a conferência final. Aguarde…"),
            "READY": "Pacote validado pelo servidor. Preparando aplicação…",
            "APPLYING": "Ativando a conexão com o Velide…",
            "ACK_PENDING": "Conexão com o Velide ativa. A confirmação será reenviada automaticamente.",
            "APPLIED": "Conexão com o Velide ativa.",
            "INVALIDATED": "Tentativa encerrada. Continue usando o Velide Legado ou verifique novamente para tentar outra vez.",
        }
        if state.get("future_only"):
            labels.update(
                AWAITING_LOGIN="Teste somente com novos pedidos. Os pedidos existentes continuam no Velide Legado. Entre no Velide.",
                PREPARED="Ao concluir, a conexão será adicionada sem transferir pedidos. O Velide Legado continuará selecionado. "
                         "Configure os entregadores antes de escolher “Novos pedidos: Velide” no menu.",
                ACK_PENDING="Conexão adicionada sem transferir pedidos. A confirmação será reenviada automaticamente.",
                APPLIED="Conexão adicionada. Use “Abrir conexão: Velide” para configurar os entregadores "
                        "e “Novos pedidos” para escolher a conexão. Os pedidos anteriores mantêm sua conexão.",
            )
        committed = state["state"] in {"ACK_PENDING", "APPLIED"}
        self.cancel_button.setText("Fechar" if committed else "Cancelar atualização")
        self.retry.setVisible(not committed)
        self.finish.setVisible(not committed)
        self.login.setVisible(not committed)
        self.message.setText(labels.get(state["state"], "Verificando a atualização da conexão…"))

    def start_login(self):
        if self._retired or self.busy or not self.coordinator or not self.login.isEnabled():
            return
        self.timer.stop()
        if self.native_auth:
            self.native_auth.invalidate_session()
            self._retired_auth.append(self.native_auth)
        auth = AuthenticationConfig.model_validate(self.coordinator.state["target"]["auth"])
        self.native_auth = AuthService(auth, _AuthGateway(), parent=self,
                                       token_path=str(self.coordinator.prepared_path))
        self.native_auth._thread_pool = self._auth_pool
        self.native_auth.device_code.connect(self.display_code)
        self.native_auth.error.connect(self._login_failed)
        self.native_auth.access_token.connect(self.prepared)
        self.login.setEnabled(False)
        self.finish.setEnabled(False)
        self.retry.setEnabled(False)
        self.message.setText("Preparando o acesso ao Velide…")
        self.native_auth.load_device_flow()

    def _login_failed(self, title, _diagnostics):
        if self._retired or self.busy or self.sender() is not self.native_auth:
            return
        if self.coordinator.state["state"] not in {"AWAITING_LOGIN", "PREPARED"}:
            return
        self.message.setText(title + f" Clique em “{self.login.text()}” para gerar outro código.")
        self.finish.setEnabled(False)
        self.login.setEnabled(True)
        self.retry.setEnabled(True)

    def display_code(self, code):
        import html
        if self._retired or self.sender() is not self.native_auth:
            return
        url = html.escape(code.get("verification_uri_complete") or code.get("verification_uri", ""), quote=True)
        self.message.setText('Entre no Velide: <a href="{}">{}</a><br>Código: {}'.format(
            url, url, html.escape(code.get("user_code", ""))))

    def prepared(self, token):
        if self._retired or self.busy or not self.native_auth or self.sender() is not self.native_auth:
            return
        self._perform(self._prepare_native)

    def _prepare_native(self):
        try:
            self.coordinator.prepare(read_token_from_file(self.coordinator.prepared_path))
        except MiddlewareError as error:
            if error.code in {"OFFLINE", "TIMEOUT"}:
                reason = "Não foi possível conectar ao Velide. Verifique a conexão e tente novamente."
            elif error.code == "TARGET_CHANGED":
                reason = "A configuração mudou. Clique em “Verificar novamente” antes de entrar."
            else:
                reason = "Não foi possível confirmar o acesso. Entre novamente com a conta autorizada para esta loja."
            raise MiddlewareError(error.code, reason, error.retryable, error.status) from error

    def _freeze_native_auth(self):
        if not self.native_auth:
            raise MiddlewareError("LOGIN_REQUIRED", "Entre novamente no Velide", True)
        # Let a rotating grant commit before fencing it; dropping a successful
        # refresh response could invalidate the only persisted refresh token.
        self.native_auth.pause_for_rollout()
        end = time.monotonic() + 20
        while not self._auth_pool.waitForDone(0):
            if time.monotonic() >= end:
                raise MiddlewareError("LOGIN_BUSY", "Aguarde a atualização da sessão e tente novamente", True)
            loop, timer = QEventLoop(), QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(20)
            loop.exec_()
        self.native_auth._refresh_timer.stop()
        self.native_auth.invalidate_session()
        self._prepare_native()

    def begin(self):
        def run():
            self._freeze_native_auth()
            return self.coordinator.begin()
        self._perform(run)
        self.schedule()

    def cancel(self):
        if self._retired:
            return
        if not self.coordinator or self.coordinator.state["state"] in {"ACK_PENDING", "APPLIED"}:
            self.dialog.hide()
            return
        if self.busy:
            self.transport.cancel_requested = True
            try:
                self.coordinator.request_cancel()
                self.message.setText("Tentativa cancelada. Aguardando as operações já iniciadas para retomar o Velide Legado…")
            except (ValueError, OSError) as error:
                logging.getLogger(__name__).exception("Rollout cancellation failed", extra={"diagnostic_only": True})
                self._show_failure(error)
            return
        if self.native_auth:
            self.native_auth.invalidate_session()
        if self.coordinator.state["state"] not in {"ACK_PENDING", "APPLIED"}:
            self._perform(lambda: self.coordinator.cancel())
        self.schedule()

    def shutdown(self):
        if self._closed:
            return
        self._closed = self._retired = True
        self.timer.stop()
        if self.native_auth:
            self.native_auth.invalidate_session()
        if self.coordinator and self.coordinator.state["state"] in {"PAUSING", "WAITING", "READY", "APPLYING"}:
            if committed_receipt(self.coordinator.config_path, self.coordinator.bundle_dir, self.coordinator.state):
                self.coordinator._release()
            else:
                self.coordinator.cancel("restart")
        self.dialog.rejected.disconnect(self.cancel)
        self.dialog.close()
