# Native Farmax undo/redo synchronization

Stack: Middleware PR #4 → this change; server PR #250 → companion
[PR #271](https://github.com/BrenoLopesz/velide-server/pull/271).
Deploy the companion server migration/API
before this Middleware version. Legacy transport retains its existing behavior.

## Authority and representation

After adoption, Velide owns delivery logistics. Middleware reconciles **current
state**, not an inverse command for each historical action:

| Current state | Projection |
|---|---|
| Pending, including undo-start/abort | `S`; clear courier/departure/arrival |
| In transit, including paused route/undo-complete/undo-abort | `R`; actual courier/start; clear arrival |
| Completed, including redo | `V`; actual courier/start/completion |
| Pending on hold | Waiting fields; explicit partial representation (Farmax cannot enforce hold) |
| Cancelled or soft deleted | Suppress effects/intake; retain identity; explicit unsupported native representation |
| Restored | Resume projection/tracking for the original identity |
| Missing/unresolved state | Invalidate effects and reconcile; never infer cancellation |

Direct and same-status transitions include `S → V`, `V → S` and corrections to
the courier, execution or times. Original timezone-aware instants are retained
locally; Firebird TIME stores installation-local clocks at 100µs precision.
Business dates and checkout timestamps are unchanged.

### A return is not ordinary drift

The web operator uses **Finalizar Rota** when the courier returns. If staff
already recorded a return in Farmax (`ENTREGAS.STATUS='V'`), merely reading
the same open route must not reopen it. The table shows **Retorno no Farmax**;
hover for both courier codes and local times. A subsequent Velide finish can
set the actual courier and return time. For example, keep a manual 13:20
arrival during polling, then apply 13:25 when the operator finishes the route.
An intentional undo can reopen the delivery, not the commercial sale.

- The journal compares consecutive targets for the same linked delivery:
  status, execution ID, remote courier and departure/finish instants. A feed
  notification, merchant revision, hold, local mapping change or 60-second
  audit alone does not authorize changing an existing return.
- With no prior trip, preserve a conflicting return. If the first finish
  after restart conflicts with an already returned sale and the previous
  session had not observed a return, preserve it too. The two changes cannot
  be ordered from their clock values. A pending or in-route Farmax delivery
  can still catch up directly to completed.
- A queued departure or finish can predate a cashier return. A missing link
  at scheduling time, a failed attempt (including waiting for checkout), or
  restarting before the write ends the permission to replace a conflicting
  return. Receiving the same trip again cannot renew it. The work still runs:
  open deliveries catch up, and a later change to the trip is a new action.
- A preserved difference is acknowledged as `RETURN_PRESERVED`, not a
  successful write or terminal match. It is visible without a retry loop,
  popup or cashier action. Recheck on the next audit or route change.
  When the header matches a previously synchronized completion, genuinely
  new item keys can still be synchronized; existing items are not reset.
- `V` is a logistics observation, not proof of payment or cashier transfer.
  Transfer availability after a synced return is tracked separately in #79.

Synchronization outcome is independent of delivery lifecycle. The UI retains
partial/unsupported rows; its tooltip shows authoritative state, hold, projection
outcome and reason. Current address edits are exposed by the server contract but
address mirroring is not enabled. No address is inferred from original import data.

## Transactional ERP receipts and owned item restoration

The native writer installs these integration-owned objects on first use:

- `VELIDE_PROJECTION_APPLY`, indexed by source scope/order: immutable application
  IDs, generation/revision/execution, before/after managed delivery fields,
  actual item deltas and resulting item write versions.
- `VELIDE_ITEM_GUARD`: versions for the exact item keys touched by Middleware.
- `VELIDE_ITEM_VERSION` on Firebird: after insert/update/delete, increments the
  version of matching watched keys, including same-value native writes.

DDL is individually committed/restartable, as required by Firebird metadata
dependencies. Existing object names/schema/trigger bodies are checked, never
silently replaced. The integration account needs the same installation DDL
capability used for existing capture objects, plus access to these objects.
An incompatible or disabled provenance trigger blocks item-bearing projection
with an explicit synchronization error rather than inventing ownership.

Receipts commit in the **same ERP transaction** as delivery/item writes. A crash
before local acknowledgement therefore cannot lose the original before-image.
Retries read current fields and retained receipts. No-op audits skip ERP updates
and do not append receipts. A new route action consumes its application ID
even if Farmax already matches. An invalidated but unacknowledged copy of the
same target reuses that ID, so losing the SQLite acknowledgement cannot let
the action overwrite a later manual return. Repaired drift receives a new
immutable receipt.

A delayed undo can still reverse an integration-owned completion. When an
actual Firebird header update to `V` advances this sale's `DELIVERYLOG`, the
same receipt records the resulting event ID. Recovery checks the previous
execution, the locked header, the latest sale event and the capture triggers
before using this evidence. A same-value header rewrite also changes the
event ID. Absent or incompatible capture, an older receipt without this
evidence, or a changed header leaves a conflicting return in Farmax.
The header receipt does not authorize a delayed clock correction to reset
an existing item that has since been edited in Farmax.

Forward completion changes eligible `S` items to `V`. Reverse projection changes
only exact owned items back to `S` when their current value **and write version**
still match the receipt. A later native `V → V` write consumes that ownership.
Pre-existing native returns and uncertain historical items remain unchanged and
produce a partial outcome. Intervening `C/D/I` and merchandise-return items are
never revived. Native triggers still run; in particular `VENDAS` updates can
clear `CHEQUE`. This is logistics compensation, not byte-for-byte transaction undo.

Cashier transfer, payment, stock, fiscal state, sale conclusion, terminal and
financial records are outside these writes. Missing/duplicate/source-incarnation
conflicts fail targeted identity checks. An all-cancelled/returned source cannot
be made eligible by reversing commercial records.

After source identity validation, a native projection with no eligible items
waits without changing delivery or sale fields. If the same correlated source
later becomes eligible, normal retry resumes projection. Unknown statuses and
identity/provenance conflicts still require review; existing source-review holds
are not cleared by an active snapshot or the retry button.

## Notification and recovery

`integrationOrderChanges` is a source-authorized cursor query and WebSocket
subscription. Each event contains an external order ID and minimum history
revision. Feed sequence and history revision are separate domains.

Middleware persists cursor and dirty work atomically. New notifications invalidate
old effects. Reads older than the dirty watermark or accepted state are rejected.
Each read carries its dirty invalidation identity; a notification received during
that read remains pending even when the history revision is unchanged. Unfenced
periodic reads defer notified identities to the feed worker.
Each order has one replaceable target; acknowledgements are generation-fenced.
Writes are serialized and check authority before/after source changes.

WebSockets accelerate a bounded worker: one replay page (100), one state batch
(100), or one resync inventory page per turn. Bursts coalesce; errors retain work
and use the reconciliation interval for retry. Reconnect resumes the durable
cursor. Initial/expired-cursor recovery persists the server's boundary and its
inventory cursor, includes terminal/retained identities, then replays changes
after the boundary. Known local identities absent from inventory remain dirty
until explicitly resolved. Each dirty batch reserves a durable 30-second retry
turn before its HTTP read, so unresolved, lagging, empty or failed reads cannot
starve later identities. New notifications make their order immediately eligible
while preserving a separate durable FIFO position. Served orders move to the
tail, so continuous notifications cannot monopolize the front of the queue.

The existing PR #4 reconciliation scheduler remains the periodic recovery path.
Acknowledged projections are eligible for managed-field audit after 60 seconds,
even without changed Velide facts. Relevant state reads wake the ERP writer
immediately. Network, server and ERP latency can exceed timer intervals.

If a server correction is still unknown when an older ERP transaction commits,
the next reconciliation compensates toward the latest state. No distributed
transaction or instantaneous cross-system visibility is claimed.

## Cancellation evidence

Source cancellation uses a durable request UUID tied to a correlated evidence
lifetime. Repeated identical evidence does not create a new cancellation after
Velide supersedes the old request. An observed active source followed by a new
cancellation starts another lifetime. Ancillary metadata and item churn within
an already cancelled lifetime cannot create a new intent. Queued callbacks carry
the original request/evidence identity and can only resume that committed intent.
Inventory recovery preserves the server request ID; unknown historical evidence
stays consumed until a complete active source snapshot establishes a new baseline.
Request receipts and current remote state are separate. Delayed mutation responses
cannot replace restored local state.
An acknowledged request reopens on its matching server `SUPERSEDED` receipt,
including the reserved `legacy` receipt. V5 also acknowledged remote-only
cancellation/deletion, which has no server request receipt. Those legacy rows
can recover from an active `NONE` state only when the feed claim proves the read
started after the ACK and its local generation has not changed. A higher history
revision alone does not prove restoration: the read can predate the cancellation
ACK. Contradictory active reads are rejected and their dirty work remains pending.
Schema-v5 native cancellation intent migrates with the server's reserved
`legacy` request ID, so startup retries also respect earlier supersession.

The companion server fences cancellation inside its business transaction and
retains `ACKNOWLEDGED`/`SUPERSEDED` receipts. A successful superseded receipt means
the request is resolved, not that the delivery is currently cancelled.

## Verification

New regression suites:

- `tests/integration/test_farmax_undo_redo.py`: committed forward/backward/skipped
  transitions, same-value native interference, crash/retry provenance, rapid
  replacement, stale acknowledgements, drift, holds, cancellation restoration,
  temporary source ineligibility and retained identity-review holds.
- `tests/integration/test_native_change_feed.py`: cursor/dirty durability,
  notification during reads, source resync restart and replay, invalid pages,
  durable fairness for missing/lagging/empty/failed reads, delayed-read/ACK ordering
  with zero stale ERP writes, and post-ACK legacy recovery fences.
- `tests/integration/test_cancellation_recovery.py`: recovered request dispositions,
  consumed-evidence suppression, metadata changes and new cancellation lifetimes.
- `tests/unit/test_native_change_service.py`: burst coalescing, shutdown/restart,
  session fencing and outage backoff.

Set `VELIDE_TEST_FIREBIRD=1` for the disposable localhost Firebird fixture. It
creates and drops its own database; no customer database is opened. This covers
real SQL, receipt/guard DDL and retained vendor trigger effects. Native Farmax
screen caching/date filters still govern visibility; exact vendor UI equivalence
and financial reversal are not guarantees of this projection.
