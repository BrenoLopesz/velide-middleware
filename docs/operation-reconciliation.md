# Operational reconciliation v1 — integration recovery

## Deployment status

Implementation and isolated tests are not production homologation. Do not register
this deployment as a verified `operational-reconciliation-v1` consumer until the
server contract below, existing-identity coverage and Firebird receipt transaction
have been verified. Unknown consumers and old automations remain gate blockers.

Configure `reconciliation.merchant_id`, `reconciliation.branch_id` and the IANA
`reconciliation.merchant_timezone` (e.g. `America/Sao_Paulo`) explicitly.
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

Existing mappings have **no implied baseline**. Use the evidence-driven upgrade
CLI below. New imports created by this consumer start with proven no-effects-sent
coverage. A terminal snapshot alone never establishes an ERP receipt.

## Modern asynchronous import

Recovery-enabled clients use `importDelivery(input: ImportDeliveryInput!)`, then
`getJobStatus(jobId: ID!)`. They send the bound `X-Merchant-ID` and authenticated
Authorization headers. SQLite freezes the exact input and a
merchant/source/branch/order-scoped key **before** sending. Lost acceptance replies
repeat that command; accepted jobs are polled by the periodic recovery worker
across restarts. `PENDING`/`PROCESSING` are pending import, not delivery failure.
`FAILED` retains its identity/error without silently creating another job.
`COMPLETED` atomically persists the response, mapping and initial execution
checkpoint; it never emits ERP fulfillment.

The adapter validates job/tenant/key/original receipt identity. Naive ERP timestamps
require the configured merchant timezone; ambiguous/nonexistent local times fail
closed. Retries reuse the original address and receipt instant even if ERP data
changes. Existing mappings prohibit new imports. Legacy receipts cannot bypass
upgrade by returning an acknowledgement with an unreviewed missing mapping.

## Legacy upgrade CLI

Run with the integration stopped and its exact tenant/source/branch binding:

```powershell
$env:PYTHONPATH = "src"
python -m reconciliation_upgrade plan --db tracking.db --merchant MERCHANT_UUID --source Farmax --branch BRANCH --migration-id reviewed-upgrade-1 --backup tracking.before-upgrade.db --output upgrade.json
```

Optionally add `--server https://server/graphql` to obtain the installation and
observed transaction frontier. `VELIDE_TOKEN` must contain the full Authorization
header value, e.g. `Bearer ...`; `--token-env NAME` selects another environment
variable. Credentials are not included in the manifest.

The plan inventories **all active and archived mappings**, legacy commands and
legacy completed receipts. It intentionally leaves coverage/evidence unresolved.
Review the external evidence and fill:

* `installationId`: the verified archive installation.
* Per mapping, `NO_PRIOR_EFFECTS` with null `baselineSequence`, or
  `COMPLETE_THROUGH_BASELINE` with an explicit complete transaction frontier B.
  The latter attests complete accounting of earlier effects, including every
  unresolved obligation supplied in `legacyEvents`.
* `evidence`: `{reviewer, reviewedAt, reference, sha256}`. `reviewedAt` includes
  an offset; `sha256` is the lowercase SHA-256 of the reviewed source artifact.
  The manifest stores an attestation/reference, not an automatic claim that the
  external artifact proves commercial completion.
* `legacyEvents`: normalized canonical events with immutable `eventId`,
  `sourceKind`, `deliveryId`, `publication`, `archiveSequence`, `origin`,
  `action`, `before`, `after`, `routeId`, `executionId`, `effectOrder`, `effects`.
  Each effect has `type` (`START_ROUTE`/`COMPLETE_DELIVERY`), recorded `occurredAt`
  including merchant offset, and `courierId` (required for dispatch).
  Each item wraps `{event, disposition, evidence}`. `CONFIRMED` preserves the
  receipt, `PENDING` retains the obligation, `UNCERTAIN` requires verified ERP
  receipt evidence before confirmation and is never blindly resent.
* `restoredMappings`: optional rows in the same format as `mappings`, for identities
  recovered from reviewed external records after old pruning. Both identity
  uniqueness and server-side authoritative history are checked.
* Each legacy import resolves as `LINK_EXISTING` (reviewed existing/restored mapping
  plus `{id, createdAt}` response), `RESUME_JOB` (exact `input` and `jobId`, verified
  against the server), or `KNOWN_NOT_ACCEPTED` (reviewed proof permitting the
  specified modern input/key to be sent). Completed resumed legacy jobs require
  reviewed mapping coverage too. Pending, processing and failed jobs retain their
  state. Existing modern intents/jobs are preserved automatically.

Then apply:

```powershell
python -m reconciliation_upgrade apply --db tracking.db --merchant MERCHANT_UUID --source Farmax --branch BRANCH --server https://server/graphql --manifest upgrade.json
```

The CLI shares the recovery file lock. It validates every mapping at one H,
baseline-qualified server coverage, pages and import identities before committing
one SQLite transaction. It rechecks the inventory and existing recovery state
atomically, preserves confirmed effects and original import commands/receipts in
an audit table, and advances execution checkpoints only with their recovered
obligations. The administrative checkpoint remains independent. Reapplying the
same migration/hash is a no-op; changed input with the same migration ID is rejected.
Failures roll back the whole upgrade. Schema migration also preserves old mapping
rows and rolls back safely on unsupported legacy columns.

If an old writer left an uncertain ERP result without a receipt, investigate it.
A subsequent uniquely named reviewed manifest can mark the same canonical event
`CONFIRMED`, or `PENDING` only with proof it was not applied. Missing evidence is
not permission to repeat a write.

## Expected server API

Queries return `HistoryExecutionRead { success error data }`; `data` is JSON:

* `reconciliationChanges(merchantId, afterCursor, limit, snapshotSequence?)`
* `historyEntityEvents(merchantId, projection: INTEGRATION, deliveryId,
  afterCursor, limit, snapshotSequence, baselineSnapshotSequence?)`
* `historyDeliveryStates(merchantId, deliveryIds, snapshotSequence,
  baselineSnapshotSequence?)`

Pages contain `installationId`, decimal `snapshotSequence`, `entries`,
`nextCursor`, `exhausted`, `executionCoverageComplete: true`. Successful reads certify complete journal/index coverage
at H. `nextCursor` is opaque, publication-ordered, reusable after exhaustion at a
later H. Entries include `eventId`, `deliveryId`, `kind`, `action`, `publication`,
`archiveSequence`, `installationId`, `routeId`, `payload.before/after`.

State contains `deliveryId`, explicit `status`, `outcomeReconciliationId`,
`fulfilledByCourierId`, `execution`, `archiveSequence`, `installationId`.
Missing identity at H is an error, never `PENDING` or `MISSING`.
State also certifies `executionCoverageComplete`. Old conventional terminal
states without reconstructible execution may be qualified only by the reviewed B:
`executionCoveredByBaseline: true`, matching `baselineSnapshotSequence`, and
`lastChangedSequence <= B <= H`. A later unproven state remains blocked.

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
fact, never administrative/publication time. The production projection supplies
this extension and freezes the event-time timezone even after merchant settings
change; interoperability is covered by the isolated cross-repository runner.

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

## Verification and remaining deployment gates

Isolated middleware suite: **191 passed** (all unit tests plus temporary-SQLite
persistence integration). Coverage includes lost acceptance responses, job
restart/statuses, immutable identities, timezone handling, old SQLite schemas,
upgrade rollback/restart, restored mappings, confirmed/pending/uncertain effects
and legacy import resolution. Farmax tests use an isolated SQL engine, never ERP.

The matching server/workers worktree supplies `workers/tests/interop/run.py`.
It runs the actual Python clients against production GraphQL SDL/scalars/resolvers,
history publication/import services and disposable PGlite migrations over a JSON
stdio transport. **6 protocol scenarios passed**, including the normative offline
reconcile/reopen/dispatch/completion cycle and upgrade at B with catch-up to H.
Authenticated principals are local fixtures; broker/geocoder boundaries are doubles.

Final companion workers validation in the primary worktree:
`uv run --locked --no-sync mypy .` from `workers/src` passed **151 source files**;
`uv run --locked --no-sync pytest --junitxml=test-results.xml --durations=10`
from `workers` passed **2,793 tests**, with **16 opt-in routing/GPS integration
tests skipped** (510.65s). Primary worker changes are handed off uncommitted.

```powershell
python -m pytest tests/unit tests/integration/test_persistence_integration.py -q
python ../velide-reconciliation/workers/tests/interop/run.py --middleware .
```

Remaining deployment gates:

* Actual tenant/branch inventory and reviewed evidence for existing identities and
  effects. The tooling supports restoration; the original evidence must exist.
* Firebird receipt DDL, transaction isolation, rowcount semantics, multiple VENDAS
  rows, uncertain commit/restart and concurrent duplicate receipt behavior.
* Deployment principal authorization/inventory and minimum contract floor.

Production flags remain off. Real-repository ERP tests are outside the isolated
command above.
