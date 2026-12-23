"""Corrections may be newer than a stored gesture, or older than the cursor."""
import asyncio
from unittest.mock import Mock

import pytest

from services.integration_recovery import (
    CorrectionReviewRequired, JointRecovery, RecoveryBlocked, RecoveryStore,
)
from services.legacy_upgrade import LegacyUpgrade
from test_legacy_upgrade import EVIDENCE, manifest, source
from test_operation_recovery import event, page, setup, state


def snapshot(cut, current, events=()):
    src = source()
    src.admin = [page([], frontier=cut, cursor="admin-" + cut)]
    src.history["d"] = [page(list(events), frontier=cut, current=current, cursor="end-" + cut)]
    return src


def waiting(cut, direction="UNDO", current=True):
    return dict(state(status="PENDING"), execution=None, logisticsCorrection=dict(
        sequence=cut, direction=direction, status="PENDING", current=current,
        routeId=None if direction == "REOPEN" else "new-route"))


def run(store, src):
    return asyncio.run(JointRecovery(store, src).run())


@pytest.mark.parametrize("attempted", [False, True])
def test_undo_fences_an_unapplied_or_uncertain_departure_without_faking_a_receipt(tmp_path, attempted):
    store = setup(tmp_path)
    start = event(3, effect_type="START_ROUTE")
    run(store, snapshot("4", state(status="IN_TRANSIT"), [start]))
    original, = store.pending()
    if attempted:
        connector = Mock()
        connector.apply_effect.side_effect = OSError("lost reply")
        with pytest.raises(OSError):
            store.dispatch(connector)
    run(store, snapshot("5", waiting("5")))
    restarted = RecoveryStore(store.path, *store.scope)
    run(restarted, snapshot("6", waiting("5")))
    assert [effect["type"] for effect in restarted.pending()] == (["RESET_DELIVERY"] if attempted else [])
    with restarted.transaction() as db:
        assert db.execute(
            "SELECT state FROM IntegrationEffect JOIN IntegrationSuperseded USING(effect_key) WHERE effect_key=?",
            (original["effectKey"],)).fetchone() == ("inflight" if attempted else "pending",)
    restarted.dispatch(Mock())
    assert restarted.outstanding_sales() == {}


@pytest.mark.parametrize("disposition", ["APPLY", "PRESERVE"])
def test_advanced_checkpoint_requires_specific_review_and_fences_the_old_outbox(tmp_path, disposition):
    store = setup(tmp_path)
    previous = dict(state(status="PENDING"), execution=None)
    run(store, snapshot("7", previous, [event(3, effect_type="START_ROUTE")]))
    # The old consumer checkpointed waiting while leaving an obsolete start.
    corrected = waiting("6")
    with pytest.raises(CorrectionReviewRequired, match="at 6"):
        run(store, snapshot("8", corrected))
    assert store.head()[2] == "7" and store.execution_cursor("d") == "end-7"
    store = RecoveryStore(store.path, *store.scope)
    connector = Mock()
    with pytest.raises(CorrectionReviewRequired):
        store.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert store.outstanding_sales()["1"]["kind"] == "CORRECTION_REVIEW"
    value = manifest(store)
    decision = dict(sequence="5", disposition=disposition, evidence=EVIDENCE)
    value["mappings"][0]["correctionReview"] = decision
    with pytest.raises(RecoveryBlocked, match="no longer current"):
        asyncio.run(LegacyUpgrade(store, snapshot("8", corrected)).apply(value))
    decision["sequence"] = "6"
    assert asyncio.run(LegacyUpgrade(store, snapshot("8", corrected)).apply(value))
    assert not asyncio.run(LegacyUpgrade(store, snapshot("8", corrected)).apply(value))
    assert store.execution_cursor("d") == "end-8"
    run(store, snapshot("9", corrected))
    store.dispatch(connector)
    expected = ["RESET_DELIVERY"] if disposition == "APPLY" else []
    assert [call.args[0]["type"] for call in connector.apply_effect.call_args_list] == expected
    assert not store.pending()


def test_reopening_cannot_replace_a_later_genuine_trip_or_repeat_after_ack(tmp_path):
    store = setup(tmp_path)
    run(store, snapshot("4", dict(state(status="INDETERMINATE", provenance="group"), execution=None)))
    assert not store.pending()
    run(store, snapshot("5", waiting("5", "REOPEN")))
    reset, = store.pending()
    assert reset["type"] == "RESET_DELIVERY" and "occurredAt" not in reset
    store.dispatch(Mock())
    active = dict(waiting("5", "REOPEN", False), status="IN_TRANSIT", execution=state()["execution"])
    run(store, snapshot("8", active, [event(7, effect_type="START_ROUTE")]))
    start, = store.pending()
    assert start["sourceEventId"] == "event-7"
    store.dispatch(Mock())
    run(store, snapshot("9", active))
    assert not store.pending()


def test_completion_correction_requires_an_ordered_recorded_trip(tmp_path):
    store = setup(tmp_path)
    invalid = dict(state(), logisticsCorrection=dict(
        sequence="6", direction="REDO", routeId="new-route", status="COMPLETED", current=True))
    with pytest.raises(RecoveryBlocked, match="recorded trip"):
        run(store, snapshot("6", invalid))
    assert store.execution_cursor("d") is None and not store.pending()
