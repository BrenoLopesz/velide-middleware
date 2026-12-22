# Farmax: qualify an ADD before the first POST

## Rollout

Use an isolated restore, synthetic customers, and a test endpoint first. Stop both
profiles and back up **both** journals, the common owner database and their bound
configuration together. The journal migrates from 9 to 10 and the owner database
from 1 to 2. Older binaries reject these versions. Do not mix versions, reset
counters, edit owner rows or restore just one file. After any possible transmission,
reconcile server history before rolling back a snapshot.

Start the rehearsal with the following additions to the existing `farmax` section:

```yaml
farmax:
  dispatch_mode: observe
  dispatch_diagnostics: true
  allow_presale_dispatch: false
  future_wait_seconds: 0
```

`observe` records the proposed ADD decision and parks the receipt as `OBSERVED`
without sending it. It is **not** a read-only switch for the whole application:
normal login, reads, existing jobs, cancellations and route projections still run.
Switching to `enforce` does not release observed receipts. Use fresh synthetic
references when testing enforcement. Without explicit configuration the mode is
`enforce`, diagnostics are off, pre-sales wait and any future receipt requires
review. Set the mode explicitly before launching the candidate.

Confirm the physical database and timezone at each counter and checkout. Measure
their clocks against Firebird and the API; compare instants with offsets, including
midnight. Obtain approval for early dispatch and a maximum short wait (integer
seconds, 0–3600) before enabling either. `allow_presale_dispatch` permits open
eligible items, including an unfinished transition; it never confirms checkout.
The clock wait retains the original instant and requires another full preflight.
No global clock adjustment is applied.

## What the journal means

* Each profile is bound to the configured source, branch and endpoint. A new
  dispatch requires verified capture triggers, one numbered `INSERT` with a
  valid ID/time and no numbered `DELETE` for that sale. IDs are neither commit
  order nor a global lifetime key.
  A missing log, truncated history, unverified earlier receipt or a reused number
  cannot authorize a new remote identity. Verify log retention independently:
  an erased history or a replaced database at the same path cannot be inferred
  reliably from the current snapshot.
* The owner's first payload and frozen variables are retained. Only the historical
  `source_context.presale_observed` marker can differ on the same qualified episode.
  The item identity includes product **and** `ORDEM`, including negative positions.
  `Owners.presale_observed` and `SyncOrders.presale_observed` accumulate evidence.
  Migration backfills explicit markers without assigning an episode to old rows.
  `ReceiptConflicts` retains scanner observations, versions, fields and UTC times;
  do not export these payloads to general logs.
* `RESERVED` is local work. `STAGED` is a durable handoff to the optional scoped
  import worker. `TRANSMITTING` is the committed permission immediately before
  the HTTP call, **not** a server receipt. `CONFIRMED` may mean a job rather than
  a delivery. Check `job_id`, `external_id`, import result and remote state
  separately. `attempts` is a local fencing counter, not a count of POSTs.
* A read-only snapshot checks the unique local header, all sale items, customer,
  episode, sale and delivery dates, sale time, destination and current eligibility.
  `S` requires empty departure and arrival clocks. `ACTIVE` alone is insufficient.
  Header street, neighbourhood and reference must match every `TEMP*` copy.
  Missing comparison columns require review. Preserve apartment, block, lot,
  unit and all numbers. Qualify geocoding changes using verified synthetic
  destinations; compare original, neighbourhood, separated complement and both.
  Classify ambiguous, technical and no-match responses separately.
* `WAIT_CHECKOUT`, `WAIT_CLOCK` and `WAIT_READ` are rechecked. A snapshot older
  than five seconds at the final check is discarded. `HISTORY` records a reported
  departure/return without manufacturing a delivery, completion or cancellation.
  A late first read can have a resolved `SyncSource` and a decision without an
  order or owner. Reopening the header does not reauthorize it.
* `REVIEW`, `REFUSED` and `RECONCILE` require attention. Use the existing address
  workflow only for a definite refusal. It keeps the original request and the
  correction separately. An old frozen request or interrupted reservation has
  no automatic replay permission. No migration clears a prior source conflict.
* Between snapshot, commit and HTTP a change is still possible. No Firebird or
  journal transaction spans HTTP. Retain uncertain results on the original
  connection. Native state reads and the changes feed can recover the same job
  or link. For an unlinked local receipt, the connection, reference, nested
  source context, address and original instant must agree before attaching
  the recovered identity. A negative read is not retry permission. For legacy, request a
  store-scoped lookup including deleted/cancelled records using the frozen key.
  Absence from the board and a client idempotency key are insufficient.

`--inspect-farmax` includes the latest three local decisions per profile, even
for late discoveries with no order. To inspect a consistent offline copy:

```sql
SELECT internal_id, decision, observed_at
FROM SyncFarmaxDecisions ORDER BY sequence DESC LIMIT 100;
SELECT internal_id, submission, dispatch_state, dispatch_started_at, attempts,
       job_id IS NOT NULL AS has_job, external_id IS NOT NULL AS linked,
       source_review IS NOT NULL AS review
FROM SyncOrders WHERE dispatch_state IS NOT NULL;
SELECT internal_id, operation, suspended, attempts
FROM SyncEffects WHERE state='PENDING' AND suspended IS NOT NULL;
```

An old legacy departure against `V` waits for a different remote target. Missing
courier links wait for mapping notification or startup verification. Reconcile
a deleted header with a conflicting sale date before linking a courier. Never
recreate it or undo cash movements. The [native projection](FARMAX_UNDO_REDO.md)
still requires a qualifying route action and item version/receipt for a reversal.
Route completion is not evidence of financial settlement. Require a store check
that cash, change and payment verification remain available before promotion.

## Measurement and acceptance

With diagnostics enabled, correlate `sync utc=...` lines by profile, cycle,
task, sale and reservation. `ms` uses a monotonic clock. `journal.queue` depth
counts outstanding work units including pending callbacks. A progress unit
can include up to 16 adjacent snapshots; callbacks run in order after commit.
`journal.lock`, `sqlite.begin`, `sqlite.commit`, `farmax.select`, `farmax.preflight`,
`http.*`, `callback.*` and `dispatch.presentation` distinguish queueing, local
work, network and presentation. `sqlite.commit` includes the transaction body
and close. `farmax.select` measures the grouped item/header queries through row
collection. Join poll and journal IDs at acceptance, then use profile, sale,
attempt and UTC across the dispatcher. Those IDs are process-local. The native
and legacy mutation workers record HTTP Core events; the optional scoped job
poller is a separate path. Header handoff is a client-side boundary, not proof
of a first byte arriving at the server. `dispatch.presentation` marks the
failure notification, not a physical screen repaint. A watchdog expiration
spans several stages; it is not a two-minute SQL measurement.

Run `python -B tests/bench_farmax_queue.py [checkout]` against the baseline and
candidate for 159/3 and 159/159 two-item bursts. Compare repeated 60-second
windows on equivalent hardware, with one and two readers, delayed callbacks,
slow HTTP and an interrupted receipt handoff. Verify that callbacks drain,
transitions survive restart, valid sales proceed once, and held/history sales
never create a route. Before production promotion verify the deployed server
revision, history and lost-response behavior, reconcile outstanding cases with
the store and agree on reopening policy. Do not use production destinations
or replay historical orders to exercise the candidate.
