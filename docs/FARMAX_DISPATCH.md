# Farmax dispatch and recovery

An active set of sale items can belong to a delivery that already left the
store. The sending worker therefore checks the current delivery as well as the
sale before an ADD. No new configuration is required.

## What stays eligible

* A pending delivery has one local `ENTREGAS` header in `S`, with no departure
  or arrival time. The existing item checks apply. Eligible `P` and `E`
  pre-sales can be sent and leave before checkout. The [cashier checks for
  completion](AUTOMATIC_ROLLOUT.md#pré-venda-em-aberto-no-farmax) still apply,
  including during a transition through `S/N`.
* Use the [existing destination hierarchy](FARMAX_DESTINATION.md): a nonblank
  `ENTREGAS.ENDERECO` wins, otherwise use `VENDAS.TEMPENDERECO`. The header
  supplies the neighbourhood and the items supply the reference. An address
  correction after a definite refusal keeps the original and corrected requests
  separately. An edit alone does not replace a frozen request.
* Keep the original creation instant and configured timezone. A sale clock
  change alone does not disqualify a dispatch. No offset or future-time cutoff
  is applied. Cancellation still uses its own sale-lifetime checks.

## Reading the journal

The owner keeps the first receipt. During duplicate intake, only the nested
`source_context.presale_observed` flag can differ on an otherwise matching,
identified Farmax sale. Pre-sale evidence accumulates separately. Compare
product **and** `ORDEM`, including negative positions. A missing optional
creation log is different from a verified deletion, recreation or conflicting
creation. Log IDs do not establish commit order.

The sending worker reads a fresh Firebird snapshot after waiting in the worker
pool. It closes that transaction, checks the current local reservation, owner,
request, session, cancellation, mapping and review state, and commits permission
before HTTP. Neither database stays locked over the network. A change can still
occur between the last check and the POST.

| State | Meaning |
| --- | --- |
| `RESERVED`, `STAGED` | Local work or an atomic handoff to the scoped import worker. An interrupted reservation alone does not establish transmission. |
| `WAIT_READ` | No ADD authorized. Check `dispatch_reason`. The worker rereads the source with backoff without spending an HTTP attempt. |
| `HISTORY` | An unsent delivery already departed (`R`) or returned (`V`). A late discovery can have a resolved source and a review without a queued order. Only a fresh pending scan and successful preflight can qualify a never-sent sale again. |
| `TRANSMITTING` | Permission committed before the call. This is not a server receipt. `attempts` fences local work; it is not a POST count. |
| `NOT_SENT`, `REPLAY` | Connection failure before transmission, or retry of the frozen command. Inspect `submission`, `retry_at` and the earlier decisions. |
| `CONFIRMED` | A remote result was recorded. Check `job_id`, `external_id` and the remote status separately. An accepted job need not have a delivery yet. |
| `REFUSED`, `CORRECTION` | Check the refusal. For a definite address rejection, use **Pendências** on the owning connection. |
| `RECONCILE` | A prior transmission cannot be ruled out. Consult history on the original connection before any further action. |

Native recovery uses the scoped state and change feed. A matching job or link
supersedes a scheduled retry. Native cancellation retains its request identity.
The [scoped import worker](operation-reconciliation.md#modern-asynchronous-import)
resumes the same frozen command or polls its accepted job. For an uncertain
unscoped legacy ADD, check store-scoped history, including cancelled and deleted
deliveries. Absence from the active list and a client key do not prove that
another ADD is safe.

A conflict affects its sale. The owner acknowledges the exact receipt revision
after the local commit. A storage failure stops dispatch. `ReceiptConflicts`
contains private source data; keep it out of general logs. `--inspect-farmax`
shows the latest three decisions per profile, including late discoveries.

A legacy departure against a recorded return waits for a new target, a pending
source change, manual retry or a delayed recheck. A missing courier link wakes
after mapping or startup verification. A deleted header with contradictory sale
identity requires review. The [native route and undo rules](FARMAX_UNDO_REDO.md)
still require the appropriate route action and item evidence. Logistics
completion does not establish financial settlement.

## Local review and recovery

See [Pendências do Farmax](ADDRESS_CASES.md) for operator instructions. SQLite
v13 adds `SyncFarmaxReviews`, `SyncFarmaxScans` and a `farmax_reverify`
flag on the local order. Migration coalesces existing `HISTORY` decisions
and recovers confirmed, unlinked
`OUT_OF_DELIVERY_AREA` job failures from the local receipts. An unknown owner
is shown under the selected intake connection without assigning the sale.
Review and reopen only affect the local notice. An accepted job, a manual
delivery and a verified source link have different permissions.

The dashboard checks SQLite every 15 seconds and groups new actionable notices
for three seconds. A successful intake cycle records a checkpoint; a gap over
120 seconds is visible separately from any individual sale. A checkpoint says
nothing about remote acceptance or the success of every item read. Notifications
are best effort. A recorded tray request does not establish that Windows showed it.

`HEADER`, `ITEMS`, `DETAILS` and `CLOCKS` defer the affected projection with
bounded backoff. Changed, complete active evidence can wake it sooner. A
restored header is compared with the last retained delivery date. An absent
header cannot replace that date. The verification requirement survives restart
and a change of route until a locked projection verifies the sale. Header
absence and pending checkout observed by the writer are recorded before a
new route can supersede the worker callback. Cancellation still requires
independent correlation of the complete sale, including its clock and address.

After a successful native scan, at most one old writer hold is considered
outside the serial journal worker. It yields to eligible live changes; a failed
check waits at least a minute within that run. Only the old missing-header, item-detail
and address-mismatch observations qualify. The superseded projection, receipt,
mapping, owner, episode and current sale are verified. A change of generation,
remote revision, hold, cancellation or pending invalidation prevents release.
`SOURCE_REVERIFIED` queues a new scoped read through `SyncDirtyOrders`.
An earlier poll cannot satisfy it. The old effect remains superseded.
Intake conflicts, identity conflicts, commercial protection failures and
unresolved ownership stay blocked.

## Upgrade and diagnostics

Stop both profiles and back up both journals, the shared ownership database
and their bound configuration together. The journal upgrades through v13;
the ownership database remains at v2. The upgrade retains existing review holds.
Rehearse with an isolated restore and synthetic orders. For rollback, reconcile
possible transmissions first and restore the matched pre-upgrade set offline.

`farmax.dispatch_diagnostics: true` enables timing logs (off by default).
Correlate `sync utc=...` lines by profile, cycle, task, sale and attempt.
Durations use a monotonic clock. `journal.queue` counts outstanding work units,
including callbacks. A unit can contain up to 16 adjacent progress observations.
`journal.lock`, `sqlite.begin`, `sqlite.commit`, `farmax.select`,
`farmax.preflight`, `http.*`, `callback.*` and `dispatch.presentation` separate
queueing, database work, transport and notification. `sqlite.commit` includes
the transaction body and close. HTTP header handoff is a client-side event.

`Farmax committed` lines are published after the local SQLite commit. Match
`connection`, `ref` and `seq` to distinguish profiles and repeated observations.
`TRANSMITTING` permits a request. `JOB` acknowledges processing, `JOB_FAILED`
records rejection, `LINK` confirms a delivery association. `PROJECTION` reports
the verified Farmax outcome for a generation. `age_ms` is local elapsed wall
time since queuing (including any disconnection or wait); UTC is the time
the event was recorded in SQLite. Neither clock measures server processing.
`BLOCKED` records a new blocker. A crash after commit can omit a log line;
the journal remains authoritative. Treat local timing files as sensitive.

`effect.selected` reports age since the last scheduled eligibility boundary,
with audits distinguished. `effect.lock`, `effect.source`, `farmax.guard`,
`effect.erp_verified`, `effect.ack_callback` and `effect.published` separate
worker wait, validation, guard reads, ERP transaction, local ACK and Qt signal.
The final signal does not measure screen rendering.

The Firebird writer checks installed receipt metadata and trigger source on
each projection. Bounded `UNION ALL` reads preserve each table's typed row
multiset, including NULLs and duplicates, before and after a save. Wide or
unrecognized layouts retain individual reads. Fewer client requests do not
eliminate scans of unindexed tables. No vendor DDL or extra writer is required.

Run `python -B tests/bench_farmax_queue.py [checkout]` to compare synthetic
two-item progress bursts. It measures time to a subsequent `source_state`
callback on each profile, not end-to-end store latency or watchdog duration.
