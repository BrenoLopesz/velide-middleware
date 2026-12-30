# CDS cancellation review: running and interpreting the offline detector

**Status: offline experiment, [PR #159](https://github.com/BrenoLopesz/velide-middleware/pull/159), `51ff29a`.**
The detector returns Python values in memory. It has no production log, watcher,
physical file decoder, durable checkpoint or dispatch path. There is no setting
that turns it on. Existing receipt listener messages describe file intake.
An entry saying a file was seen or a job was accepted says nothing about a void.

The question is whether a full sale void concerns the *same pending delivery*.
A financial event, a durable publication, a historical association and permission
to act each need separate evidence. The current experiment can flag a candidate
even if the shop never uses a delivery-control screen. It cannot certify all four.
Keep original order receipts authoritative for intake and historical instructions.
Keep routing, assignment and completion in Velide. No CDS writes are proposed here.

## Try the fictional replay

Use an isolated checkout with this branch's dependencies installed. In PowerShell
at the repository root, use an activated environment. These tests construct
decoded rows in memory. Do not start the desktop app or run upgrade inventory:
inventory export can adopt or restore installed state.

```powershell
$env:VELIDE_CONFIG_PATH = (Resolve-Path tests/fixtures/test_config.yml).Path
$env:QT_QPA_PLATFORM = "offscreen"
python -B -m pytest -q -p no:cacheprovider tests/test_cds_observer.py
```

The 84 cases at the reviewed revision are assertions. To print a trace using
the same [fixtures](../tests/test_cds_observer.py), run:

```powershell
@'
import sys
sys.path[:0] = ["src", "tests"]
from test_cds_observer import CLEAN, ROWS, FILE, PENDING, scan, start

print("before_import", scan(1, ROWS, jobs=()).before_import(FILE).value)
w = start()
print(1, w.stage.value, "retained", w.sequence)
for attempted, rows in [(2, ROWS), (3, ROWS), (4, CLEAN), (5, ROWS)]:
    w = scan(attempted, rows).advance(w, PENDING)
    print(attempted, w.stage.value, "retained", w.sequence)
'@ | python -B -
```

```text
before_import FINANCIAL_REVERSAL
1 TRACKING retained 1
2 RECHECK retained 2
3 WOULD_CANCEL retained 3
4 HOLD retained 3
5 HOLD retained 3
```

The first line is a **separate** pre-import case with no job. The numbered
case starts with a clean original, observes the same linked reversal twice,
then sees it disappear. Observation 4 contradicts 3. The returned hold keeps
the last accepted sequence (3); seeing the reversal again at 5 cannot clear it.
No cancellation was requested, even at 3. Count one watch, not five orders.

## What to supply

| Layer | Required input and checks |
|---|---|
| [Repository](../src/connectors/cds/cds_repository.py) | One immutable decoded `Snapshot` per observation: `Source(scope, incarnation, period)` with `YYYYMM`, all primary `Line` and secondary `Detail` records. Preserve full opaque keys, wall clock, six-digit sale number, item position, item identity and values, fixed-point quantities, declared total units, tender breakdown, movement and update flags. Never exclude a register or prefilter incomplete/non-delivery competitors. |
| [Historical tracker](../src/connectors/cds/cds_status_tracker.py) | `Association` is a previously verified link with the original signature, filename, receipt time, reference, sale and job. `retained_job` cross-checks copied owner, order and native state in the authorized profile and scope. The caller must bind the response to the merchant. A `Job` can still lack a delivery. `inspect` returns one result per supplied association in input order. |
| [Prospective scan](../src/connectors/cds/cds_cancellation.py) | `CancellationScan(sequence, snapshot, receipts, jobs)` needs a complete receipt and scoped job inventory, including competitors. Every primary line needs a nonempty, comparable contact token. Use strictly consecutive acquisition numbers including failures as gaps. Never renumber successful reads to hide a failed one. |
| `Receipt` | Exact `entYYYYMMDDHHMMSS.json` basename, original zero-offset order clock representable in hundredths, opaque contact equality token, positive integer cents and 32-byte SHA-256 digest of the original bytes **before decoding**. The filename must be on the same calendar day and no earlier than the order's whole second. Match wall fields without guessing UTC conversion. Keep the original timestamp spelling for recovery. |
| `Pending.check` | Use the bound owner, local order and scoped response. Require matching job and assigned delivery, imported/completed import, pending delivery and matching revision. Reject review, conflict, cancellation history, reported transition, execution, hold, deletion, retry, retained outcome or error. Pass the validated result to each scan. Hand-constructed `Pending` objects in tests bypass that validation. |

Treat input rejection (`ValueError`, including mismatched key sets or missing
contact tokens) as a failed observation. Never interpret it as an empty period.
`consistency = "UNVERIFIED"` applies even after structural validation passes:
paired files can contain different write generations. A null execution on a
pending delivery does not establish the absence of a planned stop.

The default watcher tracks file metadata and the common order drops the amount.
The existing journal alone cannot reconstruct this input. Preserve the original
external ID and frozen request. Neither a renamed file nor an equivalent instant
in another timezone is guaranteed to reuse the same ID. Verify encoding before
binding; see [#135](https://github.com/BrenoLopesz/velide-middleware/issues/135).
Do not infer a destination from a current directory when the receipt differs.

## Read the evidence

`repo.observe(sale, original)` evaluates a retained original. `repo.compare`
also takes a previous repository. A current `signature()` by itself cannot prove
what was present earlier. These values describe the supplied evidence only:

| `Evidence` | Interpretation and response |
|---|---|
| `MISSING` | No group for the exact sale. Check coverage, source generation and period. Disappearance cannot establish a void. |
| `INCOMPLETE` | The original is inconsistent or changed, a required peer is missing or its group is incomplete. Preserve earlier evidence and review. |
| `AMBIGUOUS` | Multiple candidates, competing claims or non-unique ownership. Do not pick a winner. |
| `UNRESOLVED` | A rule could not establish the interpretation, e.g. unsupported movement, uncertain payment change, bad linkage, or an existing job during pre-import inspection. |
| `NO_LINK_OBSERVED` | Eligible ordinary sale with no observed reversal claim in this copy. The delivery may still be ineligible for other reasons. |
| `FINANCIAL_REVERSAL` | A full reciprocal financial pair passed the filters below. Review for correction, later replacement, recovery and target identity. |
| `DELIVERY_FLAG_CLEARED` | Ordered comparison found a previously departed head whose flag cleared with a closing time and unchanged financial evidence. Review separately. This cannot establish a full void, driver success or physical return. |

The repository requires matching line keys, a unique position one, distinct
positions (gaps are allowed), consistent facts, explicit clean update flags
and summed units equal to declared units. The retained signature protects
line keys, items, quantities, kind, total and tenders. For a financial candidate,
require a unique later same-day reciprocal peer, ordinary original kind `1` or
`4` with marker `N`, peer kind `7` with `*`, both movements `c`, no returns,
matching baskets and the same nine tender values. Only the first four tender
slots can contribute; their sum must equal both positive totals. Payment change
must be explicitly `False` on both sides. Map confirmed blank to `False`, `S`
to `True`, and unknown or unavailable values to `None`. Never default unknown
to clean. These are conservative rules for this experiment, not a vendor contract.

## Follow one receipt over time

1. **Before import:** `before_import(receipt)` reports evidence only. An existing
   job or failed match gives `UNRESOLVED`. An already reversed first view can
   flag a financial pair with no cancellation target. Check ownership and
   never-sent history separately; a missing remote job cannot settle either.
2. **Start:** `current.start(baseline, receipt, pending, intervening=...)`
   needs earlier absence. A sale may appear before its file only if every
   intervening scan is present, unique, clean and unchanged from first appearance.
   Each of clock/contact, clock/amount and day/contact/amount must independently
   select one receipt and the same single sale across all registers. Compare the
   entire receipt including digest. This is an inferred watch. Never convert
   this result into a verified historical `Association` by assumption.
3. **No start:** `None` means no admissible history, including an occupied
   baseline, an already reversed first sighting or competition. Record it
   separately from a hold. A watch started before a job exists must gain a
   verified pending job **on the next observation**.
4. **Advance:** `next_scan.advance(watch, pending)` returns a new watch. Keep
   that return value. Require unchanged source, receipt, original, target and
   nondecreasing native revision. Recheck ownership and lifecycle every time.

| `Stage` | Meaning |
|---|---|
| `TRACKING` | Clean inferred original, still waiting for evidence. |
| `RECHECK` | First qualifying reversal; peer key, signature and contact are now pinned. |
| `WOULD_CANCEL` | A consecutive observation preserved the candidate. Simulation only. The stage can recur and later become `HOLD`. |
| `HOLD` | Latched failure. Gaps, a changed peer, competition, identity reuse, control activity, stale revision, missing job or a disappearing link can cause it. Preserve the history for review. |

**Known counterexamples:** [#149](https://github.com/BrenoLopesz/velide-middleware/issues/149)
shows that an unrelated prior sale can be rewritten into the peer before
`RECHECK`. [#147](https://github.com/BrenoLopesz/velide-middleware/issues/147)
shows that a historical job alone cannot detect a changed delivery ID.
Payment correction, exchange, reissue and another real purchase can look alike.
Two matching reads can also show one interrupted update. Neither a fixed wait
nor limiting the search to the exporting register resolves these issues.

## Reading aggregate replay output

External research harnesses can group return values. They are separate from
the public tests. Compare only runs with the same population, units, source
coverage and timing assumptions. For example, a **fictional** report:

```text
offline observations: NO_LINK_OBSERVED=8 FINANCIAL_REVERSAL=2 UNRESOLVED=1
synthetic receipts, end of day: TRACKING=5 WOULD_CANCEL=1 later-conflict=1 no-start=1
```

The first line counts 11 sale observations. The second is a different sample
of eight hypothetical receipts. Two reached a simulated positive recheck;
one was subsequently contradicted. `later-conflict` replaces that receipt's
earlier `WOULD_CANCEL` in this summary. `no-start` means `start` returned
`None`. These are harness labels. No accuracy or false-positive rate follows
without independent labels. An unchanged input digest checks file integrity
only. A report of no decoded departures means control transitions remain untested.

When comparing timing experiments, identify observed versus reconstructed
originals, assumed file arrival, first joined view, job delay, scan interval,
history window, recheck and final horizon. A rolling history can admit a sale
that preceded its receipt; a 150-second window or 60-second recheck is a
sensitivity experiment, never a polling recommendation. Distinguish first
eligibility from candidates still unchallenged at the horizon.

## Native recovery is a separate decision

[PR #158](https://github.com/BrenoLopesz/velide-middleware/pull/158) changes
how existing native cancellation intents are recovered. It does not consume
`Watch`. On that branch, run `python -B -m pytest -q -p no:cacheprovider tests/test_cds_cancellation_recovery.py`
with the same test settings. The fixture mocks storage and transport. A prepared
claim means the worker *could try*; it proves no mutation.

* `REQUESTED`: preserve the exact outstanding request and evidence. An explicit
  `legacy` string can behave differently from omission. Never synthesize it.
* `IN_TRANSIT` can defer. `COMPLETED` and `INDETERMINATE` conflict. Recheck
  state and ownership before transport. A race still exists after preflight.
* `SUPERSEDED`: consume the obsolete request and stop retrying. A successful
  response can leave the delivery active. `ACKNOWLEDGED` must agree with
  the request and the applicable lifecycle. A Velide-only undo needs its own
  reconciliation path.
* Review [#136](https://github.com/BrenoLopesz/velide-middleware/issues/136)
  through [#139](https://github.com/BrenoLopesz/velide-middleware/issues/139):
  conflicting metadata, absent identifiers and mismatched replies remain
  significant. A fresh local intent can also pass with a mismatched target
  ([#161](https://github.com/BrenoLopesz/velide-middleware/issues/161)).
  A terminal delivery can mask a conflicting receipt
  ([#162](https://github.com/BrenoLopesz/velide-middleware/issues/162)).
  Real transactions, restarts and concurrency remain untested.

## Future diagnostics and next investigation

**Proposed only.** Today a hold has no reason field. Never infer a specific
cause from the stage alone. A future local trace could look like this:

```json
{"schema":1,"mode":"simulation","watch":"demo-1","attempted":4,"accepted":3,"from":"WOULD_CANCEL","to":"HOLD","reason":"LINK_DISAPPEARED","effect":"NONE"}
```

Use random run-local labels and bounded reason codes, including input rejection,
gap, competing candidate, identity change and lifecycle conflict. Separate
observation counts from unique watches and effects. Keep protected evidence
apart from diagnostics. Exclude raw inputs, exception text, names, contacts,
addresses, filenames, paths, exact source clocks, stable IDs, tokens and digests.
Phone hashes are enumerable. Restrict local access, set a reviewed expiry before
collection, delete expired traces and require approval for any redacted export.

Resume with the decision, permissions, tested revision, last verified sequence,
counterexamples, assumptions and next distinguishing test. A future durable
reader would need an atomic checkpoint, a supported consistent acquisition
boundary and explicit invalidation on gap, restore or source change. Use
Farmax's repeated source verification and exact receipt recovery as references.
Do not copy its status codes into CDS.

Where independently authorized evidence already exists, compare ordered copies
around a known full void and a known reissue, including recovery and which
delivery stayed valid. Keep unknown outcomes unresolved. Do not generate
transactions for testing, assume access to vendor documentation, run live
probes or use delivery-control edits to select a courier.
