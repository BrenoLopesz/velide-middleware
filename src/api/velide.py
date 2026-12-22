from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
import httpx
from utils.sync_timing import http_options
import pytz
from httpx import TimeoutException

from models.velide_delivery_models import (
    AddDeliveryVariables,
    DeleteDeliveryVariables,
    DeliveryResponse,
    DeliverymanResponse,
    GlobalSnapshotData,
    GraphQLParseError,
    GraphQLPayload,
    GraphQLRequestError,
    GraphQLResponse,
    GraphQLResponseError,
    LegacyAddressRejected,
    MetadataInput,
    Order,
)
from config import ApiConfig, ReconciliationConfig, TargetSystem
from utils.async_retry import async_retry, execute_with_retry
from api.reconciliation import DeliveryReconciliationStrategy


class Velide:
    """Client for interacting with Velide delivery API via GraphQL."""

    # GraphQL mutation as class constant for reusability
    ADD_DELIVERY_MUTATION = """
        mutation AddDeliveryFromIntegration(
            $metadata: MetadataInput!,
            $address: String,
            $address2: String,
            $neighbourhood: String,
            $reference: String,
            $offset: Int,
            $timestamp: Date,
            $idempotencyKey: String
        ) {
            addDeliveryFromIntegration(
                metadata: $metadata
                address: $address
                address2: $address2
                neighbourhood: $neighbourhood
                reference: $reference
                offset: $offset
                timestamp: $timestamp
                idempotencyKey: $idempotencyKey
            ) {
                id
                routeId
                endedAt
                createdAt
                location {
                    properties {
                        name
                        housenumber
                        street
                        neighbourhood
                    }
                }
            }
        }
    """

    DELETE_DELIVERY_MUTATION = """
        mutation DeleteDelivery($deliveryId: String!) {
            deleteDelivery(deliveryId: $deliveryId)
        }
    """

    GET_DELIVERYMEN_QUERY = """
        query {
            deliverymen {
                id
                name
            }
        }
    """

    GET_GLOBAL_SNAPSHOT_QUERY = """
        query GetGlobalSnapshot {
            deliveries {
                id
                createdAt
                metadata {
                    customerName
                    integrationName
                }
                location {
                    properties {
                        street
                        housenumber
                    }
                }
            }
            deliverymen {
                id
                name
                route {
                    id
                    startedAt
                    endAt
                    deliveries {
                        id
                        createdAt
                    }
                }
            }
        }
    """

    def __init__(
        self,
        access_token: str,
        api_config: ApiConfig,
        target_system: TargetSystem,
        reconciliation_config: Optional[ReconciliationConfig] = None,
        recovery_store=None,
    ):
        """
        Initialize the Velide API client.

        Args:
            access_token: Bearer token for API authentication
            api_config: Configuration object containing URL, timeout, SSL settings
            target_system: The integration target identifier
            reconciliation_config: Optional configuration for reconciliation on retry
        """
        self._access_token = access_token
        self._api_config = api_config
        self._target_system = target_system
        self._client: Optional[httpx.AsyncClient] = None
        self._reconciliation_config = reconciliation_config
        self._recovery_store = recovery_store
        self._reconciliation_strategy: Optional[DeliveryReconciliationStrategy] = None

        # Initialize reconciliation strategy if enabled
        if (
            reconciliation_config is not None
            and reconciliation_config.retry_reconciliation_enabled
        ):
            self._reconciliation_strategy = DeliveryReconciliationStrategy(
                velide_client=self,
                config=reconciliation_config,
            )

    async def __aenter__(self):
        """Called when entering the 'async with' block."""
        # Create headers dict here
        headers = {
            "Content-Type": "application/json",
            "Authorization": self._access_token,
        }
        if self._recovery_store:
            headers["X-Merchant-ID"] = self._recovery_store.scope[0]
        # Create the client here. It will use the currently active event loop.
        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=self._api_config.timeout,
            verify=self._api_config.use_ssl,
        )
        return self  # Return self so you can call methods on it inside the block

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Called when exiting the 'async with' block. Ensures cleanup."""
        # Cleanly close the client and its connections.
        if self._client:
            await self._client.aclose()

    async def _on_add_delivery_exception(
        self,
        exc: Exception,
        attempt: int,
        args: tuple,
        kwargs: dict
    ) -> Optional[DeliveryResponse]:
        """
        Callback invoked when add_delivery encounters an exception.

        Checks if reconciliation is enabled and if the exception is a timeout.
        If so, attempts to reconcile by checking if the delivery was actually
        created on the server before the timeout occurred.

        Args:
            exc: The exception that was raised
            attempt: The current retry attempt number
            args: Positional arguments passed to add_delivery
            kwargs: Keyword arguments passed to add_delivery

        Returns:
            DeliveryResponse if reconciliation finds the delivery, None otherwise
        """
        # Check if reconciliation is enabled
        if (
            self._reconciliation_strategy is None
            or self._reconciliation_config is None
        ):
            return None

        # Only reconcile on timeout exceptions
        if not isinstance(exc, TimeoutException):
            return None

        # Apply configured delay before reconciliation check
        import asyncio
        await asyncio.sleep(self._reconciliation_config.retry_reconciliation_delay_seconds)

        # FIX: Slice args to remove 'self' (args[0])
        # We assume args[1:] contains the actual arguments for the method
        actual_args = args[1:] if len(args) > 0 else ()

        # Attempt to find the delivery via reconciliation
        return await self._reconciliation_strategy.check_exists(*actual_args, **kwargs)

    async def add_delivery(
        self,
        order: Order,
        *, retry: bool = True,
    ) -> DeliveryResponse:
        """
        Add a delivery via GraphQL mutation with full type safety.
        Retry behaviour is read from the runtime ApiConfig.

        Args:
            order: Validated order

        Returns:
            DeliveryResponse: The created delivery information

        Raises:
            GraphQLRequestError: When the HTTP request fails
            GraphQLParseError: When response parsing fails
            GraphQLResponseError: When response structure is invalid
            ValidationError: When input data validation fails
        """
        if self._recovery_store:
            from api.import_delivery import ImportDelivery
            return await ImportDelivery(self, self._recovery_store).add(order)
        variables = self._build_variables_to_add_delivery(order)

        async def _impl():
            payload = GraphQLPayload(query=self.ADD_DELIVERY_MUTATION, variables=variables)

            # Make request and parse response
            response = await self._execute_request(payload)

            # Use the new generic parser
            parsed_response = self._parse_response(
                response, data_key="addDeliveryFromIntegration"
            )
            return DeliveryResponse.model_validate(parsed_response)

        async def _on_exc(exc, attempt, retry_args, retry_kwargs):
            # Reconstruct args in the shape _on_add_delivery_exception expects.
            # It slices args[1:] to drop 'self', so we prepend it.
            return await self._on_add_delivery_exception(exc, attempt, (self, order), {})

        # The durable dispatcher owns retry scheduling/counts. Its worker still
        # calls this deployed operation, but performs exactly one HTTP attempt.
        if not retry:
            return await _impl()
        return await execute_with_retry(
            _impl,
            operation_desc="enviar nova entrega",
            max_retries=self._api_config.add_delivery_max_retries,
            initial_delay=self._api_config.add_delivery_initial_delay,
            backoff_factor=self._api_config.add_delivery_backoff_factor,
            on_exception=_on_exc,
        )

    async def delete_delivery(self, delivery_id: str, *, retry: bool = True) -> bool:
        """
        Deletes a delivery by ID.

        Args:
            delivery_id: The unique ID of the delivery to remove.

        Returns:
            bool: True if deletion was successful.
        """
        async def _impl():
            variables = DeleteDeliveryVariables(deliveryId=delivery_id)
            payload = GraphQLPayload(query=self.DELETE_DELIVERY_MUTATION, variables=variables)
            response = await self._execute_request(payload)
            return self._parse_response(response, data_key="deleteDelivery") is True

        if not retry:
            return await _impl()
        # Preserve the no-journal client's existing three-attempt policy.
        return await execute_with_retry(_impl, operation_desc="deletar entrega", max_retries=3)

    @async_retry(operation_desc="buscar entregadores", max_retries=3)
    async def get_deliverymen(self) -> List[DeliverymanResponse]:
        """
        Retrieves the list of deliverymen.

        Returns:
            DeliverymanResponse: Parsed deliveryman data
        """
        payload = GraphQLPayload(query=self.GET_DELIVERYMEN_QUERY)

        response = await self._execute_request(payload)

        # Use the new generic parser with the correct key (and fix the bug)
        parsed_response = self._parse_response(response, data_key="deliverymen")
        return [DeliverymanResponse.model_validate(dm) for dm in parsed_response]

    @async_retry(operation_desc="buscar snapshot global", max_retries=3)
    async def get_full_global_snapshot(self) -> GlobalSnapshotData:
        """
        Fetches the raw global snapshot data. 
        Pure IO: Fetches and parses, does NOT process logic.
        """
        payload = GraphQLPayload(query=self.GET_GLOBAL_SNAPSHOT_QUERY)
        response = await self._execute_request(payload)
        
        # Parses the full structure (deliveries + deliverymen)
        return self._parse_response(response, data_key=None)

    # NO decorator here - logic is safe, IO is handled by the call below
    async def get_active_deliveries_snapshot(self) -> dict:
        """
        Fetches ALL unassigned deliveries and ALL active routes.
        Returns a simplified dictionary mapping Delivery IDs to their current status.

        Returns:
            dict: { "delivery_id": "STATUS" }
            e.g. { "abc-123": "PENDING", "xyz-789": "ROUTED" }
        """
        if self._recovery_store:
            raise GraphQLResponseError("Scoped reconciliation requires authoritative history")
        # Only the legacy API uses the board snapshot.
        raw_data = await self.get_full_global_snapshot()

        # Flatten the data for easier processing
        return self._flatten_snapshot(raw_data)

    def _build_variables_to_add_delivery(self, order: Order) -> AddDeliveryVariables:
        """
        Build GraphQL variables from order data.

        Args:
            order: Validated order

        Returns:
            GraphQLVariables: Validated variables for the mutation
        """
        if order.request_variables is not None:
            if order.request_variables.get("timestamp") is None:
                raise ValueError("Legacy frozen request has no absolute timestamp; reconcile its outcome before upgrading it")
            return AddDeliveryVariables.model_validate(order.request_variables)
        created_at = order.created_at
        if created_at.tzinfo is None:
            if self._api_config.source_timezone:
                created_at = pytz.timezone(self._api_config.source_timezone).localize(created_at, is_dst=None)
            else:
                # Installed CDS configurations historically interpreted naive
                # receipts in Windows local time. Freeze that instant once.
                created_at = created_at.astimezone()

        # Build metadata
        metadata = MetadataInput(
            integrationName=self._target_system.value,
            customerName=order.customer_name,
            customerContact=getattr(order, "customer_contact", None),
        )

        # Build variables dictionary with required fields
        variables_dict = {
            "metadata": metadata.model_dump(exclude_none=True, by_alias=True),
            "address": order.address,
            "offset": 0,
            "timestamp": round(created_at.timestamp() * 1000),
        }

        # Add optional fields
        if order.reference:
            variables_dict["reference"] = order.reference
        if order.address2:
            variables_dict["address2"] = order.address2
        if self._api_config.use_neighbourhood and order.neighbourhood:
            variables_dict["neighbourhood"] = order.neighbourhood
        if self._api_config.add_delivery_idempotency_enabled:
            variables_dict["idempotencyKey"] = order.internal_id

        return AddDeliveryVariables.model_validate(variables_dict)

    def _calculate_offset(self, created_at_time: datetime) -> int:
        """
        Calculate time offset in milliseconds from sale creation time.

        It assumes the input 'created_at_time' is a timezone-aware datetime object,
        as parsed by Pydantic from an ISO 8601 string with timezone info (e.g., "Z").

        Args:
            created_at_time: Time when the sale was created (timezone-aware).

        Returns:
            int: Offset in milliseconds.
        """
        now_utc = datetime.now(timezone.utc)

        if created_at_time.tzinfo is None:
            if self._api_config.source_timezone:
                created_at_time = pytz.timezone(self._api_config.source_timezone).localize(created_at_time, is_dst=None)
            else:
                created_at_time = created_at_time.astimezone()

        # 3. Calculate difference (Now both are Aware)
        time_difference = now_utc - created_at_time

        # 4. Convert to milliseconds
        offset_in_milliseconds = time_difference.total_seconds() * 1000

        return round(offset_in_milliseconds)

    def _flatten_snapshot(
        self, data: GlobalSnapshotData
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        """
        Helper to convert the strictly typed Snapshot data into a simple Status Map.
        """
        snapshot_map: Dict[str, Tuple[str, Optional[str]]] = {}

        # 1. Process Unassigned Deliveries (Status: PENDING)
        # Pydantic ensures 'data.deliveries' is a list 
        # (never None) due to default_factory
        for item in data.deliveries:
            # None indicates no deliveryman assigned
            snapshot_map[item.id] = ("PENDING", None)

        # 2. Process Assigned Deliveries (Status: ROUTED)
        for dm in data.deliverymen:
            if dm.route:
                for item in dm.route.deliveries:
                    # Store a tuple: (STATUS, DELIVERYMEN_EXTERNAL_ID)
                    if dm.route.started_at:
                        snapshot_map[item.id] = ("ROUTED", dm.id, {
                            "execution_id": dm.route.id,
                            "occurred_at": dm.route.started_at.isoformat(),
                        })
                    else:
                        snapshot_map[item.id] = ("ROUTED", dm.id)

        return snapshot_map

    async def _execute_request(self, payload: GraphQLPayload) -> httpx.Response:
        """
        Execute GraphQL request.

        Args:
            payload: GraphQL payload with query and variables

        Returns:
            httpx.Response: HTTP response object

        Raises:
            GraphQLRequestError: When HTTP request fails
        """
        # Guard clause: Ensure client is initialized
        if self._client is None:
            raise RuntimeError(
                "Client is not initialized. Ensure you are " \
                "using 'async with Velide(...)'."
            )

        response = await self._client.post(
            self._api_config.velide_server,
            json=payload.model_dump(mode="json", by_alias=True),
            **http_options(self),
        )

        if response.status_code != 200:
            raise GraphQLRequestError(response.status_code, response.text)

        return response

    def _parse_response(
        self, response: httpx.Response, data_key: Optional[str] = None
    ) -> Any:
        """
        Generically parse and validate a GraphQL response, 
        extracting data from a specific key.

        Args:
            response: HTTP response from the API
            data_key: The key within the 'data' object 
            to extract (e.g., 'addDeliveryFromIntegration')

        Returns:
            Any: The extracted data (Validated by Pydantic internals)

        Raises:
            GraphQLParseError: When JSON parsing fails
            GraphQLResponseError: When response structure is invalid, contains errors,
                                  or the data_key is missing.
        """
        # 1. Parse JSON
        try:
            response_json = response.json()
        except Exception:
            raise GraphQLParseError(response)

        # 2. Validate response structure
        try:
            graphql_response = GraphQLResponse.model_validate(response_json)
        except Exception as e:
            raise GraphQLResponseError(
                "O Velide retornou uma resposta com formato inesperado."
            ) from e

        # 3. Check for GraphQL errors
        if graphql_response.errors:
            errors = graphql_response.errors
            # The legacy resolver also uses INTERNAL_SERVER_ERROR for outages.
            # Partial data, mixed errors and unrelated operations are ambiguous.
            if (data_key == "addDeliveryFromIntegration" and graphql_response.data is None
                    and len(errors) == 1 and errors[0].get("path") == [data_key]
                    and errors[0].get("message") == "Não foi possível encontrar um endereço válido."
                    and isinstance(errors[0].get("extensions"), dict)
                    and errors[0]["extensions"].get("code") == "INTERNAL_SERVER_ERROR"
                    and not errors[0]["extensions"].get("retryable")):
                raise LegacyAddressRejected(
                    "Não foi possível encontrar um endereço válido. Confira o endereço do pedido "
                    "no sistema de origem e no Velide antes de tentar novamente.", errors=errors)
            raise GraphQLResponseError(
                "O Velide não confirmou a operação. Confira a sincronização antes de reenviar.",
                errors=errors,
            )

        # 4. Check for 'data' field
        if not graphql_response.data:
            raise GraphQLResponseError(f"No 'data' in response: {response_json}")

        # If no specific key is requested, return the whole data object/dict
        if data_key is None:
            return graphql_response.data

        # 5. Extract specific data using the key
        try:
            # Use getattr to dynamically access the attribute
            data = getattr(graphql_response.data, data_key)
            if data is None:
                # Handle cases where the key exists but is null (and not expected)
                raise GraphQLResponseError(
                    f"Data key '{data_key}' is null in response: {response_json}"
                )
            return data
        except AttributeError:
            # This catches if graphql_response.data doesn't 
            # have the attribute `data_key`
            raise GraphQLResponseError(
                f"Expected data key '{data_key}' not found "
                f"in response data: {response_json}"
            )
