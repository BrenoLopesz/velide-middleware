"""Fictional, decoded rows. No runtime, journal, listeners or transport."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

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
