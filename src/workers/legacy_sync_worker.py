"""One frozen, preflighted legacy mutation; the journal owns all durable retries."""
import asyncio
import logging

import httpx
from PyQt5.QtCore import QObject, QRunnable, pyqtSignal
from pydantic import ValidationError

from api.velide_gateway import freeze_gateway
from config import TargetSystem
from models.velide_delivery_models import (
    GraphQLRequestError, GraphQLResponseError, GraphQLParseError, LegacyAddressRejected,
)
from utils.log_messages import humanize_error
from utils.sync_timing import trace_http, timing


class LegacySignals(QObject):
    result = pyqtSignal(object)
    failed = pyqtSignal(dict)


class LegacySyncError(Exception):
    def __init__(self, message, code, retryable):
        super().__init__(message)
        self.code, self.retryable = code, retryable


class LegacySyncWorker(QRunnable):
    def __init__(self, gateway, operation, argument, preflight=None):
        super().__init__()
        self.gateway = freeze_gateway(gateway)
        self.operation, self.argument, self.preflight = operation, argument, preflight
        self.signals = LegacySignals()
        self.trace_row = None

    def run(self):
        try:
            result = asyncio.run(self._run())
            if self.trace_row:
                timing("legacy.result", sale=self.trace_row["internal_id"], attempt=self.trace_row["attempts"])
            self.signals.result.emit(result)
        except Exception as error:
            if self.trace_row:
                timing("legacy.error", sale=self.trace_row["internal_id"], attempt=self.trace_row["attempts"])
            if isinstance(error, LegacySyncError):
                code, retryable = error.code, error.retryable
            elif isinstance(error, GraphQLRequestError):
                code = "HTTP_{}".format(error.status_code)
                retryable = error.status_code in (401, 408, 429) or error.status_code >= 500
            elif isinstance(error, LegacyAddressRejected):
                code, retryable = "INVALID_ADDRESS", False
            elif isinstance(error, GraphQLResponseError) and error.errors:
                code, retryable = "GRAPHQL_ERROR", True
            elif (self.operation == "ADD" and getattr(self.gateway, "target", None) == TargetSystem.FARMAX
                  and isinstance(error, (httpx.ReadTimeout, httpx.ReadError, httpx.WriteError,
                                         httpx.WriteTimeout, httpx.RemoteProtocolError,
                                         GraphQLParseError, GraphQLResponseError))):
                code, retryable = "UNCERTAIN_RESPONSE", True
            elif isinstance(error, (httpx.RequestError, GraphQLParseError, GraphQLResponseError)):
                code, retryable = "TRANSPORT_ERROR", True
            else:
                code, retryable = "INVALID_REQUEST", not isinstance(error, (ValueError, ValidationError, TypeError))
            if code not in ("LOCAL_PRECONDITION", "INVALID_ADDRESS", "CANCEL_NOT_CONFIRMED"):
                logging.getLogger(__name__).exception("Legacy %s failed: %s", self.operation, error,
                    extra={"user_message": humanize_error(error)})
            failure = {"message": str(error), "code": code, "retryable": retryable}
            if self.operation == "ADD" and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                failure["not_sent"] = True
            self.signals.failed.emit(failure)

    async def _run(self):
        client = self.gateway.get_client()
        if client is None:
            raise LegacySyncError("A sessão mudou antes do envio. Aguarde a conexão atual.", "AUTH_REQUIRED", True)
        async with client:
            if not self.gateway.is_ready() or (self.preflight is not None and not self.preflight()):
                raise LegacySyncError("A situação do pedido mudou antes do envio.", "LOCAL_PRECONDITION", False)
            if self.trace_row:
                trace_http(client, self.trace_row)
            if self.operation == "ADD":
                # Exactly one HTTP attempt. Recovery belongs to the journal.
                response = await client.add_delivery(self.argument, retry=False)
                if not response or not response.id:
                    raise LegacySyncError("API returned success but no ID found.", "INVALID_RESPONSE", True)
                return response.id
            if self.operation == "DELETE":
                if not self.argument:
                    raise LegacySyncError("O cancelamento ainda não tem identificação da entrega no Velide.", "MISSING_DELIVERY_ID", False)
                if await client.delete_delivery(self.argument, retry=False) is not True:
                    raise LegacySyncError(
                        "O Velide não confirmou o cancelamento. Confira a entrega e a loja antes de tentar novamente.",
                        "CANCEL_NOT_CONFIRMED", False)
                return self.argument
            raise ValueError("Operação legada desconhecida: " + self.operation)
