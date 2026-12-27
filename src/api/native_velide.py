"""Direct native GraphQL transport. Acceptance and delivery creation are separate."""
from hashlib import sha256
from typing import List, Optional
from uuid import UUID

import httpx
from utils.sync_timing import http_options
import pytz
from pydantic import AwareDatetime, BaseModel, Field

from models.velide_delivery_models import DeliverymanResponse
from config import TargetSystem


class NativeApiError(Exception):
    def __init__(self, message, code="REMOTE_ERROR", retryable=False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


class NativeRequest(BaseModel):
    input: dict


class LinkCandidate(BaseModel):
    id: UUID
    address: str = Field(min_length=1)
    additionalInfo: Optional[str] = None
    createdAt: AwareDatetime
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class LinkOptions(BaseModel):
    externalOrderId: str
    connectionName: str
    deliveries: List[LinkCandidate]


STATE_FIELDS = """externalOrderId found revision logisticsRevision jobId importStatus deliveryId deliveryStatus
    deleted heldAt cancelledAt cancellationReason cancellation cancellationRequestId retainedOutcome code retryable error
    execution { id revision courierId status startedAt completedAt abortedAt }
    source { connectionId externalOrderId customerName customerContact sourceContext }
    request { rawAddress rawComplemento rawNeighbourhood rawReference createdAtIntent }"""


class NativeVelide:
    def __init__(self, access_token, api_config, target_system, reconciliation_config=None):
        self.config, self.target = api_config, target_system
        self.native = api_config.native
        self._token = access_token[7:] if access_token.startswith("Bearer ") else access_token
        self._client = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(timeout=self.config.timeout, verify=self.config.use_ssl,
            headers={"Authorization": "Bearer " + self._token, "X-Merchant-ID": self.native.merchant_id})
        return self

    async def __aexit__(self, *args):
        await self._client.aclose()

    async def _request(self, query, variables, field):
        response = await self._client.post(self.config.velide_server, json={"query": query, "variables": variables},
                                           **http_options(self))
        # Some GraphQL servers return 400 for schema validation. Only state
        # queries can negotiate optional fields; never replay a mutation.
        validation = response.status_code == 400 and field in ("integrationOrders", "integrationOrderStates")
        if response.status_code != 200 and not validation:
            raise NativeApiError("Native API HTTP {}".format(response.status_code),
                                 "HTTP_{}".format(response.status_code), response.status_code in (401, 408, 429) or response.status_code >= 500)
        try:
            body = response.json()
            if body.get("errors"):
                error = body["errors"][0]
                code = error.get("extensions", {}).get("code", "GRAPHQL_ERROR")
                # HTTP 200 does not mean a permanent business rejection. Yoga
                # may mask a temporary resolver/DB outage as an internal error.
                retryable = error.get("extensions", {}).get("retryable") is True or code in (
                    "UNAUTHENTICATED", "TOKEN_EXPIRED", "INTERNAL_SERVER_ERROR", "INTERNAL_ERROR",
                    "AUTHORIZATION_UNAVAILABLE", "SERVICE_UNAVAILABLE", "TEMPORARY_FAILURE",
                ) or code == "GRAPHQL_ERROR" and error.get("message") == "Unexpected error."
                raise NativeApiError(error.get("message", "GraphQL error"), code, retryable)
            if validation:
                raise NativeApiError("Native API HTTP 400", "HTTP_400")
            result = body["data"][field]
        except (ValueError, KeyError, TypeError) as error:
            raise NativeApiError("Invalid native API response", "INVALID_RESPONSE", True) from error
        if isinstance(result, dict) and result.get("success") is False:
            raise NativeApiError(result.get("error") or "Native operation rejected",
                                 result.get("code") or "REJECTED", result.get("retryable") is True)
        return result

    async def validate_scope(self):
        merchants = await self._request("query { myMerchants { id permissions settings { timezone } } }", {}, "myMerchants")
        selected = next((m for m in merchants if m["id"] == self.native.merchant_id), None)
        required = {"integration.import", "integration.read", "integration.cancel", "integration.retry", "courier.read"}
        if selected is None or not required.issubset(set(selected.get("permissions", []))):
            raise NativeApiError("Select an authorized merchant with the required integration permissions", "MERCHANT_ACCESS")
        if selected.get("settings", {}).get("timezone") != self.native.timezone:
            raise NativeApiError("Configured source timezone differs from merchant timezone", "TIMEZONE_MISMATCH")
        # This also checks the principal's source binding, even with no orders yet.
        await self.order_states([])
        return selected

    def _build_variables_to_add_delivery(self, order):
        if order.request_variables is not None:
            return NativeRequest.model_validate(order.request_variables)
        created = order.created_at
        if created.tzinfo is None:
            created = pytz.timezone(self.native.timezone).localize(created, is_dst=None)
        key = "integration:{}:{}".format(self.native.connection_id, sha256(order.internal_id.encode("utf-8")).hexdigest())
        return NativeRequest(input={
            "merchantId": self.native.merchant_id, "idempotencyKey": key,
            "rawAddress": order.address, "rawComplemento": order.address2,
            "rawNeighbourhood": order.neighbourhood if self.config.use_neighbourhood else None, "rawReference": order.reference,
            "createdAtIntent": created.isoformat(), "integration": {
                "connectionId": self.native.connection_id, "externalOrderId": order.internal_id,
                "customerName": order.customer_name, "customerContact": order.customer_contact,
                "sourceContext": order.source_context,
            },
        })

    async def submit_import(self, request):
        result = await self._request("""mutation($input:ImportDeliveryInput!) {
            importIntegrationOrder(input:$input) { success jobId code retryable error }
        }""", request, "importIntegrationOrder")
        if not result.get("jobId"):
            raise NativeApiError("Accepted import has no job ID", "INVALID_RESPONSE", True)
        return result

    async def _state_request(self, query, variables, field):
        if self.target == TargetSystem.FARMAX:
            query = query.replace(" deliveryStatus", " deliveryStatus currentAddress")
        while True:
            try:
                states = await self._request(query, variables, field)
                break
            except NativeApiError as error:
                # Rolling upgrades: retry only an unknown optional selection.
                # Neither optional field affects authorization.
                missing = next((key for key in ("logisticsRevision", "currentAddress")
                                if f'Cannot query field "{key}"' in str(error) and " " + key in query), None)
                if not missing or error.code not in ("GRAPHQL_ERROR", "GRAPHQL_VALIDATION_FAILED"):
                    raise
                query = query.replace(" " + missing, "")
        # Do not retain coordinates, provider metadata or an arbitrary label.
        if isinstance(states, list):
            for state in states:
                if isinstance(state, dict) and "currentAddress" in state:
                    address = state.pop("currentAddress")
                    if isinstance(address, dict) and all(isinstance(address.get(k), str) and address[k].strip()
                                                         for k in ("street", "houseNumber")):
                        state["currentAddress"] = {k: address[k] for k in ("street", "houseNumber")}
        return states

    async def order_states(self, references):
        result = await self._state_request("""query($merchantId:ID!,$connectionId:ID!,$refs:[String!]!) {
            integrationOrderStates(merchantId:$merchantId,connectionId:$connectionId,externalOrderIds:$refs) {
            """ + STATE_FIELDS + " } }", {"merchantId": self.native.merchant_id,
                                           "connectionId": self.native.connection_id, "refs": references}, "integrationOrderStates")
        if not isinstance(result, list) or sorted(item.get("externalOrderId") for item in result) != sorted(references):
            raise NativeApiError("Incomplete source-state response", "INVALID_RESPONSE", True)
        return result

    async def list_orders(self, after=""):
        states = await self._state_request("""query($merchantId:ID!,$connectionId:ID!,$after:String) {
            integrationOrders(merchantId:$merchantId,connectionId:$connectionId,after:$after,limit:100) {
            """ + STATE_FIELDS + " } }", {"merchantId": self.native.merchant_id,
                                           "connectionId": self.native.connection_id, "after": after}, "integrationOrders")
        if not isinstance(states, list) or len(states) > 100:
            raise NativeApiError("Invalid source inventory", "INVALID_RESPONSE", True)
        ids = [state["externalOrderId"] for state in states]
        if ids != sorted(set(ids)) or any(value <= after for value in ids):
            raise NativeApiError("Source inventory did not advance", "INVALID_RESPONSE", True)
        return states

    async def order_changes(self, after="0"):
        from api.native_change_contract import CHANGE_FIELDS, validate_change_page
        page = await self._request("""query($merchantId:ID!,$connectionId:ID!,$after:String) {
            integrationOrderChanges(merchantId:$merchantId,connectionId:$connectionId,afterSequence:$after,limit:100) {
            """ + CHANGE_FIELDS + " } }", {"merchantId": self.native.merchant_id,
                                           "connectionId": self.native.connection_id, "after": after}, "integrationOrderChanges")
        validate_change_page(page)
        if page["afterSequence"] != after:
            raise NativeApiError("Mismatched integration change cursor", "INVALID_RESPONSE", True)
        return page

    async def cancel_order(self, external_order_id, request_id=None):
        return await self._request("""mutation($merchantId:ID!,$connectionId:ID!,$externalOrderId:String!,$requestId:String) {
            cancelIntegrationOrder(merchantId:$merchantId,connectionId:$connectionId,externalOrderId:$externalOrderId,requestId:$requestId)
            { success jobId code retryable error cancellation cancellationRequestId } }""", {"merchantId": self.native.merchant_id,
                "connectionId": self.native.connection_id, "externalOrderId": external_order_id, "requestId": request_id},
                "cancelIntegrationOrder")

    async def retry_order(self, external_order_id):
        return await self._order_mutation("retryIntegrationOrder", external_order_id)

    def _link_order(self, internal, job_id):
        return dict(merchantId=self.native.merchant_id, connectionId=self.native.connection_id,
                    externalOrderId=internal, jobId=job_id)

    async def delivery_link_options(self, internal, job_id):
        result = await self._request("""query($merchantId:ID!, $connectionId:ID!, $externalOrderId:String!, $jobId:ID!) {
            integrationDeliveryLinkOptions(merchantId:$merchantId, connectionId:$connectionId,
                externalOrderId:$externalOrderId, jobId:$jobId) {
                externalOrderId connectionName deliveries { id address additionalInfo createdAt revision }
            }
        }""", self._link_order(internal, job_id), "integrationDeliveryLinkOptions")
        if result is None:
            return None
        preview = LinkOptions.model_validate(result)
        if preview.externalOrderId != internal or len({d.id for d in preview.deliveries}) != len(preview.deliveries):
            raise NativeApiError("Invalid delivery preview", "INVALID_RESPONSE")
        return preview

    async def link_existing_delivery(self, internal, job_id, candidate):
        data = self._link_order(internal, job_id)
        data.update(deliveryId=str(candidate.id), revision=candidate.revision)
        result = await self._request("""mutation($input:DeliveryLinkInput!) {
            linkExistingDelivery(input:$input) { success code retryable }
        }""", {"input": data}, "linkExistingDelivery")
        if not isinstance(result, dict) or result.get("success") is not True:
            raise NativeApiError("Unconfirmed delivery link", "INVALID_RESPONSE", True)
        return result

    async def _order_mutation(self, field, external_order_id):
        return await self._request("mutation($merchantId:ID!,$connectionId:ID!,$externalOrderId:String!) { "
            + field + "(merchantId:$merchantId,connectionId:$connectionId,externalOrderId:$externalOrderId)"
            + " { success jobId code retryable error } }", {"merchantId": self.native.merchant_id,
                "connectionId": self.native.connection_id, "externalOrderId": external_order_id}, field)

    async def get_deliverymen(self):
        result = await self._request("query($merchantId:ID!) { couriers(merchantId:$merchantId) { success error couriers { id name } } }",
                                     {"merchantId": self.native.merchant_id}, "couriers")
        return [DeliverymanResponse.model_validate(row) for row in result["couriers"]]
