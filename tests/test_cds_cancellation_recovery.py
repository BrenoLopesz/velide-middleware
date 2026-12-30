"""Exercise journal decisions with a single fictional row and no database."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from api.sync_journal import SyncJournal


class Recovery:
    """Model only the selected parameters and predicates used by these tests."""

    def __init__(self, monkeypatch):
        self.journal = j = object.__new__(SyncJournal)
        j.scope = "example|CDS|merchant|connection"
        j.ownership = j.farmax_dispatch = None
        j._farmax_holds = set()
        j.diagnostics = False
        self.row = dict(
            internal_id="receipt",
            cancellation="NONE",
            cancellation_request_id=None,
            cancellation_evidence=None,
            source_review=None,
            external_id="delivery",
            job_id="job",
            attempts=0,
            delete_attempts=0,
            submission="IMPORTED",
            dispatch_state=None,
            remote_revision=None,
            remote_state=None,
            authority_conflict_revision=None,
        )
        self.receipts = set()
        self.dirty = False
        db = Mock()
        db._get_conn.return_value.execute.side_effect = self.execute
        db.get_delivery_by_internal_id.return_value = ("delivery", "PENDING")
        j._db = lambda: nullcontext(db)
        j._rows = self.rows
        monkeypatch.setattr("api.sync_journal.address_cases.observe", Mock())

    def rows(self, conn, sql, args=()):
        if "retry_at<=" in sql and (
            self.row["cancellation"] != "REQUESTED"
            or self.row["submission"] == "TERMINAL"
        ):
            return []
        return [self.row.copy()]

    def execute(self, sql, args):
        cursor = Mock()
        cursor.fetchone.return_value = None
        row = self.row
        if "SELECT remote_revision,external_id" in sql:
            cursor.fetchone.return_value = row["remote_revision"], row["external_id"]
        elif "SET cancellation_request_id=?,cancellation_evidence=?" in sql:
            row["cancellation_request_id"], row["cancellation_evidence"] = args[:2]
        elif "SET submission=?,cancellation=?" in sql:
            row["submission"], row["cancellation"] = args[:2]
            row["job_id"] = args[3] or row["job_id"]
            row["remote_state"], row["remote_revision"] = args[5:7]
        elif "SET attempts=attempts+1" in sql:
            row["attempts"] += 1
        elif "INSERT OR IGNORE INTO SyncCancellationReceipts" in sql:
            self.receipts.add(args[:4])
        elif "FROM SyncCancellationReceipts" in sql:
            if "UNION ALL" in sql:
                if self.dirty or any(key[:3] == args[2:] for key in self.receipts):
                    cursor.fetchone.return_value = (1,)
            elif (*args, "SUPERSEDED") in self.receipts:
                cursor.fetchone.return_value = (1,)
        return cursor

    def receive(self, revision="7", disposition="REQUESTED", request="server", **kw):
        state = dict(
            found=True,
            externalOrderId="receipt",
            jobId="job",
            deliveryId="delivery",
            deliveryStatus="PENDING",
            cancellation=disposition,
            cancellationRequestId=request,
            deleted=False,
            revision=revision,
        )
        state.update(kw)
        self.journal.native_states([state], farmax=False)

    def claim(self):
        return self.journal.claim(native=True)


@pytest.fixture
def recovery(monkeypatch):
    return Recovery(monkeypatch)


@pytest.mark.parametrize("request_id", ["server", "legacy"])
def test_exact_request_after_local_loss_then_reopen(recovery, request_id):
    r = recovery
    request = request_id
    r.receive(request=request, deliveryStatus="IN_TRANSIT")
    attempt = r.claim()
    assert attempt["operation"] == "DELETE"
    assert attempt["cancellation_request_id"] == request
    assert attempt["cancellation_evidence"] == "RECOVERED_UNKNOWN"
    assert r.journal.dispatch_is_current("receipt", attempt["attempts"], "DELETE")
    r.receive("8", "SUPERSEDED", request)
    assert r.row["cancellation"] == "NONE"
    assert r.row["cancellation_request_id"] == request
    assert r.row["attempts"] > attempt["attempts"]
    assert (r.journal.scope, "receipt", request, "SUPERSEDED") in r.receipts
    assert not r.journal.cancelled("receipt", attempt["attempts"], request)
    assert not r.journal.cancellation_superseded(
        "receipt", attempt["attempts"], request
    )
    assert not r.journal.dispatch_is_current("receipt", attempt["attempts"], "DELETE")
    assert r.claim() is None
    for revision in ("7", "8", "9"):
        r.receive(revision, request=request)
        assert r.row["cancellation"] == "NONE"
        assert r.claim() is None
    assert r.journal.cancel("receipt") is None


def test_first_read_already_superseded_and_late_request(recovery):
    r = recovery
    r.receive(disposition="SUPERSEDED")
    assert r.claim() is None
    r.receive("8")
    assert r.row["cancellation_request_id"] == "server"
    assert r.row["cancellation"] == "NONE"
    assert r.claim() is None


@pytest.mark.parametrize("request_id", [None, "", "  ", 5, "x" * 201])
def test_unknown_request_never_falls_back_to_legacy(recovery, request_id):
    recovery.receive(request=request_id)
    assert recovery.row["cancellation"] == "CONFLICT"
    assert recovery.row["cancellation_request_id"] is None
    assert recovery.claim() is None


@pytest.mark.parametrize("request_id", [None, "legacy"])
def test_upgrade_without_known_remote_receipt_is_held(recovery, request_id):
    recovery.row.update(cancellation="REQUESTED", cancellation_request_id=request_id)
    assert recovery.claim() is None
    recovery.receive(disposition="NONE", request=None)
    assert recovery.row["cancellation"] == "CONFLICT"
    assert recovery.claim() is None


@pytest.mark.parametrize(
    "changes",
    [
        {"request": "different"},
        {"request": None, "disposition": "NONE"},
        {"jobId": "different"},
        {"disposition": "CONFLICT"},
        {"disposition": "ACKNOWLEDGED"},
    ],
)
def test_new_contradiction_preserves_id_and_fences_old_worker(recovery, changes):
    r = recovery
    r.receive()
    attempt = r.claim()
    r.receive("8", **changes)
    assert r.row["cancellation_request_id"] == "server"
    assert r.row["job_id"] == "job"
    assert r.row["cancellation"] == "CONFLICT"
    assert not r.journal.cancelled("receipt", attempt["attempts"], "server")
    assert r.claim() is None
    with pytest.raises(ValueError, match="cancelamento"):
        r.journal.retry_work("receipt")


def test_local_evidence_survives_remote_receipt_and_ack(recovery):
    r = recovery
    r.row.update(
        cancellation="REQUESTED",
        cancellation_request_id="local",
        cancellation_evidence="retained",
    )
    r.receive(disposition="NONE", request=None)
    assert r.claim()["cancellation_request_id"] == "local"
    r.receive("8", request="local")
    assert r.claim()["cancellation_evidence"] == "retained"
    r.receive("9", "ACKNOWLEDGED", "local", deliveryStatus="CANCELLED")
    assert (r.journal.scope, "receipt", "local", "ACKNOWLEDGED") in r.receipts
    assert r.row["submission"] == "TERMINAL"
    assert r.claim() is None


def test_review_dirty_feed_and_consumed_receipt_stop_claim_and_preflight(recovery):
    r = recovery
    r.receive()
    attempt = r.claim()

    def blocked():
        assert not r.journal.dispatch_is_current(
            "receipt", attempt["attempts"], "DELETE"
        )
        assert r.claim() is None

    r.row["source_review"] = "conflict"
    blocked()
    r.row["source_review"] = None
    r.dirty = True
    blocked()
    r.dirty = False
    r.receipts.add((r.journal.scope, "receipt", "server", "ACKNOWLEDGED"))
    blocked()


@pytest.mark.parametrize(
    "changes",
    [
        {"heldAt": "held"},
        {"code": "UNRESOLVED_HISTORY"},
        {"deliveryStatus": "COMPLETED"},
        {"deliveryStatus": "INDETERMINATE"},
        {"deliveryStatus": None},
        {"retainedOutcome": "UNKNOWN"},
    ],
)
def test_incompatible_remote_delivery_stops_recovered_retry(recovery, changes):
    recovery.receive(**changes)
    assert recovery.claim() is None


def test_lost_ownership_prevents_claim_and_stops_existing_worker(recovery):
    r = recovery
    r.receive()
    attempt = r.claim()
    r.journal.ownership = Mock()
    r.journal.ownership.registry.receipts.return_value = ()
    r.journal.ownership.registry.owned_ids.return_value = set()
    r.journal.ownership.executable.return_value = False
    assert r.claim() is None
    assert not r.journal.dispatch_is_current("receipt", attempt["attempts"], "DELETE")
