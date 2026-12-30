"""Index one immutable, already decoded sales snapshot for offline review."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Optional, Tuple


@dataclass(frozen=True, repr=False)
class Source:
    scope: str
    incarnation: str
    period: str  # YYYYMM

    def __post_init__(self):
        if not self.scope.strip() or not self.incarnation.strip():
            raise ValueError("Missing source binding")
        if len(self.period) != 6 or not self.period.isascii():
            raise ValueError("Invalid period")
        datetime.strptime(self.period, "%Y%m")


@dataclass(frozen=True, repr=False)
class SaleKey:
    clock: datetime  # source wall time
    number: str

    def slot(self, number):
        return self.clock.date(), number


@dataclass(frozen=True, repr=False)
class LineKey:
    sale: SaleKey
    position: int
    identity: bytes  # complete opaque source line key


@dataclass(frozen=True, repr=False)
class SaleFacts:
    declared_units: int  # same fixed-point scale as Line.units
    related: Optional[str]
    ordinary_delivery: bool
    kind: str
    marker: str
    returned: bool
    tenders: Tuple[int, ...]
    total: int
    payment_changed: Optional[bool] = None


@dataclass(frozen=True, repr=False)
class DeliveryControl:
    """Optional joined observation for position one, in source wall time.

    Use naive, minute-resolution clocks. Omit the observation if a clock
    is partial, ambiguous or undecodable. A missing closing time here means
    the source explicitly had an empty closing clock.
    """

    flag: str
    departed: datetime
    closed: Optional[datetime]


@dataclass(frozen=True, repr=False)
class Line:
    key: LineKey
    facts: SaleFacts
    units: int
    item: bytes  # product and line values; exclude sale-specific fields
    pending_update: bool
    control: Optional[DeliveryControl] = None
    contact_token: Optional[bytes] = None  # opaque equality token for offline matching


@dataclass(frozen=True, repr=False)
class Detail:
    key: LineKey
    movement: str
    pending_update: bool


@dataclass(frozen=True, repr=False)
class Snapshot:
    source: Source
    lines: Tuple[Line, ...]
    details: Tuple[Detail, ...]


class Evidence(str, Enum):
    MISSING = "MISSING"
    INCOMPLETE = "INCOMPLETE"
    AMBIGUOUS = "AMBIGUOUS"
    UNRESOLVED = "UNRESOLVED"
    NO_LINK_OBSERVED = "NO_LINK_OBSERVED"
    FINANCIAL_REVERSAL = "FINANCIAL_REVERSAL"
    DELIVERY_FLAG_CLEARED = "DELIVERY_FLAG_CLEARED"


@dataclass(frozen=True, repr=False)
class Original:
    """Stable fields from the retained sale, excluding mutable links."""

    lines: Tuple[Tuple[int, bytes, bytes, int], ...]
    tenders: Tuple[int, ...]
    total: int
    kind: str

    @classmethod
    def capture(cls, lines: Tuple[Line, ...]):
        facts = lines[0].facts
        entries = sorted(
            (x.key.position, x.key.identity, x.item, x.units) for x in lines
        )
        return cls(tuple(entries), facts.tenders, facts.total, facts.kind)

    def basket(self):
        return sorted((item, units) for _, _, item, units in self.lines)


@dataclass(frozen=True, repr=False)
class Sale:
    facts: SaleFacts
    movement: str
    signature: Original


def _sale(lines, details):
    first = lines[0]
    positions = {line.key.position for line in lines}
    if 1 not in positions or len(positions) != len(lines):
        return None
    # Gaps in item numbering are allowed. Check the writer's total even
    # when both files agree on an incomplete subset of the original lines.
    if sum(line.units for line in lines) != first.facts.declared_units:
        return None
    movement = details[first.key].movement
    for line in lines:
        detail = details[line.key]
        if (
            line.pending_update is not False
            or detail.pending_update is not False
            or line.facts.ordinary_delivery is not first.facts.ordinary_delivery
            or line.facts.returned is not first.facts.returned
            or line.facts.payment_changed is not first.facts.payment_changed
            or line.facts != first.facts
            or movement != detail.movement
        ):
            return None
    return Sale(first.facts, movement, Original.capture(tuple(lines)))


def _wall_minute(value):
    return (
        isinstance(value, datetime)
        and value.tzinfo is None
        and value.second == value.microsecond == 0
    )


def _number(value):
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) == 6
        and value != "000000"
    )


def _index(rows):
    result = {}
    for row in rows:
        identity = row.key.identity
        if type(identity) is not bytes or not identity or identity in result:
            raise ValueError("Invalid or duplicate source line key")
        result[identity] = row
    return result


class CdsRepository:
    """A single period. Structural checks cannot certify a transaction."""

    consistency = "UNVERIFIED"

    def __init__(self, snapshot: Snapshot):
        self._source = snapshot.source
        primary = _index(snapshot.lines)
        secondary = _index(snapshot.details)
        if primary.keys() != secondary.keys():
            raise ValueError("Source line sets disagree")
        groups = defaultdict(list)
        details = {}
        self._slots = defaultdict(set)
        self._incoming = defaultdict(set)
        for identity, line in primary.items():
            key = line.key
            sale = key.sale
            facts = line.facts
            if (
                secondary[identity].key != key
                or sale.clock.tzinfo is not None
                or sale.clock.strftime("%Y%m") != self._source.period
                or not _number(sale.number)
                or (facts.related is not None and not _number(facts.related))
                or type(key.position) is not int
                or key.position <= 0
                or type(line.units) is not int
                or line.units <= 0
                or type(line.item) is not bytes
                or not line.item
                or type(facts.declared_units) is not int
                or type(facts.total) is not int
                or type(facts.tenders) is not tuple
                or any(type(t) is not int or t < 0 for t in facts.tenders)
            ):
                raise ValueError("Invalid sales snapshot")
            groups[sale].append(line)
            details[key] = secondary[identity]
            # Include inconsistent and out-of-scope movements in collision
            # checks. Filtering them first can create false uniqueness.
            self._slots[sale.slot(sale.number)].add(sale)
            if facts.related:
                self._incoming[sale.slot(facts.related)].add(sale)
        self._sales = {k: _sale(v, details) for k, v in groups.items()}
        self._departures = {}
        self._closures = {}
        for sale_key, rows in groups.items():
            heads = [row for row in rows if row.key.position == 1]
            if len(heads) != 1:
                continue
            head = heads[0]
            control = head.control
            if (
                control is None
                or not _wall_minute(control.departed)
                or control.departed < sale_key.clock.replace(second=0, microsecond=0)
                or any(row.control is not None for row in rows if row is not head)
            ):
                continue
            if control.flag == "S" and control.closed is None:
                self._departures[sale_key] = control.departed
            elif (
                control.flag == "N"
                and head.facts.ordinary_delivery is False
                and control.closed is not None
                and _wall_minute(control.closed)
                and control.closed >= control.departed
            ):
                # Only the selected line changes its flag. Recheck the entire
                # group with that one difference removed, in a separate view.
                # Never use this view to qualify a financial reversal.
                restored = replace(
                    head, facts=replace(head.facts, ordinary_delivery=True)
                )
                candidate = _sale(
                    [restored if row is head else row for row in rows], details
                )
                if candidate is not None:
                    self._closures[sale_key] = (control.departed, candidate)

    @property
    def source(self):
        return self._source

    def signature(self, key: SaleKey) -> Optional[Original]:
        sale = self._sales.get(key)
        return sale.signature if sale else None

    def has_slot(self, key: SaleKey) -> bool:
        slot = key.slot(key.number)
        return slot in self._slots or slot in self._incoming

    def reversal(self, key: SaleKey, retained: Original):
        """Pin the precise counter-movement for an independent recheck."""
        if self.observe(key, retained) != Evidence.FINANCIAL_REVERSAL:
            return None
        (peer,) = self._incoming[key.slot(key.number)]
        return peer, self.signature(peer)

    def observe(self, key: SaleKey, retained: Original) -> Evidence:
        """Inspect an existing historical association; never choose a job."""
        if key not in self._sales:
            return Evidence.MISSING
        original = self._sales[key]
        if original is None or original.signature != retained:
            return Evidence.INCOMPLETE
        slot = key.slot(key.number)
        if len(self._slots[slot]) != 1:
            return Evidence.AMBIGUOUS
        facts = original.facts
        # A payment change can link two movements before a replacement
        # appears. Absence of a replacement cannot rule out a correction.
        if (
            facts.ordinary_delivery is not True
            or facts.payment_changed is not False
            or facts.returned is not False
            or facts.marker != "N"
            or facts.kind not in ("1", "4")
        ):
            return Evidence.UNRESOLVED
        inbound = self._incoming.get(slot)
        if facts.related is None:
            if not inbound and original.movement == "V":
                return Evidence.NO_LINK_OBSERVED
            return Evidence.UNRESOLVED
        target = key.slot(facts.related)
        peers = self._slots.get(target)
        if not peers:
            return Evidence.INCOMPLETE
        if len(peers) != 1 or inbound != peers:
            return Evidence.AMBIGUOUS
        if self._incoming.get(target) != {key}:
            return Evidence.AMBIGUOUS
        (peer,) = peers
        reverse = self._sales[peer]
        if reverse is None:
            return Evidence.INCOMPLETE
        other = reverse.facts
        if (
            peer.clock > key.clock
            and other.related == key.number
            and other.ordinary_delivery is True
            and other.payment_changed is False
            and other.kind == "7"
            and other.marker == "*"
            and other.returned is False
            and original.movement == reverse.movement == "c"
            and retained.basket() == reverse.signature.basket()
            and facts.tenders == other.tenders
            and len(facts.tenders) == 9
            and not any(facts.tenders[4:])
            and sum(facts.tenders) == facts.total == other.total > 0
        ):
            return Evidence.FINANCIAL_REVERSAL
        return Evidence.UNRESOLVED

    def compare(
        self, previous: "CdsRepository", key: SaleKey, retained: Original
    ) -> Evidence:
        """The caller supplies copy order. A flag change cannot certify an
        ERP action, publication boundary or the identity of a delivery trip.
        """
        if previous.source != self.source:
            return Evidence.UNRESOLVED
        closure = self._closures.get(key)
        slot = key.slot(key.number)
        if (
            closure is not None
            and previous._departures.get(key) == closure[0]
            and not self._incoming.get(slot)
            and len(self._slots[slot]) == 1
            and previous.observe(key, retained) == Evidence.NO_LINK_OBSERVED
            and previous._sales[key] == closure[1]
        ):
            return Evidence.DELIVERY_FLAG_CLEARED
        return self.observe(key, retained)
