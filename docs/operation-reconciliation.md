# Operational reconciliation v1 — integration recovery

## Deployment status

Implementation and isolated tests are not production homologation. Do not register
this deployment as a verified `operational-reconciliation-v1` consumer until the
server contract below, existing-identity coverage and Firebird receipt transaction
have been verified. Unknown consumers and old automations remain gate blockers.

Configure `reconciliation.merchant_id`, `reconciliation.branch_id` and the IANA
`reconciliation.merchant_timezone` (e.g. `America/Sao_Paulo`) explicitly.
These settings select joint history recovery on a non-native profile. An
unscoped legacy profile uses its existing snapshot and WebSocket protocol;
`api.native` profiles use the native change feed and reversible projection.
For joint recovery the intake journal hands each new order to the import
outbox atomically. A previously frozen legacy request requires review rather
than a second submission under a different key. Pending or uncertain ERP
receipts block profile cutover until resolved.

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

If one delivery has no reviewed checkpoint, is explicitly unavailable at H, or
has an explicit single-delivery execution refusal, recovery reports its sale
and Velide reference for review. It discards that read's partial pages and
continues with other mappings at the same H. Already committed obligations
remain eligible for receipt-backed dispatch. The worker reports an incomplete
run and retries from the previous administrative cursor until every mapping
has coverage. Installation or snapshot changes, missing page coverage, index
gaps, transport errors and unrecognized refusals stop the run immediately.

Existing mappings have **no implied baseline**. Use the evidence-driven upgrade
CLI below. New imports created by this consumer start with proven no-effects-sent
coverage. A terminal snapshot alone never establishes an ERP receipt.

A non-null `deletedAt` in the scoped projection archives the mapping as
`REMOVIDA` (dashboard: **Removida**), independently of the underlying lifecycle.
It leaves the order out of active polling and keeps the identity, checkpoints,
events and commercial obligations. Deletion produces no ERP command. A newer
authoritative snapshot with explicit `deletedAt: null` can restore the same
order to pending. A real `CANCELLED` outcome is shown as **Cancelado**.
The mapping schema upgrade also repairs already saved deletions before the
first offline dashboard load.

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

The combined effect ledger must be safely ordered per normalized ERP order, across
executions. A pending older write before a confirmed/uncertain later effect, tied
positions, or incomparable installations blocks the whole manifest. Reviewed
nonapplication can clear uncertainty, but cannot downgrade a confirmed receipt.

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

The scoped desktop recovery worker reads up to ten mappings per group. State
requests share a reviewed baseline; different baselines within a group require
separate requests. One GraphQL query uses up to ten aliases of
`historyEntityEvents` for the first execution pages. Continuations use that
delivery's cursor and the same snapshot. Allow these query sizes when qualifying
the configured endpoint. A grouped `Authoritative conventional execution
unavailable` refusal triggers individual state reads for that group at the
same H and reviewed baseline. A delivery-specific refusal on one execution
alias leaves the other validated aliases eligible to commit. Missing aliases,
unknown errors and shared coverage failures still stop the run.

The worker reuses a SQLite connection, with a separate transaction for each
delivery's events, projection, effect outbox and execution cursor. It releases
the transaction before fetching further pages. The administrative checkpoint
advances after every mapping has been processed and the mapping set is rechecked.
The unscoped board reader and offline migration remain separate paths.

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
    "startedAt": "2026-10-01T13:00:00-03:00",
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

### Effective execution, undo and redo

Pause writers before the upgrade. Deploy the compatible history API first.
Check a disposable start → undo → redo and a reopening at one installation.
For each step verify both the effective event page and pinned state, including
the original `startedAt` on completions. The native reader uses the separate
`logisticsRevision` field; its presence alone cannot qualify this profile.

An undone gesture can disappear from effective history. Redo can restore an
event behind an exhausted cursor. The optional state field `logisticsCorrection`
identifies the latest affecting `sequence` (committed transaction frontier),
`direction` (`UNDO`, `REDO`, `ABORT`, `REOPEN`), `routeId`, `status` and
`current`. A correction supersedes obsolete work in the same SQLite transaction
as the execution checkpoint. `IntegrationSuperseded` retains the old key and
the correction without claiming an ERP acknowledgment. Only a current
correction can enqueue the target. A subsequent genuine trip takes precedence.

For a previously applied or uncertain departure, undo returns the delivery to
waiting. A departure undone before it was sent creates no obsolete departure.
Reopening explicitly requests waiting logistics. A corrected trip uses only
the recorded execution identity, courier and physical clocks. The effect key
includes the installation, scope, mapping, correction frontier and operation.
Retries keep the same key. A later manual edit cannot authorize a repeat.

### Review a checkpoint saved by an older reader

1. Stop the desktop and all retries. Back up SQLite, the receipt ledger,
   mappings, import receipts, reviewed baselines and cursor evidence. Include
   archived deliveries. Flag windows crossing a publication digit boundary
   (for example, 99/100), uncertain logs, and corrections at or before the
   stored `IntegrationProjection.frontier`. Never reset the database or use
   that frontier as proof of successful application.
2. Compare both feeds read-only from the last independently verified boundary
   through a fixed H. Verify the installation, archived event identities,
   effective route at H and local obligations. Include `VELIDE_EFFECT_RECEIPTS`,
   `VELIDE_PROJECTION_APPLY`, item versions and current delivery fields. An
   old completion receipt may name a requested arrival that was never written.
   Preserve original payloads, keys and hashes. Hold uncertain or missing
   effects for reviewed repair; do not resend an entire page to the ERP.
3. An unrecorded current correction behind a saved projection blocks that
   delivery's checkpoint and any old pending writes (`CORRECTION_REVIEW`).
   Use the upgrade CLI above with a new migration ID. Retain existing baseline
   evidence. Add `correctionReview` only to the affected mapping, using the
   **exact current correction sequence** and independent review evidence:

   ```json
   {
     "sequence": "107",
     "disposition": "PRESERVE",
     "evidence": {
       "reviewer": "reviewer-id",
       "reviewedAt": "2026-10-01T17:00:00-03:00",
       "reference": "reviewed-export",
       "sha256": "<64 lowercase hexadecimal digits from the reviewed export>"
     }
   }
   ```

   `PRESERVE` records that no write is due, for example after a verified
   application followed by a manual edit. `APPLY` authorizes the one proven
   outstanding target. Neither permits an invented physical time. The CLI
   rejects a changed correction or unreviewed evidence and records the
   manifest in `IntegrationUpgrade`. Do not use this decision to resolve
   unrelated missing history or unexplained payment differences.
4. Verify the outbox and mapping on a copy, qualify the actual installation's
   triggers, then resume. Confirm the expected receipts and repeat the
   read to check that the same action produces no additional ERP update.

## Farmax effect recovery

For Farmax, `reconciliation.branch_id` must identify the local numeric
`PARAMETROS.CD_FILIAL`. Before enabling this optional writer, check each
non-native profile for the merchant/branch pair. If an older writer ran,
pause it (including queued retries) and compare past completion receipts
against cashier records. Never reconstruct checkout or payment from a route time.

Only logistics fields are projected. The locked delivery, branch, customer
and sale items must match the retained intake identity. Reviewed mappings
predating the intake journal pin their first qualified source snapshot.
A mapped departure may precede checkout. A return uses the verified `startedAt`
and mapped courier when supplied. Historical effects without `startedAt` require
an existing confirmed Farmax departure. A return waits for concluded active
items (including during partial conversion); it never
sets `CONCLUIDO` or `HORAFINAL`. The failed transaction leaves no success
receipt. Later work on that sale waits, while other sales can proceed.

Provision `docs/farmax-recovery-receipts.sql` through the deployment process.
For scoped departures, corrections and full recorded returns the writer also
checks or installs the [projection ledger and item version trigger](FARMAX_UNDO_REDO.md#transactional-erp-receipts-and-owned-item-restoration).
The status reversal requires exclusive item provenance. Check permissions and
vendor trigger compatibility before enabling writes.
The connector inserts a stable effect key + canonical payload hash in the **same
Firebird transaction** as ENTREGAS/VENDAS writes. On uncertain completion the
same key is retried and its receipt verified before any new write. A mismatched
payload, missing sale, missing driver mapping or missing receipt schema blocks.
An existing matching receipt is verified before consulting current courier mappings:
removal of a courier mapping after an uncertain commit does not prevent confirmation.
Older completion receipts can contain the requested payload hash even when
Farmax kept a different manual arrival. Verification also reads the delivery
and compares the actual return and any supplied start. A discrepancy blocks
confirmation and replay. Check both the recorded route and the current sale,
including subsequent trips and manual edits. Retain the receipt, resolve
uncertainty with reviewed evidence, and use a fresh verified action for any
correction. Check previously confirmed obligations separately during upgrade.
Local pending/inflight rows survive restart; confirmed effects are never resent.
Execution effects are ordered by archive frontier and publication. The complete
ledger, including confirmed and inflight effects, prevents an old dispatch from
overwriting a later completion. Already-installed unsafe obligations remain pending
unless matching receipts verify execution without repeating business writes.
Already committed obligations are dispatched even if authentication/history recovery
fails. ERP failure still permits authoritative history/projection catch-up; neither
partial success alone is reported as a completely synchronized consumer.
The scheduler starts before login once the Qt event loop runs. Initial cache
hydration still occurs on dashboard entry; shutdown cancels queued recovery runs.

### Scoped dashboard and cashier waits

`DeliveryMapping.status` records the Velide lifecycle. `IntegrationEffect`
records the separate ERP acknowledgment. `IntegrationEffectWait` stores the
reason, kind and first local wait time (Unix seconds) for each deferred effect,
outside its immutable receipt payload. Retries can change the reason while
preserving elapsed time. `RecoveryStore.outstanding_sales()` exposes the first
outstanding operation per normalized sale in dispatch order.

The dashboard restores these rows even when Velide has already archived them.
**Aguardando caixa** changes to **Conferir pré-venda** at the configured
`farmax.checkout_warning_minutes` threshold. Hover for the sale, Velide outcome,
recorded time, wait reason and age in minutes. Other waits and uncertain writes
show **Farmax pendente**. The wait clears with local confirmation after the
Firebird transaction or receipt verification. A later checkout preserves the
original return time and the cashier's own closing time.

**Farmax: parcial** means the delivery fields were updated but some returned
items lacked exclusive integration ownership. The committed receipt records
this limitation. The dashboard keeps it visible across restart until the next
applied action, without retrying the reversal. **A conferir** also identifies
older effects held for correction review.

On a complete history read with outstanding sales the worker emits
`partial(read_count, pending_sales)` and the service emits `sync_partial`.
The footer displays the Velide read time and pending Farmax count.
`done`/`sync_finished` require full history coverage and no outstanding effects.
Read failures and hard write failures still emit `error`/`sync_error`; the
dashboard reloads committed rows in each case.

Administrative outcomes, revisions and credited couriers never supply physical
times. Reopening can clear delivery logistics. New conventional execution remains
eligible even when the identity is archived locally. No operation authorizes
commercial cancellation, pre-sale checkout or cashier transfer.

## Verification and remaining deployment gates

Run the Windows/Python 3.8 suite with locked dependencies and the disposable
Firebird 2.5 test client. The Firebird cases require explicit opt-in.
Coverage includes lost acceptance responses, job
restart/statuses, immutable identities, timezone handling, old SQLite schemas,
upgrade rollback/restart, restored mappings, confirmed/pending/uncertain effects
and legacy import resolution. Numeric legacy import aliases (`1` / `1.0`) resolve
to the same stored intent throughout upgrade and job recovery; unresolved aliases
cannot start another modern import, and ambiguous duplicate intents block review.
Original stored identities and audit records are retained.
Eighteen desktop-wiring regressions cover unauthenticated startup, retry/shutdown,
initial hydration, and alias-aware acknowledgements without rebinding identities.
The final stacked-PR review also reproduced and fixed two Qt entry-point failures:
ambiguous dashboard hydration is now contained with startup remaining retryable,
and rejected import acknowledgements validate persistence before linking the
WebSocket identity, reporting failure without escaping the Qt slot.

The Firebird tests create and drop **new disposable databases**, never open an ERP
database. They exercise the production receipt DDL and repository through
`sqlalchemy-firebird==2.1` / `fdb==2.0.4`: multiple VENDAS rows, real TIME values,
receipt/business-write/trigger rollback, concurrent first attempts racing on the
receipt PK, actual database commit followed by an injected lost response, and
SQLite-outbox restart after a committed dispatch whose courier mapping was removed.
They also reproduce and prevent legacy start-after-completion regression and
confirm old receipts without replaying their destructive business writes.
A counting trigger verifies retries do not repeat business writes.
Targeted mypy checks passed for the changed source modules; Ruff's Pyflakes
checks passed for the recovery changes and regression tests.

The matching server/workers worktree supplies `workers/tests/interop/run.py`.
It runs the actual Python clients against production GraphQL SDL/scalars/resolvers,
history publication/import services and disposable PGlite migrations over a JSON
stdio transport. Nine scenarios cover the native outcome read, the offline
reconcile/reopen/dispatch/completion cycle and upgrade at B with catch-up to H.
Two scenarios execute actual worker repositories against the server SQL database,
including terminal-failure redelivery after middleware stops polling.
Authenticated principals are local fixtures; broker/geocoder boundaries are doubles.

Companion stacked fixes are in
[server #278](https://github.com/BrenoLopesz/velide-server/pull/278) and
[middleware #8](https://github.com/BrenoLopesz/velide-middleware/pull/8).
Worker mypy passed **151 source files**. Server CI run `46753237780`, at `7703cd8`,
passed **2,798 worker tests**, with **16 opt-in routing/GPS tests skipped**.
The local full worker run had three timing failures also reproduced on untouched
PR277; see its review report for separate local/CI evidence.

```powershell
python -m pytest tests/unit tests/integration/test_persistence_integration.py -q
python ../velide-reconciliation-review/workers/tests/interop/run.py --middleware . --worker-python ../velide-reconciliation/workers/.venv/Scripts/python.exe
```

To include the disposable Firebird qualification suite on this Windows test host:

```powershell
$env:VELIDE_TEST_FIREBIRD_CLIENT = "C:/Program Files/Firebird/Firebird_2_5/bin/fbclient.dll"
.venv/Scripts/python.exe -m pytest -q --basetemp C:/Users/Breno/AppData/Local/Temp/opencode/middleware-review-firebird
```

The test server defaults to localhost and development SYSDBA authentication.
`VELIDE_TEST_FIREBIRD_HOST`, `VELIDE_TEST_FIREBIRD_USER`, and
`VELIDE_TEST_FIREBIRD_PASSWORD` override test-server connection settings. The server
must be able to create a database in the temporary directory. No existing database
path is accepted by the fixture.

Remaining deployment gates:

* Actual tenant/branch inventory and reviewed evidence for existing identities and
  effects. The tooling supports restoration; the original evidence must exist.
* Actual Farmax schema/triggers, deployment DDL permissions, server/driver versions
  and configured transaction isolation. Disposable Firebird 2.5 qualification does
  not certify a tenant ERP deployment or real network/power-loss behavior.
* Deployment principal authorization/inventory and minimum contract floor.

Production flags remain off.
