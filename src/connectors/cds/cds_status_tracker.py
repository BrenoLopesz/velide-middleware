"""Correlate retained evidence without an ERP connection or journal writes."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional

from connectors.cds.cds_repository import (
    CdsRepository,
    Evidence,
    Original,
    SaleKey,
    Source,
)
from utils.source_identity import cds_file_identity


@dataclass(frozen=True, repr=False)
class Association:
    """Previously retained receipt and sale evidence, never inferred here."""

    source: Source
    sale: SaleKey
    original: Original
    filename: str
    receipt_time: datetime
    internal_id: str
    job_id: str


@dataclass(frozen=True, repr=False)
class Job:
    """Receipt-to-job evidence. A delivery may still be unassigned."""

    scope: str
    external_order_id: str
    job_id: str
    delivery_id: Optional[str] = None


def _receipt_name(name):
    return (
        isinstance(name, str)
        and name.lower().startswith("ent")
        and name.lower().endswith(".json")
        and not any(c in name for c in "/\\:\0")
    )


def retained_job(scope, profile, owner, order, state) -> Optional[Job]:
    """Cross-check copied owner, SyncOrders and scoped native state fields.

    The caller binds the native response to the requested merchant/scope.
    Never reconstruct a missing filename or substitute a UTC display time.
    """
    parts = scope.split("|")
    if len(parts) != 4 or parts[1] != "CDS" or not all(parts):
        return None
    name = owner.get("source_file")
    raw = order.get("source_receipt_raw")
    metadata = state.get("source")
    if (
        not profile
        or owner.get("profile") != profile
        or owner.get("conflict", True) is not None
        or not _receipt_name(name)
        or order.get("scope") != scope
        or order.get("source_review", True) is not None
        or not isinstance(raw, str)
        or state.get("found") is not True
        or not isinstance(metadata, dict)
        or metadata.get("connectionId") != parts[3]
    ):
        return None
    try:
        # Older Python versions require three or six fractional digits
        # in fromisoformat. The original receipt can carry hundredths.
        fmt = "%Y-%m-%dT%H:%M:%S"
        if "." in raw:
            fmt += ".%f"
        if raw.endswith("Z") or "+" in raw[19:] or "-" in raw[19:]:
            fmt += "%z"
        clock = datetime.strptime(raw, fmt)
    except ValueError:
        return None
    receipt = cds_file_identity(name, clock)
    job = order.get("job_id")
    delivery = order.get("external_id")
    if (
        receipt != owner.get("internal_id")
        or receipt != order.get("internal_id")
        or receipt != state.get("externalOrderId")
        or receipt != metadata.get("externalOrderId")
        or not isinstance(job, str)
        or not job.strip()
        or job != state.get("jobId")
        or "external_id" not in order
        or "deliveryId" not in state
        or delivery != state["deliveryId"]
        or (
            delivery is not None
            and (not isinstance(delivery, str) or not delivery.strip())
        )
    ):
        return None
    return Job(scope, receipt, job, delivery)


class CdsStatusTracker:
    """Return observations in input order. No ADD, CANCEL or active state."""

    def __init__(self, repository: CdsRepository):
        self._repository = repository

    def inspect(
        self,
        associations: Iterable[Association],
        jobs: Iterable[Job],
        *,
        previous: Optional[CdsRepository] = None,
    ):
        source = self._repository.source
        links = tuple(associations)
        sales = Counter(a.sale for a in links if a.source == source)
        receipts = Counter(a.internal_id for a in links)
        targets = Counter(a.job_id for a in links)
        states = [j for j in jobs if j.scope == source.scope]
        references = Counter(j.external_order_id for j in states)
        job_ids = Counter(j.job_id for j in states)
        deliveries = Counter(j.delivery_id for j in states if j.delivery_id)
        shared = {
            j.job_id for j in states if j.delivery_id and deliveries[j.delivery_id] > 1
        }
        pairs = {(j.external_order_id, j.job_id) for j in states}
        results = []
        for link in links:
            receipt, job = link.internal_id, link.job_id
            if (
                link.source != source
                or not job.strip()
                or not _receipt_name(link.filename)
                or cds_file_identity(link.filename, link.receipt_time) != receipt
                or link.receipt_time.replace(tzinfo=None) != link.sale.clock
                or (receipt, job) not in pairs
            ):
                results.append(Evidence.UNRESOLVED)
            elif (
                sales[link.sale] != 1
                or receipts[receipt] != 1
                or targets[job] != 1
                or references[receipt] != 1
                or job_ids[job] != 1
                or job in shared
            ):
                results.append(Evidence.AMBIGUOUS)
            elif previous is not None:
                results.append(
                    self._repository.compare(previous, link.sale, link.original)
                )
            else:
                results.append(self._repository.observe(link.sale, link.original))
        return tuple(results)
