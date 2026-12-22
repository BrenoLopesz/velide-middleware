import logging
import asyncio
from typing import Dict, Optional

from PyQt5.QtCore import QRunnable, QObject, pyqtSignal
from gql import gql, Client
from gql.transport.websockets import WebsocketsTransport
from gql.transport.exceptions import TransportError, TransportQueryError
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosedError

# Custom imports
from config import ApiConfig
from models.velide_websockets_models import LatestAction
from services.auth_service import AuthService
from utils.async_token_provider import AsyncTokenProvider
from utils.connection_state import ConnectionState


class VelideWebsocketsSignals(QObject):
    """
    Defines signals emitted by the VelideWebsocketsWorker.

    Signals:
        action_received (object): Emitted when a new, validated action is
            received. The payload is the `LatestAction` Pydantic model instance.
        error_occurred (str): Emitted when a non-recoverable or significant
            error occurs. The payload is the error message.
        connection_closed (str): Emitted when the websocket connection is
            closed, either intentionally or unexpectedly.
        connection_state_changed (ConnectionState): Emitted when the
            connection status changes (CONNECTING, CONNECTED, DISCONNECTED, ERROR).
        finished (None): Emitted when the worker thread completely shuts down.
    """
    action_received = pyqtSignal(object)
    refresh_requested = pyqtSignal()
    job_changed = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    connection_closed = pyqtSignal(str)
    connection_state_changed = pyqtSignal(ConnectionState)
    finished = pyqtSignal()


class VelideWebsocketsWorker(QRunnable):
    """
    A QRunnable worker that connects to the Velide GraphQL WebSocket server.
    
    Features:
    - Auto-reconnection with exponential backoff.
    - Token refreshing via AsyncTokenProvider.
    - Robust error handling for network and protocol issues.
    - Pydantic model validation for incoming data.
    """

    def __init__(self, api_config: ApiConfig, auth_service: AuthService, journal=None):
        """
        Initializes the worker.

        Args:
            api_config: Configuration object containing the Websocket URL.
            auth_service: The service responsible for token management, passed
                          to the AsyncTokenProvider.

        Raises:
            ValueError: If the Websockets server URL is missing.
        """
        super().__init__()

        if not api_config.velide_websockets_server:
            raise ValueError("Velide Websockets server URL is not defined.")

        self.api_config = api_config
        self.auth_service = auth_service
        self.journal = journal
        self.signals = VelideWebsocketsSignals()
        self.logger = logging.getLogger(__name__)

        # Control flags
        self._is_running = True
        self._transport: Optional[WebsocketsTransport] = None
        self._loop = None
        self._task = None
        
        # Retry logic state
        self._retry_delay = 2

        # Pre-compile the query for performance
        self._subscription_query = gql("""
            subscription LatestAction($authorization: String!) {
                latestAction(authorization: $authorization) {
                    actionType
                    timestamp
                    offset
                    deliveryman {
                        id
                        name
                    }
                    delivery {
                        id
                        routeId
                        createdAt
                        endedAt
                    }
                    route {
                        id
                        deliveries {
                            id
                            createdAt
                        }
                    }
                }
            }
        """)
        if api_config.native:
            self._subscription_query = gql("""subscription($merchantId: ID!, $connectionId: ID!) {
                integrationJobStatusUpdated(merchantId:$merchantId,connectionId:$connectionId) { jobId status }
            }""")
            if journal:
                from api.native_change_contract import CHANGE_FIELDS
                self._subscription_query = gql("""subscription($merchantId:ID!,$connectionId:ID!,$after:String) {
                    integrationOrderChanges(merchantId:$merchantId,connectionId:$connectionId,afterSequence:$after) {
                    """ + CHANGE_FIELDS + " } }")

    def stop(self):
        """
        Thread-safe method to stop the worker.
        Signals the loop to exit and force-closes the active transport.
        """
        self._is_running = False
        self.logger.debug("Solicitação de parada do WebSocket recebida.")
        
        if self._loop and self._task:
            try:
                # Interrupt read-only token wait/connect/backoff as well as an
                # open subscription. Async context managers still close cleanly;
                # the pool does not finish until that cleanup has returned.
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:
                pass

    def run(self):
        """
        Entry point for the QRunnable. Sets up the asyncio loop.
        """
        try:
            self.logger.debug("Iniciando thread do WebSocket Velide...")
            asyncio.run(self._run_main_loop())
        except asyncio.CancelledError:
            if self._is_running:
                raise
        except Exception as e:
            self.logger.exception("Falha fatal no WebSocket.")
            self.signals.error_occurred.emit(str(e))
        finally:
            self.signals.connection_closed.emit("Worker encerrado.")
            self.signals.finished.emit()

    async def _run_main_loop(self):
        """
        The main lifecycle loop. Handles token retrieval, connection attempts,
        and exponential backoff logic.
        """
        self._retry_delay = 2
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()

        while self._is_running:
            try:
                # 1. State: Connecting
                self.signals.connection_state_changed.emit(ConnectionState.CONNECTING)

                # 2. Self-Healing: Get a fresh token before every connection attempt
                token = await AsyncTokenProvider.get_valid_token(self.auth_service)

                # 3. Connect and Listen
                await self._subscribe_and_listen(token)

            except (ConnectionClosedError, OSError, asyncio.TimeoutError) as e:
                if getattr(e, "code", None) == 4403:
                    self.signals.error_occurred.emit("Acesso ao canal do Velide recusado.")
                    self.signals.connection_state_changed.emit(ConnectionState.ERROR)
                    break
                self.logger.warning(
                    f"Conexão perdida ou falha na rede ({type(e).__name__}: {e}). "
                    f"Tentando reconectar em {self._retry_delay}s...",
                    extra={"user_message": f"Conexão com o Velide interrompida. Nova tentativa em {self._retry_delay:g} s."}
                )
                self.signals.connection_state_changed.emit(
                    ConnectionState.DISCONNECTED
                )

            except TransportQueryError as e:
                denied = any((item.get("extensions") or {}).get("code") in ("FORBIDDEN", "ACCESS_DENIED")
                             for item in getattr(e, "errors", None) or [] if isinstance(item, dict))
                self.signals.error_occurred.emit("Acesso ao canal do Velide recusado." if denied else str(e))
                self.signals.connection_state_changed.emit(ConnectionState.ERROR)
                break

            except TransportError as e:
                # Should restart almost immediately. This is cleaned up later.
                self.logger.warning(
                    f"Erro de transporte: {e}",
                    extra={"user_message": f"Conexão com o Velide interrompida. Nova tentativa em {self._retry_delay:g} s."}
                )
                self.signals.connection_state_changed.emit(
                    ConnectionState.DISCONNECTED
                )
                # We don't break here; the next loop will fetch a fresh token.

            except Exception as e:
                # Critical logic error or unexpected crash
                error_msg = str(e)
                self.logger.exception("Erro inesperado no WebSocket.", extra={"diagnostic_only": True})
                
                # Check for fatal auth errors to stop spamming
                if "Sessão expirada" in error_msg:
                    self.signals.error_occurred.emit(
                        "Sessão expirada. Parando conexões."
                    )
                    self.signals.connection_state_changed.emit(ConnectionState.ERROR)
                    break

                self.signals.connection_state_changed.emit(ConnectionState.ERROR)
                self.signals.error_occurred.emit(f"Erro interno: {error_msg}")

            # Wait before retrying (Exponential Backoff)
            if self._is_running:
                for _ in range(max(1, int(self._retry_delay * 10))):
                    if not self._is_running:
                        break
                    await asyncio.sleep(0.1)
                self._retry_delay = min(self._retry_delay * 2, 60)
        
        # Loop finished cleanly
        self.signals.connection_state_changed.emit(ConnectionState.DISCONNECTED)

    async def _subscribe_and_listen(self, token: str):
        """
        Establishes the WebSocket connection and processes the subscription stream.
        
        Args:
            token: The valid authorization token.
        """
        # Protocol: graphql-transport-ws
        self._transport = WebsocketsTransport(
            url=self.api_config.velide_websockets_server,
            init_payload={"Authorization": "Bearer " + (token[7:] if token.startswith("Bearer ") else token),
                          "X-Merchant-ID": self.api_config.native.merchant_id} if self.api_config.native else {},
            subprotocols=["graphql-transport-ws"] if self.api_config.native else None,
            keep_alive_timeout=60,
            ping_interval=30
        )

        variables: Dict[str, str] = {"authorization": token}
        if self.api_config.native:
            variables = {"merchantId": self.api_config.native.merchant_id, "connectionId": self.api_config.native.connection_id}
            if self.journal:
                checkpoint = self.journal.feed_status()
                variables["after"] = checkpoint["cursor"] if checkpoint["initialized"] else None

        async with Client(
            transport=self._transport, fetch_schema_from_transport=False
        ) as session:
            self.logger.info("Conexão com o Velide restabelecida." if getattr(self, "_connected_once", False)
                             else "Conectado ao Velide.")
            self._connected_once = True
            self.signals.connection_state_changed.emit(ConnectionState.CONNECTED)
            
            # CRITICAL: Reset retry delay upon successful connection
            self._retry_delay = 2

            async for data in session.subscribe(
                self._subscription_query, 
                variable_values=variables
            ):
                if not self._is_running:
                    break
                if self.api_config.native:
                    if self.journal:
                        self.journal.accept_change_page(data["integrationOrderChanges"])
                        self.signals.refresh_requested.emit()
                    else:
                        job = (data.get("integrationJobStatusUpdated") or {}).get("jobId")
                        if isinstance(job, str) and job:
                            self.signals.job_changed.emit(job)
                        else:
                            self.signals.refresh_requested.emit()
                    continue
                
                # Safe data extraction
                action_data = data.get("latestAction")
                if action_data:
                    try:
                        validated_action = LatestAction.model_validate(action_data)
                        self.signals.action_received.emit(validated_action)
                    except (ValidationError, KeyError):
                        self.logger.exception("Erro de validação de dados.", extra={"diagnostic_only": True})
                        self.signals.error_occurred.emit("INCOMPLETE_UPDATE")
                elif "latestAction" not in data:
                    self.signals.error_occurred.emit("INCOMPLETE_UPDATE")
