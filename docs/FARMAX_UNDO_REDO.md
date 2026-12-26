# Native Farmax undo/redo synchronization

Stack: Middleware PR #4 → this change; server PR #250 → companion
[PR #271](https://github.com/BrenoLopesz/velide-server/pull/271).
Deploy the companion server migration/API
before this Middleware version. See the legacy receipt and upgrade checks below.

## Authority and representation

After adoption, Velide owns delivery logistics. Middleware reconciles **current
state**, not an inverse command for each historical action:

| Current state | Projection |
|---|---|
| Pending, including undo-start/abort | `S`; clear courier/departure/arrival |
| In transit, including paused route/undo-complete/undo-abort | `R`; actual courier/start; clear arrival |
| Completed, including redo | `V`; actual courier/start/completion |
| Administrative `COMPLETED` / `INDETERMINATE` with `code=RECONCILED_OUTCOME` | **Entregue s/ hora** / **Sem confirmação**. No physical trip or ERP return is inferred. Preserve the mapping for revision or reopening. |
| Pending on hold | Waiting fields; explicit partial representation (Farmax cannot enforce hold) |
| Cancelled or soft deleted | Suppress effects/intake; retain identity; explicit unsupported native representation |
| Restored | Resume projection/tracking for the original identity |
| Missing/unresolved state | Invalidate effects and reconcile; never infer cancellation |

The companion API identifies administrative outcomes from the current or
retained delivery fact. A missing execution alone is not proof. Older servers
without this marker leave indeterminate results or missing trips **A conferir**.
An administrative result does not confirm the return in Farmax: check the sale
there. A later conventional route uses the same identity and normal write checks.

Direct and same-status transitions include `S → V`, `V → S` and corrections to
the courier, execution or times. Original timezone-aware instants are retained
locally; Firebird TIME stores installation-local clocks at 100µs precision.
Business dates and checkout timestamps are unchanged.

### Manual logistics and route changes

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
- The optional `logisticsRevision` identifies the latest linked delivery
  status transition. Compare it with the previous accepted merchant history
  revision for that delivery, even after restart. This detects offline undo
  and redo or reopening that came back to the same visible status. On older
  servers only observable changes can be detected. Upgrade the API first
  and review ambiguous older snapshots before enabling automated writes.
- A first observation preserves an existing assignment or conflicting return.
  A clean, unassigned `S` delivery can catch up directly; an open `R` departure
  that matches the courier and start can catch up to completed. Polling a
  previously applied trip leaves manual changes in place, including a reset to
  `S`. A queued action retains its one application ID while waiting for a link,
  checkout or restart. If a complete source read started **after** that action
  was accepted and the locked header now differs from that read, preserve
  the intervening local change. Ignore callbacks from older reads. If the order
  of events is unknown, apply the Velide action once. Business clocks do not
  establish write order. A subsequent genuine Velide action gets a new baseline.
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

### Processing and stopping

SQLite journal v12 adds enqueue time and a recheck flag. Back up both journals
and the shared ownership database together before upgrade. Older versions
reject newer journals. A new target replaces obsolete pending work. After five
current attempts the oldest due routine check gets a turn; source and checkout
waits retain their backoff. Each profile still uses a single ERP writer.
The initial target is 95% of eligible, online status changes verified within
30 seconds. Measure service, network and feed delay separately from waits for
checkout or courier setup. The checkout reminder still defaults to 30 minutes.

An invalidated status stays pending until confirmed. An unresolved partial
return stays visible during a routine recheck. **Encerrar integração** pauses
new work and drains active workers and their queued callbacks before quitting.
If an operation takes longer than 15 seconds, the tray exit continues waiting
and logs the delay. Pending work remains durable for the next startup.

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
Retries read current fields and retained receipts. A matching first departure
or finish records a baseline receipt. Subsequent no-op audits skip ERP updates
and do not append receipts. A new route action consumes its application ID
even if Farmax already matches. An invalidated but unacknowledged copy of the
same target reuses that ID, so losing the SQLite acknowledgement cannot let
the action overwrite a later manual return. Repaired drift receives a new
immutable receipt.

Forward completion changes eligible `S` items to `V`. Reverse projection changes
only exact owned items back to `S` when their current value **and write version**
still match the receipt. A later native `V → V` write consumes that ownership.
Pre-existing native returns and uncertain historical items remain unchanged and
produce a partial outcome. Intervening `C/D/I` and merchandise-return items are
never revived.

### Commercial integrity and deployment checks

The native, legacy and scoped writers compare the full locked `ENTREGAS` and
`VENDAS` rows with the resulting rows before commit. Only requested logistics
fields, the `ENVIADO` transmission marker cleared by Farmax, and planned item
`STATUS` transitions may change. The check includes inactive items and
installation-specific columns. The transaction also compares the sale's linked
rows in `CAIXA` and other tables keyed by `CD_VENDA`, excluding `DELIVERYLOG`
and integration-owned item versions. These extra values stay in memory.

If `VENDAS_BIU0` clears a populated `CHEQUE`, for example, the transaction
rolls back the delivery, item statuses, logs, versions and receipt. The error
identifies `VENDAS.CHEQUE` without its value. Have support review the database
configuration and the retained obligation before resuming. Do not disable
vendor triggers, compensate with another sale update, recreate the sale, infer
checkout or perform a cashier transfer.

Before enabling writes, qualify the installation's triggers and check read
permissions and query plans for `CD_VENDA` lookups. Side effects outside the
sale key or in independent transactions, external systems and the PDV transfer
workflow (#79) require separate qualification. These checks cannot recover
commercial data already changed by an older installation.

The unscoped legacy writer uses `VELIDE_PROJECTION_APPLY` with a separate
scope and one receipt per sale, execution and operation. It needs permission
to install the receipt table and index. It does not install the native item
trigger. A confirmed finish sets the actual arrival and verified courier and
departure even after a manual return. A replay only compares the fields;
later manual changes are preserved. Review uncertain pre-upgrade legacy
operations against retained evidence before restarting: older versions did
not keep this ERP receipt. Never discard an existing receipt to force replay.

Missing/duplicate/source-incarnation conflicts fail targeted identity checks.
An all-cancelled/returned source cannot be made eligible by reversing
commercial records.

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
