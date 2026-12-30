"""Prospective cancellation experiment on complete offline copies.

An inferred link stays separate from a verified historical Association.
No dispatcher, command, storage, or connection to a running ERP.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Counter, FrozenSet, Iterable, Optional, Set, Tuple

from connectors.cds.cds_repository import (
    CdsRepository,
    Evidence,
    Original,
    SaleKey,
    Snapshot,
    Source,
)
from connectors.cds.cds_status_tracker import Job, retained_job
from utils.source_identity import cds_file_identity


@dataclass(frozen=True, repr=False)
class Receipt:
    filename: str
    clock: datetime
    contact_token: bytes
    cents: int
    digest: bytes  # SHA-256 of the original bytes, before text decoding

    @property
    def reference(self):
        return cds_file_identity(self.filename, self.clock)

    def plausible(self):
        name = self.filename.lower()
        if not re.fullmatch(r"ent[0-9]{14}\.json", name):
            return False
        try:
            generated = datetime.strptime(name[3:17], "%Y%m%d%H%M%S")
        except ValueError:
            return False
        # Compare the writer's local calendar fields, without UTC conversion.
        stamp = self.clock.replace(tzinfo=None)
        return (
            self.clock.utcoffset() == timedelta(0)
            and self.clock.microsecond % 10000 == 0
            and generated.date() == stamp.date()
            and generated >= stamp.replace(microsecond=0)
            and type(self.cents) is int
            and self.cents > 0
            and type(self.digest) is bytes
            and len(self.digest) == 32
        )


@dataclass(frozen=True, repr=False)
class Pending:
    job: Job
    revision: int

    @classmethod
    def check(cls, scope, profile, owner, order, state):
        """Accept only an owned, imported, still-pending native delivery."""
        job = retained_job(scope, profile, owner, order, state)
        revision = state.get("revision")
        if (
            not job
            or not job.delivery_id
            or order.get("submission") != "IMPORTED"
            or order.get("cancellation") != "NONE"
            or order.get("cancellation_request_id", True) is not None
            or order.get("remote_revision") != revision
            or order.get("authority_conflict_revision", True) is not None
            or order.get("last_error", True) is not None
            or state.get("deliveryStatus") != "PENDING"
            or state.get("importStatus") != "COMPLETED"
            or state.get("cancellation") != "NONE"
            or state.get("deleted") is not False
            or state.get("retryable") is not False
            or any(
                state.get(field, True) is not None
                for field in (
                    "logisticsRevision",
                    "cancellationRequestId",
                    "cancelledAt",
                    "heldAt",
                    "execution",
                    "retainedOutcome",
                    "error",
                    "code",
                )
            )
            or not isinstance(revision, str)
            or not re.fullmatch(r"[0-9]{1,19}", revision)
        ):
            return None
        return cls(job, int(revision))


class Stage(str, Enum):
    TRACKING = "TRACKING"
    RECHECK = "RECHECK"
    WOULD_CANCEL = "WOULD_CANCEL"  # simulation only
    HOLD = "HOLD"


@dataclass(frozen=True, repr=False)
class Watch:
    source: Source
    sequence: int
    receipt: Receipt
    sale: SaleKey
    original: Original
    pending: Optional[Pending]
    stage: Stage = Stage.TRACKING
    peer: Optional[Tuple[SaleKey, Original]] = None
    peer_contact: Optional[bytes] = None
    prior_jobs: FrozenSet[tuple] = frozenset()


def _pairs(clock, contact, cents):
    if type(contact) is not bytes or not contact:
        raise ValueError("Incomplete contact index")
    return (clock, contact), (clock, cents), (clock.date(), contact, cents)


def _receipt_pairs(receipt):
    return _pairs(
        receipt.clock.replace(tzinfo=None), receipt.contact_token, receipt.cents
    )


class CancellationScan:
    """One complete period plus its receipt inventory and scoped native jobs.

    Supply consecutive acquisition sequences, including failed observations
    as gaps. Copies must include all movements and competing receipts, even
    those ineligible for import. Sequence numbers cannot prove atomicity.
    """

    def __init__(self, sequence: int, snapshot: Snapshot, receipts, jobs):
        if type(sequence) is not int or sequence < 0:
            raise ValueError("Invalid observation sequence")
        self.sequence = sequence
        self.repo = CdsRepository(snapshot)
        self._sales = defaultdict(set)
        self._contacts = defaultdict(set)
        self._controlled = set()
        for row in snapshot.lines:
            sale = row.key.sale
            if row.control is not None:
                self._controlled.add(sale)
            self._contacts[sale].add(row.contact_token)
            for pair in _pairs(sale.clock, row.contact_token, row.facts.total):
                self._sales[pair].add(sale)
        self._receipts: Counter[Receipt] = Counter()
        self._names: Counter[str] = Counter()
        self._pairs: Counter[tuple] = Counter()
        for receipt in receipts:
            self._receipts[receipt] += 1
            self._names[receipt.filename.lower()] += 1
            self._pairs.update(_receipt_pairs(receipt))
        self._jobs: Counter[tuple] = Counter()
        self._inventory = set()
        for job in jobs:
            if job.scope == snapshot.source.scope:
                self._inventory.add(job)
                self._jobs.update(self._identities(job))

    @staticmethod
    def _identities(job):
        return (
            ("receipt", job.external_order_id),
            ("job", job.job_id),
            ("delivery", job.delivery_id),
        )

    def _match(self, receipt):
        if (
            not receipt.plausible()
            or self._names[receipt.filename.lower()] != 1
            or self._receipts[receipt] != 1
        ):
            return None
        candidates = set()
        for pair in _receipt_pairs(receipt):
            sales = self._sales.get(pair)
            if self._pairs[pair] != 1 or not sales or len(sales) != 1:
                return None
            candidates.update(sales)
        if len(candidates) != 1:
            return None
        (sale,) = candidates
        if sale not in self._controlled and self._contacts[sale] == {
            receipt.contact_token
        }:
            return sale
        return None

    def _unique_job(self, receipt, pending):
        job = pending.job
        return (
            job in self._inventory
            and job.external_order_id == receipt.reference
            and job.delivery_id
            and all(self._jobs[k] == 1 for k in self._identities(job))
        )

    def before_import(self, receipt: Receipt) -> Evidence:
        """Flag a possible void before sending. Never authorize an import or DELETE.

        The caller must check local ownership and never-sent history separately.
        Missing native jobs cannot establish either fact.
        """
        if self._jobs["receipt", receipt.reference]:
            return Evidence.UNRESOLVED
        sale = self._match(receipt)
        if sale is None:
            return Evidence.UNRESOLVED
        original = self.repo.signature(sale)
        if original is None:
            return Evidence.INCOMPLETE
        return self.repo.observe(sale, original)

    def start(
        self,
        baseline: "CancellationScan",
        receipt: Receipt,
        pending: Optional[Pending],
        *,
        intervening: Iterable["CancellationScan"] = (),
    ):
        """Bracket first appearance, optionally before the job is available.

        The sale can precede the file. Every intervening scan must show
        the same unlinked original once it appears, without competing claims.
        An unassigned watch must gain a verified pending job on the next
        observation. Never backfill an already reversed sale.
        """
        sale = self._match(receipt)
        if sale is None:
            return None
        original = self.repo.signature(sale)
        if (
            original is None
            or self.repo.observe(sale, original) != Evidence.NO_LINK_OBSERVED
        ):
            return None
        pairs = _receipt_pairs(receipt)
        seen = False
        previous = baseline.sequence - 1
        prior: Set[tuple] = set()
        for scan in (baseline, *intervening):
            if (
                scan.repo.source != self.repo.source
                or scan.sequence != previous + 1
                or scan._names[receipt.filename.lower()]
                or scan._jobs["receipt", receipt.reference]
                or any(scan._pairs[pair] for pair in pairs)
            ):
                return None
            previous = scan.sequence
            if pending is None:
                prior.update(scan._jobs)
            elif any(scan._jobs[k] for k in self._identities(pending.job)):
                return None
            if scan.repo.has_slot(sale):
                if (
                    scan is baseline
                    or sale in scan._controlled
                    or scan._contacts.get(sale) != {receipt.contact_token}
                    or any(scan._sales.get(pair) != {sale} for pair in pairs)
                    or scan.repo.observe(sale, original) != Evidence.NO_LINK_OBSERVED
                ):
                    return None
                seen = True
            elif seen or any(scan._sales.get(pair) for pair in pairs):
                return None
        if previous + 1 != self.sequence:
            return None
        if pending is None:
            if self._jobs["receipt", receipt.reference]:
                return None
            prior.update(self._jobs)
        elif not self._unique_job(receipt, pending):
            return None
        return Watch(
            self.repo.source,
            self.sequence,
            receipt,
            sale,
            original,
            pending,
            prior_jobs=frozenset(prior) if pending is None else frozenset(),
        )

    def advance(self, watch: Watch, pending: Optional[Pending]) -> Watch:
        """Recheck the same order; missing or contradictory history latches a hold."""
        if watch.stage == Stage.HOLD:
            return watch
        held = replace(watch, stage=Stage.HOLD)
        if (
            watch.source != self.repo.source
            or watch.sequence + 1 != self.sequence
            or pending is None
            or not self._unique_job(watch.receipt, pending)
            or watch.prior_jobs.intersection(self._identities(pending.job))
            or self._match(watch.receipt) != watch.sale
        ):
            return held
        if watch.pending is not None and (
            pending.job != watch.pending.job
            or pending.revision < watch.pending.revision
        ):
            return held
        current = replace(
            watch, sequence=self.sequence, pending=pending, prior_jobs=frozenset()
        )
        evidence = self.repo.observe(watch.sale, watch.original)
        if evidence == Evidence.NO_LINK_OBSERVED and watch.stage == Stage.TRACKING:
            return current
        if evidence != Evidence.FINANCIAL_REVERSAL:
            return held
        peer = self.repo.reversal(watch.sale, watch.original)
        if (
            peer is None
            or peer[0] in self._controlled
            or len(self._contacts[peer[0]]) != 1
        ):
            return held
        (contact,) = self._contacts[peer[0]]
        if watch.stage == Stage.TRACKING:
            return replace(
                current, stage=Stage.RECHECK, peer=peer, peer_contact=contact
            )
        if watch.peer != peer or watch.peer_contact != contact:
            return held
        return replace(current, stage=Stage.WOULD_CANCEL)
