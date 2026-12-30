"""Fictional, decoded rows. No runtime, journal, listeners or transport."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from connectors.cds.cds_cancellation import CancellationScan, Pending, Receipt, Stage
from connectors.cds.cds_repository import (
    CdsRepository,
    DeliveryControl,
    Detail,
    Evidence,
    Line,
    LineKey,
    Original,
    SaleFacts,
    SaleKey,
    Snapshot,
    Source,
)
from connectors.cds.cds_status_tracker import (
    Association,
    CdsStatusTracker,
    Job,
    retained_job,
)
from utils.source_identity import cds_file_identity

SOURCE = Source("store|CDS|merchant|connection", "archive-a", "203001")
CLOCK = datetime(2030, 1, 5, 10, 30)
SALE = SaleKey(CLOCK, "000011")
PEER = SaleKey(CLOCK + timedelta(minutes=2), "000012")
FACTS = SaleFacts(
    3, PEER.number, True, "1", "N", False, (500,) + (0,) * 8, 500, payment_changed=False
)
REVERSE = replace(FACTS, kind="7", marker="*", related=SALE.number)


def lines(key, facts, prefix):
    return tuple(
        Line(LineKey(key, pos, prefix + item), facts, units, item, False)
        for pos, units, item in [(1, 2, b"pencil"), (4, 1, b"paper")]
    )


LEFT = lines(SALE, FACTS, b"first")
RIGHT = lines(PEER, REVERSE, b"second")
ROWS = LEFT + RIGHT
RETAINED = Original.capture(LEFT)
NAME = "ent20300105103015.json"
TIME = CLOCK.replace(tzinfo=timezone.utc)
RECEIPT = cds_file_identity(NAME, TIME)
LINK = Association(SOURCE, SALE, RETAINED, NAME, TIME, RECEIPT, "job")
JOB = Job(SOURCE.scope, RECEIPT, "job")


def snapshot(rows=ROWS):
    details = tuple(
        Detail(row.key, "c" if row.facts.related else "V", False)
        for row in reversed(rows)
    )
    return Snapshot(SOURCE, rows, details)


def observe(batch):
    return CdsRepository(batch).observe(SALE, RETAINED)


def test_nonconsecutive_positions_and_reordered_companions():
    repository = CdsRepository(snapshot())
    tracker = CdsStatusTracker(repository)
    assert repository.consistency == "UNVERIFIED"
    assert tracker.inspect([LINK], [JOB]) == (Evidence.FINANCIAL_REVERSAL,)
    assert not {"CANCEL", "ADD", "ACTIVE"}.intersection(Evidence.__members__)
    assert "pencil" not in repr(snapshot())
    assert NAME not in repr(LINK)


@pytest.mark.parametrize("index", range(4))
def test_same_line_missing_on_both_sides(index):
    partial = snapshot(ROWS[:index] + ROWS[index + 1 :])
    assert observe(partial) == Evidence.INCOMPLETE


def test_missing_sale_or_peer_is_never_an_event():
    assert observe(snapshot(RIGHT)) == Evidence.MISSING
    assert observe(snapshot(LEFT)) == Evidence.INCOMPLETE
    plain = lines(SALE, replace(FACTS, related=None), b"first")
    assert observe(snapshot(plain)) == Evidence.NO_LINK_OBSERVED
    assert observe(snapshot(plain + RIGHT)) == Evidence.UNRESOLVED


DEPARTED = CLOCK + timedelta(minutes=5)
CLOSED = DEPARTED + timedelta(minutes=20)
OUT = DeliveryControl("S", DEPARTED, None)
CLEARED = DeliveryControl("N", DEPARTED, CLOSED)


def control_rows(control, *, ordinary, single=False):
    facts = replace(FACTS, related=None, declared_units=2 if single else 3)
    head, tail = lines(SALE, facts, b"first")
    head = replace(
        head, control=control, facts=replace(facts, ordinary_delivery=ordinary)
    )
    return (head,) if single else (tail, head)


@pytest.mark.parametrize("single", [True, False])
def test_flag_change_needs_prior_departure_and_exact_job(single):
    before = control_rows(OUT, ordinary=True, single=single)
    after = control_rows(CLEARED, ordinary=False, single=single)
    link = replace(LINK, original=Original.capture(before))
    prior = CdsRepository(snapshot(before))
    current = CdsRepository(snapshot(after[::-1]))
    tracker = CdsStatusTracker(current)
    assert tracker.inspect([link], [JOB], previous=prior) == (
        Evidence.DELIVERY_FLAG_CLEARED,
    )
    assert tracker.inspect([link], [JOB]) == (
        Evidence.UNRESOLVED if single else Evidence.INCOMPLETE,
    )
    assert tracker.inspect([link], [], previous=prior) == (Evidence.UNRESOLVED,)
    assert tracker.inspect([link], [JOB, JOB], previous=prior) == (Evidence.AMBIGUOUS,)
    assert (
        current.compare(current, SALE, link.original) != Evidence.DELIVERY_FLAG_CLEARED
    )
    assert prior.compare(current, SALE, link.original) == Evidence.NO_LINK_OBSERVED


@pytest.mark.parametrize(
    "before,after,ordinary",
    [
        (None, CLEARED, False),
        (OUT, None, False),
        (replace(OUT, closed=DEPARTED), CLEARED, False),
        (replace(OUT, departed=CLOCK), CLEARED, False),
        (OUT, replace(CLEARED, closed=None), False),
        (OUT, replace(CLEARED, closed=CLOCK), False),
        (OUT, replace(CLEARED, closed=TIME), False),
        (OUT, replace(CLEARED, closed=CLOSED.replace(second=1)), False),
        (OUT, replace(CLEARED, flag="C"), False),
        (OUT, replace(CLEARED, flag="S"), True),
        (OUT, CLEARED, True),
        (OUT, OUT, True),
    ],
)
def test_clocks_alone_and_uncertain_transitions_do_not_clear(before, after, ordinary):
    prior = CdsRepository(snapshot(control_rows(before, ordinary=True)))
    current = CdsRepository(snapshot(control_rows(after, ordinary=ordinary)))
    assert current.compare(prior, SALE, RETAINED) != Evidence.DELIVERY_FLAG_CLEARED


@pytest.mark.parametrize(
    "departed",
    [
        CLOCK - timedelta(minutes=1),
        DEPARTED.replace(tzinfo=timezone.utc),
        DEPARTED.replace(microsecond=1),
    ],
)
def test_matching_invalid_departures_do_not_establish_control_history(departed):
    before = control_rows(replace(OUT, departed=departed), ordinary=True)
    after = control_rows(replace(CLEARED, departed=departed), ordinary=False)
    current = CdsRepository(snapshot(after))
    prior = CdsRepository(snapshot(before))
    assert current.compare(prior, SALE, RETAINED) != Evidence.DELIVERY_FLAG_CLEARED


def test_prior_financial_claim_prevents_a_later_flag_change_review():
    before = control_rows(OUT, ordinary=True)
    after = control_rows(CLEARED, ordinary=False)
    current = CdsRepository(snapshot(after))
    prior = CdsRepository(snapshot(before + RIGHT))
    assert prior.observe(SALE, RETAINED) == Evidence.UNRESOLVED
    assert current.compare(prior, SALE, RETAINED) == Evidence.INCOMPLETE


def test_control_never_overrides_sale_history_or_other_movements():
    before = snapshot(control_rows(OUT, ordinary=True))
    prior = CdsRepository(before)
    tail, head = control_rows(CLEARED, ordinary=False)
    current = CdsRepository(snapshot((tail, head)))
    other = CdsRepository(replace(before, source=replace(SOURCE, incarnation="b")))
    assert current.compare(other, SALE, RETAINED) == Evidence.UNRESOLVED
    changed = replace(RETAINED, total=499)
    assert current.compare(prior, SALE, changed) == Evidence.INCOMPLETE
    for rows in (
        (head,),
        (replace(tail, pending_update=True), head),
        (replace(tail, control=OUT), head),
        (replace(tail, facts=replace(tail.facts, ordinary_delivery=False)), head),
        (tail, replace(head, facts=replace(head.facts, payment_changed=True))),
        (tail, replace(head, facts=replace(head.facts, related=PEER.number))),
        (tail, head) + RIGHT,
        (tail, head) + lines(replace(PEER, number=SALE.number), FACTS, b"extra"),
    ):
        result = CdsRepository(snapshot(rows)).compare(prior, SALE, RETAINED)
        assert result in (Evidence.INCOMPLETE, Evidence.UNRESOLVED, Evidence.AMBIGUOUS)
    linked = replace(
        LEFT[0], control=CLEARED, facts=replace(FACTS, ordinary_delivery=False)
    )
    mixed = CdsRepository(snapshot((linked,) + ROWS[1:]))
    assert mixed.compare(prior, SALE, RETAINED) == Evidence.INCOMPLETE
    financial = CdsRepository(snapshot())
    assert financial.compare(prior, SALE, RETAINED) == Evidence.FINANCIAL_REVERSAL


@pytest.mark.parametrize("index", range(4))
def test_unfinished_update_on_either_side(index):
    batch = snapshot()
    for field in ("lines", "details"):
        rows = list(getattr(batch, field))
        rows[index] = replace(rows[index], pending_update=True)
        changed = replace(batch, **{field: tuple(rows)})
        assert observe(changed) == Evidence.INCOMPLETE


def test_inconsistent_movement_or_quantity():
    batch = snapshot()
    details = (replace(batch.details[0], movement="V"),) + batch.details[1:]
    assert observe(replace(batch, details=details)) == Evidence.INCOMPLETE
    changed = replace(ROWS[0], facts=replace(FACTS, declared_units=4))
    assert observe(snapshot((changed,) + ROWS[1:])) == Evidence.INCOMPLETE


@pytest.mark.parametrize(
    "changes",
    [
        dict(returned=True),
        dict(ordinary_delivery=False),
        dict(marker="N"),
        dict(total=499),
        dict(tenders=(0,) * 8 + (500,)),
    ],
)
def test_competing_financial_explanations(changes):
    other = lines(PEER, replace(REVERSE, **changes), b"second")
    assert observe(snapshot(LEFT + other)) == Evidence.UNRESOLVED


@pytest.mark.parametrize("state", [True, None])
@pytest.mark.parametrize("side", [SALE, PEER])
def test_payment_change_before_replacement_even_if_other_signals_agree(side, state):
    rows = tuple(
        replace(row, facts=replace(row.facts, payment_changed=state))
        if row.key.sale == side
        else row
        for row in ROWS
    )
    assert observe(snapshot(rows)) == Evidence.UNRESOLVED


def test_payment_change_with_reissued_sale_number():
    correction = lines(PEER, replace(REVERSE, payment_changed=True), b"second")
    replacement = lines(
        SaleKey(PEER.clock + timedelta(seconds=1), SALE.number),
        replace(FACTS, related=None, tenders=(0, 500) + (0,) * 7),
        b"third",
    )
    assert observe(snapshot(LEFT + correction + replacement)) == Evidence.AMBIGUOUS


def test_partial_payment_marker_and_missing_decoder():
    changed = replace(RIGHT[1], facts=replace(REVERSE, payment_changed=True))
    assert observe(snapshot(ROWS[:-1] + (changed,))) == Evidence.INCOMPLETE
    legacy = SaleFacts(3, None, True, "1", "N", False, (500,) + (0,) * 8, 500)
    assert observe(snapshot(lines(SALE, legacy, b"first"))) == Evidence.UNRESOLVED


def test_changed_historical_lines_and_tenders_on_both_movements():
    rows = tuple(replace(x, item=b"changed") for x in ROWS)
    assert observe(snapshot(rows)) == Evidence.INCOMPLETE
    rows = tuple(
        replace(x, facts=replace(x.facts, tenders=(0, 500) + (0,) * 7)) for x in ROWS
    )
    assert observe(snapshot(rows)) == Evidence.INCOMPLETE


@pytest.mark.parametrize("number", [SALE.number, PEER.number, "000013"])
def test_other_movements_can_destroy_uniqueness(number):
    key = SaleKey(CLOCK + timedelta(hours=1), number)
    facts = replace(REVERSE, ordinary_delivery=False)
    extra = lines(key, facts, b"third")
    assert observe(snapshot(ROWS + extra)) == Evidence.AMBIGUOUS


def test_invalid_joins_reject_entire_batch():
    batch = snapshot()
    for invalid in (
        replace(batch, details=batch.details[1:]),
        replace(batch, details=batch.details + batch.details),
        replace(batch, lines=batch.lines + batch.lines),
        replace(batch, source=replace(SOURCE, period="203002")),
        snapshot((replace(LEFT[0], units=0),) + ROWS[1:]),
    ):
        with pytest.raises(ValueError):
            CdsRepository(invalid)


def test_receipt_and_native_job_are_independent_requirements():
    tracker = CdsStatusTracker(CdsRepository(snapshot()))
    assert tracker.inspect([], [JOB]) == ()
    for link in (
        replace(LINK, filename="ent-renamed.json"),
        replace(LINK, source=replace(SOURCE, incarnation="other")),
        replace(LINK, source=replace(SOURCE, scope="other")),
        replace(LINK, sale=PEER),
    ):
        assert tracker.inspect([link], [JOB]) == (Evidence.UNRESOLVED,)
    for jobs in ([], [replace(JOB, scope="other")], [replace(JOB, job_id="x")]):
        assert tracker.inspect([LINK], jobs) == (Evidence.UNRESOLVED,)
    assert tracker.inspect([LINK], [JOB, JOB]) == (Evidence.AMBIGUOUS,)
    assert tracker.inspect([LINK, LINK], [JOB]) == (Evidence.AMBIGUOUS,) * 2


def test_changed_filename_with_own_job_cannot_bind_twice():
    tracker = CdsStatusTracker(CdsRepository(snapshot()))
    name = "ent20300105103018.json"
    ref = cds_file_identity(name, TIME)
    other = replace(LINK, filename=name, internal_id=ref, job_id="another")
    jobs = [JOB, Job(SOURCE.scope, ref, other.job_id)]
    assert tracker.inspect([LINK, other], jobs) == (Evidence.AMBIGUOUS,) * 2


def retained_fields():
    owner = dict(profile="office", source_file=NAME, internal_id=RECEIPT, conflict=None)
    order = dict(
        scope=SOURCE.scope,
        internal_id=RECEIPT,
        source_review=None,
        source_receipt_raw="2030-01-05T10:30:00.00Z",
        job_id="job",
        external_id="delivery",
    )
    state = dict(
        found=True,
        externalOrderId=RECEIPT,
        jobId="job",
        deliveryId="delivery",
        source=dict(connectionId="connection", externalOrderId=RECEIPT),
    )
    return owner, order, state


def test_retained_receipt_to_job_does_not_require_guessing_a_sale():
    fields = retained_fields()
    job = retained_job(SOURCE.scope, "office", *fields)
    assert job == replace(JOB, delivery_id="delivery")
    tracker = CdsStatusTracker(CdsRepository(snapshot()))
    assert tracker.inspect([], [job]) == ()
    other = Job(SOURCE.scope, "other", "another", "delivery")
    assert tracker.inspect([LINK], [job, other]) == (Evidence.AMBIGUOUS,)
    fields[1]["external_id"] = fields[2]["deliveryId"] = None
    assert retained_job(SOURCE.scope, "office", *fields) == JOB


@pytest.mark.parametrize(
    "row,field,value",
    [
        (0, "source_file", None),
        (0, "source_file", "ent-rename.json"),
        (0, "profile", "elsewhere"),
        (0, "conflict", "changed"),
        (1, "source_review", "held"),
        (1, "scope", "other"),
        (1, "source_receipt_raw", None),
        (1, "source_receipt_raw", "invalid"),
        (1, "source_receipt_raw", "2030-01-05T07:30:00-03:00"),
        (2, "source", dict(connectionId="wrong", externalOrderId=RECEIPT)),
        (2, "source", None),
        (2, "found", False),
        (2, "externalOrderId", "other"),
        (2, "jobId", "other"),
        (2, "deliveryId", None),
        (2, "deliveryId", "another"),
    ],
)
def test_retained_job_rejects_disagreement(row, field, value):
    fields = retained_fields()
    fields[row][field] = value
    assert retained_job(SOURCE.scope, "office", *fields) is None


FILE = Receipt(NAME, TIME, b"phone", 500, b"a" * 32)
DELIVERY = replace(JOB, delivery_id="delivery")
PENDING = Pending(DELIVERY, 7)
CLEAN = lines(SALE, replace(FACTS, related=None), b"first")


def scan(sequence, rows, receipts=(FILE,), jobs=(DELIVERY,), source=SOURCE):
    decoded = tuple(
        replace(
            row,
            contact_token=row.contact_token
            or (b"phone" if row.key.sale == SALE else b"other"),
        )
        for row in rows
    )
    batch = replace(snapshot(decoded), source=source)
    return CancellationScan(sequence, batch, receipts, jobs)


def start():
    return scan(1, CLEAN).start(scan(0, (), (), ()), FILE, PENDING)


def test_prospective_full_void_and_recheck_stay_offline():
    watch = start()
    assert watch.stage == Stage.TRACKING
    watch = scan(2, CLEAN[::-1]).advance(watch, PENDING)
    assert watch.stage == Stage.TRACKING
    first = scan(3, ROWS).advance(watch, PENDING)
    assert first.stage == Stage.RECHECK
    decision = scan(4, ROWS[::-1]).advance(first, replace(PENDING, revision=9))
    assert decision.stage == Stage.WOULD_CANCEL
    assert decision.pending is not None and decision.pending.job == DELIVERY
    assert scan(5, ROWS).advance(decision, replace(PENDING, revision=9)).stage == (
        Stage.WOULD_CANCEL
    )
    assert scan(5, CLEAN).advance(decision, PENDING).stage == Stage.HOLD
    assert NAME not in repr(decision)


def test_no_backfill_from_existing_or_already_cancelled_sales():
    empty = scan(0, (), (), ())
    assert scan(1, ROWS).start(empty, FILE, PENDING) is None
    for prior in (
        scan(0, CLEAN, (), ()),
        scan(0, (), (FILE,), ()),
        scan(0, (), (), (DELIVERY,)),
        scan(0, RIGHT, (), ()),
        scan(0, (), (), (), replace(SOURCE, scope="other")),
    ):
        assert scan(1, CLEAN).start(prior, FILE, PENDING) is None
    assert scan(2, CLEAN).start(empty, FILE, PENDING) is None


def test_capture_before_native_job_does_not_miss_a_fast_void():
    first = scan(1, CLEAN, jobs=())
    assert first.before_import(FILE) == Evidence.NO_LINK_OBSERVED
    watch = first.start(scan(0, (), (), ()), FILE, None)
    assert watch is not None and watch.pending is None
    assert scan(2, ROWS, jobs=()).advance(watch, None).stage == Stage.HOLD
    change = scan(2, ROWS).advance(watch, PENDING)
    assert change.stage == Stage.RECHECK
    assert scan(3, ROWS).advance(change, PENDING).stage == Stage.WOULD_CANCEL
    assert scan(1, CLEAN).start(scan(0, (), (), ()), FILE, None) is None


def test_sale_can_arrive_before_file_only_with_continuous_clean_history():
    baseline = scan(0, (), (), ())
    early = scan(1, CLEAN, (), ())
    current = scan(3, CLEAN)

    def capture(*history):
        return current.start(baseline, FILE, PENDING, intervening=history)

    second = scan(2, CLEAN[::-1], (), ())
    assert capture(early, second).stage == Stage.TRACKING
    assert capture(scan(1, (), (), ()), second).stage == Stage.TRACKING
    assert capture(second) is None
    assert capture(second, early) is None
    for middle in (
        scan(2, (), (), ()),
        scan(2, ROWS, (), ()),
        scan(2, CLEAN[1:], (), ()),
        scan(2, CLEAN, (FILE,), ()),
        scan(2, CLEAN, (), (DELIVERY,)),
        scan(2, CLEAN, (), (), replace(SOURCE, incarnation="changed")),
        scan(2, (replace(CLEAN[0], item=b"changed"), CLEAN[1]), (), ()),
        scan(2, (replace(CLEAN[0], control=OUT), CLEAN[1]), (), ()),
    ):
        assert capture(early, middle) is None


def test_unassigned_capture_rejects_reuse_of_prior_native_identity():
    other = replace(DELIVERY, external_order_id="other", job_id="other")
    for before, now in (((other,), ()), ((), (other,))):
        first = scan(1, CLEAN, jobs=now)
        watch = first.start(scan(0, (), (), before), FILE, None)
        assert watch is not None
        assert scan(2, ROWS).advance(watch, PENDING).stage == Stage.HOLD


def test_control_activity_and_changing_peer_contacts_block_recheck():
    checking = scan(2, ROWS).advance(start(), PENDING)
    for rows in (
        (replace(LEFT[0], control=OUT),) + ROWS[1:],
        LEFT + (replace(RIGHT[0], control=OUT), RIGHT[1]),
        LEFT + tuple(replace(row, contact_token=b"changed") for row in RIGHT),
    ):
        assert scan(3, rows).advance(checking, PENDING).stage == Stage.HOLD


def test_already_reversed_before_import_has_no_cancellation_target():
    early = scan(1, ROWS, jobs=())
    assert early.before_import(FILE) == Evidence.FINANCIAL_REVERSAL
    assert early.start(scan(0, (), (), ()), FILE, None) is None
    assert scan(1, ROWS).before_import(FILE) == Evidence.UNRESOLVED
    assert scan(1, LEFT, jobs=()).before_import(FILE) == Evidence.INCOMPLETE
    assert scan(1, ROWS, (FILE, FILE), ()).before_import(FILE) == Evidence.UNRESOLVED


@pytest.mark.parametrize(
    "other_clock,contact,total",
    [
        (CLOCK, b"phone", 600),
        (CLOCK, b"different", 500),
        (CLOCK + timedelta(hours=1), b"phone", 500),
    ],
)
def test_every_pair_must_independently_select_the_same_sale(
    other_clock, contact, total
):
    # Include even a single incomplete, non-delivery competitor.
    other = lines(
        SaleKey(other_clock, "000041"),
        replace(FACTS, total=total, related=None, ordinary_delivery=False),
        b"unrelated",
    )
    competitor = (replace(other[0], contact_token=contact),)
    empty = scan(0, (), (), ())
    assert scan(1, CLEAN + competitor).start(empty, FILE, PENDING) is None
    held = scan(2, ROWS + competitor).advance(start(), PENDING)
    assert held.stage == Stage.HOLD
    assert scan(3, ROWS).advance(held, PENDING) == held


def test_intervening_same_contact_different_amount_cannot_steal_target():
    later = lines(
        SaleKey(CLOCK + timedelta(minutes=1), "000044"),
        replace(FACTS, total=600, tenders=(600,) + (0,) * 8, related=None),
        b"new",
    )
    rows = ROWS + tuple(replace(r, contact_token=b"phone") for r in later)
    checking = scan(2, rows).advance(start(), PENDING)
    assert checking.stage == Stage.RECHECK and checking.sale == SALE
    # A same-amount reissue in the next copy must block the pending decision.
    reissue = tuple(replace(r, facts=CLEAN[0].facts) for r in rows[-2:])
    assert scan(3, ROWS + reissue).advance(checking, PENDING).stage == Stage.HOLD


def test_later_peer_changes_or_incomplete_evidence_never_pass_recheck():
    checking = scan(2, ROWS).advance(start(), PENDING)
    other_peer = replace(PEER, clock=PEER.clock + timedelta(seconds=1))
    marked = tuple(
        replace(row, facts=replace(row.facts, payment_changed=True)) for row in RIGHT
    )
    for current in (
        scan(3, LEFT + lines(other_peer, REVERSE, b"other")),
        scan(3, LEFT + marked),
        scan(3, LEFT),
        scan(3, CLEAN),
        scan(3, ROWS[1:]),
        scan(3, ROWS, source=replace(SOURCE, incarnation="restored")),
        scan(2, ROWS),
        scan(4, ROWS),
    ):
        assert current.advance(checking, PENDING).stage == Stage.HOLD


def test_incomplete_contact_or_disagreement_across_items():
    empty = scan(0, (), (), ())
    with pytest.raises(ValueError):
        CancellationScan(1, snapshot(CLEAN), (FILE,), (DELIVERY,))
    rows = CLEAN[:1] + (replace(CLEAN[1], contact_token=b"different"),)
    assert scan(1, rows).start(empty, FILE, PENDING) is None


def test_changed_receipt_and_aliases_block_the_entire_watch():
    watch = start()
    alias = replace(FILE, filename="ent20300105103100.json")
    for receipts in (
        (),
        (alias,),
        (FILE, alias),
        (FILE, replace(FILE, filename=NAME.upper())),
        (replace(FILE, digest=b"b" * 32),),
        (replace(FILE, cents=499),),
        (replace(FILE, contact_token=b"other"),),
    ):
        assert scan(2, ROWS, receipts).advance(watch, PENDING).stage == Stage.HOLD


@pytest.mark.parametrize(
    "name",
    ["ent20300104103000.json", "ent20300105102959.json", "ent20300105243000.json"],
)
def test_filename_clock_is_only_a_contradiction_check(name):
    receipt = replace(FILE, filename=name)
    job = replace(DELIVERY, external_order_id=receipt.reference)
    current = scan(1, CLEAN, (receipt,), (job,))
    assert current.start(scan(0, (), (), ()), receipt, Pending(job, 7)) is None


def test_missing_reassigned_or_duplicate_native_jobs():
    watch = start()
    other = Job(SOURCE.scope, "other", "elsewhere", "different")
    for jobs in (
        (),
        (DELIVERY, DELIVERY),
        (DELIVERY, replace(other, delivery_id=DELIVERY.delivery_id)),
        (replace(DELIVERY, job_id="changed"), replace(other, job_id=JOB.job_id)),
    ):
        assert scan(2, ROWS, jobs=jobs).advance(watch, PENDING).stage == Stage.HOLD
    for pending in (None, Pending(other, 8), Pending(DELIVERY, 6)):
        assert scan(2, ROWS).advance(watch, pending).stage == Stage.HOLD


def test_native_pending_check_requires_an_unused_cancellation_lifetime():
    owner, order, state = retained_fields()
    order.update(
        submission="IMPORTED",
        cancellation="NONE",
        cancellation_request_id=None,
        remote_revision="7",
        authority_conflict_revision=None,
        last_error=None,
    )
    state.update(
        revision="7",
        deliveryStatus="PENDING",
        importStatus="COMPLETED",
        cancellation="NONE",
        deleted=False,
        retryable=False,
        logisticsRevision=None,
        cancellationRequestId=None,
        cancelledAt=None,
        heldAt=None,
        execution=None,
        retainedOutcome=None,
        error=None,
        code=None,
    )

    def check():
        return Pending.check(SOURCE.scope, "office", owner, order, state)

    assert check() == PENDING
    for record, field, value in (
        (state, "cancellation", "SUPERSEDED"),
        (state, "cancellation", "REQUESTED"),
        (state, "cancellationRequestId", "old"),
        (state, "deliveryStatus", "IN_TRANSIT"),
        (state, "deliveryStatus", "COMPLETED"),
        (state, "deliveryStatus", "INDETERMINATE"),
        (state, "logisticsRevision", "6"),
        (state, "heldAt", "held"),
        (state, "execution", {}),
        (state, "deleted", True),
        (state, "error", "uncertain"),
        (order, "remote_revision", "6"),
        (order, "authority_conflict_revision", "7"),
        (order, "last_error", "conflicting facts"),
        (order, "cancellation", "CONFLICT"),
        (order, "cancellation_request_id", "legacy"),
        (order, "source_review", "edited"),
    ):
        old = record.pop(field)
        assert check() is None
        record[field] = value
        assert check() is None
        record[field] = old
