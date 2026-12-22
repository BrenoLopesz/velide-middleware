"""Modern asynchronous import protocol, with durable acceptance and restart."""
from models.velide_delivery_models import DeliveryResponse
from services.integration_recovery import RecoveryBlocked, recorded_time, internal_identity
import pytz
import httpx


IMPORT_MUTATION = """
mutation ImportFromERP($input: ImportDeliveryInput!) {
  importDelivery(input: $input) { success error jobId idempotencyKey }
}
"""
JOB_QUERY = """
query ImportedJob($jobId: ID!) {
  getJobStatus(jobId: $jobId) {
    success error
    job {
      id merchantId status createdAt
      payload { idempotencyKey createdAtIntent }
      result { deliveryId error errorCode retryable }
    }
  }
}
"""


class ImportPending(RecoveryBlocked):
    """Accepted import; periodic durable recovery owns further polling."""


class ImportFailed(RecoveryBlocked):
    """Definitive failure retained for correction, never silently reimported."""


class ImportDelivery:
    def __init__(self, client, store, ready=None):
        self.client, self.store = client, store
        self.ready = ready

    async def query(self, document, variables, field):
        if self.client._client is None:
            raise RecoveryBlocked("Authenticated client is not open")
        response = await self.client._client.post(
            self.client._api_config.velide_server,
            json={"query": document, "variables": variables},
        )
        response.raise_for_status()
        result = response.json()
        payload = result.get("data", {}).get(field)
        if result.get("errors") or not payload or payload.get("success") is not True:
            raise RecoveryBlocked("Import protocol rejected: " + str(payload))
        return payload

    @staticmethod
    def build_input(order, merchant_timezone):
        # A timezone-free ERP receipt must be normalized by its mapper/configuration,
        # not silently interpreted in the integration host's timezone.
        received = order.created_at
        if received.utcoffset() is None:
            if not merchant_timezone:
                raise RecoveryBlocked("ERP receipt requires configured merchant_timezone")
            try:
                received = pytz.timezone(merchant_timezone).localize(
                    received, is_dst=None
                )
            except (pytz.UnknownTimeZoneError, pytz.InvalidTimeError) as exc:
                raise RecoveryBlocked("ERP receipt has ambiguous/invalid local time") from exc
        received_at = recorded_time(received.isoformat()).isoformat()
        return dict(
            rawAddress=order.address, rawComplemento=order.address2,
            rawNeighbourhood=order.neighbourhood, rawReference=order.reference,
            createdAtIntent=received_at,
        )

    async def add(self, order):
        request = self.build_input(order, self.store.merchant_timezone)
        frozen, receipt = self.store.modern_import_intent(order.internal_id, request)
        if receipt:
            return DeliveryResponse.model_validate(receipt)
        return await self.resume(order.internal_id, frozen)

    async def resume(self, internal_id, frozen):
        internal_id = internal_identity(internal_id)
        if frozen.get("protocol") != "import-delivery-v1":
            raise RecoveryBlocked("Legacy import requires evidence-based upgrade")
        if frozen["input"].get("merchantId") != self.store.scope[0]:
            raise RecoveryBlocked("Frozen import belongs to a different merchant")
        job = self.store.import_job(internal_id)
        if not job:
            raise RecoveryBlocked("Missing durable import job record")
        job_id, status, error = job
        if status == "FAILED":
            raise ImportFailed(error or "Import job failed")
        if not job_id:
            if any(internal_identity(internal) == internal_id for _, internal in self.store.mappings()):
                raise RecoveryBlocked("Existing mapping forbids another import")
            guard = getattr(self.store, "farmax_dispatch", None)
            if guard and (not self.ready or not guard.staged_preflight(internal_id, frozen, self.ready)):
                raise ImportPending("Farmax import awaiting verification")
            accepted = await self.query(IMPORT_MUTATION, {"input": frozen["input"]},
                                        "importDelivery")
            if accepted.get("idempotencyKey") != frozen["input"]["idempotencyKey"]:
                raise RecoveryBlocked("Import acceptance has a different request identity")
            job_id = accepted.get("jobId")
            self.store.accept_import_job(internal_id, job_id)
        payload = await self.query(JOB_QUERY, {"jobId": job_id}, "getJobStatus")
        remote = payload.get("job")
        if not remote or remote.get("id") != job_id:
            raise RecoveryBlocked("Missing/mismatched import job")
        if remote.get("merchantId") != self.store.scope[0]:
            raise RecoveryBlocked("Import job belongs to a different merchant")
        stored_input = remote.get("payload") or {}
        if stored_input.get("idempotencyKey") != frozen["input"]["idempotencyKey"]:
            raise RecoveryBlocked("Import job has a different request identity")
        if recorded_time(stored_input.get("createdAtIntent")) != recorded_time(
                frozen["input"].get("createdAtIntent")):
            raise RecoveryBlocked("Import job changed the original receipt time")
        status = remote["status"]
        result = remote.get("result") or {}
        if status == "COMPLETED":
            if not result.get("deliveryId"):
                raise RecoveryBlocked("Completed import lacks delivery identity")
            # This response means import completed, not delivery fulfilled.
            receipt = dict(id=result["deliveryId"], createdAt=remote["createdAt"])
            validated = DeliveryResponse.model_validate(receipt)
            recorded_time(receipt["createdAt"])
            self.store.complete_import(internal_id, job_id, receipt)
            return validated
        if status == "FAILED":
            error = result.get("errorCode") or result.get("error") or "Import failed"
            self.store.update_import_job(internal_id, status, error)
            raise ImportFailed(error)
        self.store.update_import_job(internal_id, status)
        raise ImportPending(job_id)

    async def resume_pending(self):
        completed, failures = [], []
        for internal_id, frozen in self.store.pending_imports():
            try:
                result = await self.resume(internal_id, frozen)
                completed.append((internal_id, result.id))
            except ImportPending:
                continue
            except (RecoveryBlocked, httpx.HTTPError) as exc:
                failures.append((internal_id, str(exc)))
        return completed, failures
