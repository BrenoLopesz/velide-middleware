# CDS offline observer

See the [offline review guide](../../../docs/CDS_OFFLINE_REVIEW.md) for a
runnable fictional trace, interpretation of every outcome, known
counterexamples and proposed diagnostics.

The JSON strategy owns ingestion. This experimental module has no startup
hook, filesystem reader, database connection, timers, network client or
mutation interface. It cannot submit or cancel a delivery.

1. Supply a decoded `Snapshot` covering a whole source period. The adapter
   must validate the input format and indexes independently and preserve
   every line, including unrelated movements. Bind `Source` to a trusted
   scope, database incarnation and period. Paths cannot certify incarnation.
2. `CdsRepository` joins both sets by the complete opaque line key and
   checks the decoded sale and position on both sides. Duplicate or
   unmatched keys invalidate the snapshot. Positions need a unique first
   item; gaps are allowed. Quantities use the same fixed-point units as the
   declared sum. Treat unknown update states as pending. Use stable item
   values that preserve multiplicity. Keep leading zeros in references.
   Decode the payment-change indicator on every line. Pass `False` only
   for the verified clear state, `True` for a correction and `None` for
   missing or unfamiliar values. A correction can produce a reciprocal
   reversal before a replacement sale appears. Both sides must have a
   clear indicator to qualify for financial review.
3. `retained_job` checks an already scoped native response against copied
   ownership and journal fields. Supply the trusted owner profile and
   native request scope separately. Only pass complete sets of evidence;
   a failed check requires review. A different UTC offset can change the
   receipt ID even when two timestamps denote the same instant.
4. `CdsStatusTracker.inspect` requires **separately retained** associations
   between sales and receipts, including the original line signatures.
   Supply all relevant associations and jobs together to detect collisions.
   Results correspond to input associations in order. Never create an
   association by selecting the nearest time, latest customer order, or
   current basket. A verified receipt-to-job link alone leaves the sale
   unknown.

`FINANCIAL_REVERSAL` is a narrow review signal. `NO_LINK_OBSERVED` conveys
no readiness or delivery state. A structurally valid batch can combine
different points in time. Consistency always remains `UNVERIFIED`. These
observations carry no authority to change the journal, ERP or backend.

Run `python -m pytest tests/test_cds_observer.py` with development
dependencies installed. The fixtures are fictional.
