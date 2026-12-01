# Operational reconciliation v1 — integration recovery

## Deployment status

Implementation and isolated tests are not production homologation. Do not register
this deployment as a verified `operational-reconciliation-v1` consumer until the
server contract below, existing-identity coverage and Firebird receipt transaction
have been verified. Unknown consumers and old automations remain gate blockers.

Configure `reconciliation.merchant_id` and `reconciliation.branch_id` explicitly.
The existing SQLite file binds permanently to merchant/source/branch and archive
installation. A changed installation or identity scope requires reviewed migration;
it never silently resets checkpoints. Keep mappings, event identities and confirmed
effect receipts indefinitely. The original terminal-row pruning is disabled.

## Recovery and bootstrap

WebSocket signals request a durable catch-up; they never write ERP completion.
The first administrative page fixes H. Every known mapping (including archived
ones and deliveries with no new administrative event) has authoritative state and
fully paginated conventional history read at H. State compares archive frontiers
as arbitrary-precision decimal strings within one installation. Audit/effect
deduplication remains independent of state ordering.

Each delivery transaction commits events, final projection, pending effects and
its execution checkpoint. The administrative cursor commits after all known
mappings have been visited. A crash during catch-up can repeat administrative
pages safely. A mapping added during the run forces another H. A process/file
lock serializes catch-up and effect dispatch, including a second desktop process.

Existing mappings have **no implied baseline**. Provision each checkpoint with
`RecoveryStore.establish_execution_checkpoint(delivery_id, cursor, proof)` only
after reviewing retained ERP receipts/old confirmed obligations. `proof` must
identify that migration evidence. Null cursor is allowed only when it is proven
that no prior effect was sent and full history is recoverable. Unknown/pruned
history blocks readiness. Preserve existing obligations and tombstones. Never
bootstrap from terminal status alone. New imports created by this consumer start
with proven no-effects-sent coverage.

Import command payload and response are durable in SQLite. Retries/restarts reuse
the same source/merchant/branch/order-scoped idempotency key and exact frozen
command, including its legacy offset. Pending pre-upgrade imports require migration
of their original keys/commands; an unknown prior import attempt is a rollout blocker.
An existing mapping forbids new import. No address/content matching occurs in the
recovery-enabled import path. The legacy server import API still must be available
or migrated in a coordinated deployment.

## Expected server API

Queries return `HistoryExecutionRead { success error data }`; `data` is JSON:

* `reconciliationChanges(merchantId, afterCursor, limit, snapshotSequence?)`
* `historyEntityEvents(merchantId, projection: INTEGRATION, deliveryId,
  afterCursor, limit, snapshotSequence)`
* `historyDeliveryStates(merchantId, deliveryIds, snapshotSequence)`

Pages contain `installationId`, decimal `snapshotSequence`, `entries`,
`nextCursor`, `exhausted`. Successful reads certify complete journal/index coverage
at H. `nextCursor` is opaque, publication-ordered, reusable after exhaustion at a
later H. Entries include `eventId`, `deliveryId`, `kind`, `action`, `publication`,
`archiveSequence`, `installationId`, `routeId`, `payload.before/after`.

State contains `deliveryId`, explicit `status`, `outcomeReconciliationId`,
`fulfilledByCourierId`, `execution`, `archiveSequence`, `installationId`.
Missing identity at H is an error, never `PENDING` or `MISSING`.

Eligible `ROUTE_STARTED` / `ROUTE_COMPLETED` entries additionally require:

```json
{
  "conventional": {
    "executionId": "immutable-execution-identity",
    "occurredAt": "2026-10-01T14:35:00-03:00",
    "courierId": "courier-uuid-required-for-dispatch"
  }
}
```

These facts must come from that historical transaction's valid execution, including
post-reopen executions, rather than current/old route membership. `occurredAt`
includes the merchant offset for Farmax TIME fields. It is the recorded physical
fact, never administrative/publication time. The initial server implementation
omits this extension: the adapter deliberately blocks those effects until supplied.

## Farmax effect recovery

Provision `docs/farmax-recovery-receipts.sql` through the deployment process.
The connector inserts a stable effect key + canonical payload hash in the **same
Firebird transaction** as ENTREGAS/VENDAS writes. On uncertain completion the
same key is retried and its receipt verified before any new write. A mismatched
payload, missing sale, missing driver mapping or missing receipt schema blocks.
Local pending/inflight rows survive restart; confirmed effects are never resent.
Execution effects are ordered by archive frontier and publication.

Administrative reconciliation, reopening, revision, or declared courier attribution
produce no commercial effect. New conventional execution remains eligible even
when its delivery is locally archived or its history includes reconciliation.

## Homologation blockers

* Server extension and full API end-to-end interoperability.
* Existing tenant/branch mappings, archived identity retention and reviewed execution
  baseline/legacy effects. Old deletions cannot be magically recovered locally.
* Firebird receipt DDL, transaction isolation, rowcount semantics, multiple VENDAS
  rows, uncertain commit/restart and concurrent duplicate receipt behavior.
* Deployment principal authorization/inventory and minimum contract floor.
* Existing legacy import endpoint compatibility with the target server.

Tests must not point at a real ERP. Run `pytest tests/unit
tests/integration/test_persistence_integration.py`; real-repository integration
tests are intentionally outside this isolated command.
