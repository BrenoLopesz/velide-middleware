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
    assert [effect["type"] for effect in restarted.pending()] == (["START_ROUTE", "RESET_DELIVERY"] if attempted else [])
    with restarted.transaction() as db:
        assert db.execute(
            "SELECT state FROM IntegrationEffect JOIN IntegrationSuperseded USING(effect_key) WHERE effect_key=?",
            (original["effectKey"],)).fetchone() == ("inflight" if attempted else "pending",)
    connector = Mock()
    if attempted:
        connector.verify_effect.return_value = None
        with pytest.raises(RecoveryBlocked, match="matching receipt"):
            restarted.dispatch(connector)
        connector.apply_effect.assert_not_called()
        connector.verify_effect.return_value = True
    restarted.dispatch(connector)
    assert [c.args[0]["type"] for c in connector.apply_effect.call_args_list] == (["RESET_DELIVERY"] if attempted else [])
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


def failed(cut, route="new-route", current=True):
    value = waiting(cut, "ABORT", current)
    value["logisticsCorrection"]["routeId"] = route
    return dict(value, requeuedAttempts=[dict(routeId=route, sequence=cut)])


def test_all_requeues_fence_old_sales_on_empty_page_and_retry_supersedes_reset(tmp_path):
    store = setup(tmp_path)
    first = dict(event(2, effect_type="START_ROUTE"), routeId="first")
    second = event(5, effect_type="START_ROUTE")
    run(store, snapshot("6", state(status="IN_TRANSIT"), [first, second]))
    current = failed("7")
    current["requeuedAttempts"].append(dict(routeId="first", sequence="3"))
    run(store, snapshot("7", current))
    assert [e["type"] for e in store.pending()] == ["RESET_DELIVERY"]
    store = RecoveryStore(store.path, *store.scope)
    current["logisticsCorrection"]["current"] = False
    current.update(status="COMPLETED", execution=dict(routeId="retry", executionId="last"))
    retry = [dict(event(n, effect_type=t), routeId="retry", executionId="last")
             for n, t in [(8, "START_ROUTE"), (9, "COMPLETE_DELIVERY")]]
    run(store, snapshot("10", current, retry))
    run(store, snapshot("10", current))
    assert [e["sourceEventId"] for e in store.pending()] == ["event-8", "event-9"]
    connector = Mock()
    store.dispatch(connector)
    run(store, snapshot("11", current))
    store.dispatch(connector)
    assert connector.apply_effect.call_count == 2


@pytest.mark.parametrize("committed", [False, True])
def test_original_departure_restored_across_pages_after_requeue_and_later_decision(tmp_path, committed):
    store = setup(tmp_path)
    start = event(3, effect_type="START_ROUTE")
    run(store, snapshot("4", state(status="IN_TRANSIT"), [start]))
    original, = store.pending()
    if committed:
        store.dispatch(Mock())
    run(store, snapshot("5", failed("5")))
    after = dict(waiting("6", "UNDO", False), status="INDETERMINATE", outcomeReconciliationId="decision")
    after["logisticsCorrection"]["status"] = "IN_TRANSIT"
    src = snapshot("8", after, [event(7, administrative=True)])
    src.history["d"].insert(0, page([start], "restore", False, "8", after))
    run(store, src)
    store = RecoveryStore(store.path, *store.scope)
    run(store, snapshot("9", after))
    assert store.pending() == ([] if committed else [original])


@pytest.mark.parametrize("confirmed_start,confirmed_reset", [(False, False), (False, True), (True, False), (True, True)])
def test_current_undo_and_restoration_share_one_original_departure(tmp_path, confirmed_start, confirmed_reset):
    store = setup(tmp_path)
    start = event(3, effect_type="START_ROUTE")
    connector = Mock()
    if confirmed_start:
        run(store, snapshot("4", state(status="IN_TRANSIT"), [start]))
        store.dispatch(connector)
    run(store, snapshot("5", failed("5")))
    if confirmed_reset:
        store.dispatch(connector)
    after = dict(waiting("6"), status="IN_TRANSIT", execution=dict(
        state()["execution"], action="ROUTE_STARTED", eventId="event-3", archiveSequence="3",
        courierId="courier-new", startedAt=start["effects"][0]["occurredAt"]))
    after["logisticsCorrection"]["status"] = "IN_TRANSIT"
    run(store, snapshot("6", after, [start]))
    run(store, snapshot("7", after))
    store.dispatch(connector)
    connector.verify_effect.assert_not_called()
    expected = ["event-3"] if confirmed_start else []
    if confirmed_reset:
        expected.append("5")
    if not confirmed_start:
        expected.append("event-3")
    elif confirmed_reset:
        expected.append("6")
    assert [c.args[0]["sourceEventId"] for c in connector.apply_effect.call_args_list] == expected
    assert not store.pending()


def test_missing_courier_before_erp_transaction_needs_no_receipt_after_requeue(tmp_path):
    from connectors.farmax.farmax_delivery_updater import FarmaxDeliveryUpdater
    store = setup(tmp_path)
    run(store, snapshot("4", state(status="IN_TRANSIT"), [event(3, effect_type="START_ROUTE")]))
    repository = Mock()
    repository.verify_integration_effect.return_value = None
    store.dispatch(FarmaxDeliveryUpdater(repository, None, store.path))
    repository.apply_integration_effect.assert_not_called()
    assert store.outstanding_sales()["1"]["state"] == "pending"
    run(store, snapshot("5", failed("5")))
    connector = Mock()
    store.dispatch(connector)
    connector.verify_effect.assert_not_called()
    assert [c.args[0]["type"] for c in connector.apply_effect.call_args_list] == ["RESET_DELIVERY"]


@pytest.mark.parametrize("attempts", [None, [{}], [{"routeId": "old", "sequence": "9"}],
                                      [{"routeId": "old", "sequence": "4"}] * 2])
def test_malformed_attempts_hold_the_sale_without_advancing(tmp_path, attempts):
    store = setup(tmp_path)
    run(store, snapshot("4", state(), [event(3, effect_type="START_ROUTE")]))
    with pytest.raises(RecoveryBlocked):
        run(store, snapshot("5", dict(state(), requeuedAttempts=attempts)))
    assert store.execution_cursor("d") == "end-4"
    connector = Mock()
    RecoveryStore(store.path, *store.scope).dispatch(connector)
    connector.apply_effect.assert_not_called()


def test_legacy_review_consumes_all_pinned_requeues(tmp_path):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    failed_state = failed("5")
    prior = event(1, effect_type="START_ROUTE")
    value["mappings"][0]["legacyEvents"] = [dict(event=prior, disposition="PENDING", evidence=EVIDENCE)]
    assert asyncio.run(LegacyUpgrade(store, snapshot("5", failed_state)).apply(value))
    assert [e["type"] for e in store.pending()] == ["RESET_DELIVERY"]


def test_refused_legacy_history_suspends_existing_work_across_restart(tmp_path):
    from unittest.mock import AsyncMock
    from services.integration_recovery import MappingUnavailable
    store = setup(tmp_path)
    run(store, snapshot("4", state(status="IN_TRANSIT"), [event(3, effect_type="START_ROUTE")]))
    src = snapshot("5", failed("5"))
    src.history_entity_events = AsyncMock(side_effect=MappingUnavailable("Stop requeue evidence unavailable"))
    with pytest.raises(MappingUnavailable):
        asyncio.run(LegacyUpgrade(store, src).apply(manifest(store)))
    restarted = RecoveryStore(store.path, *store.scope)
    connector = Mock()
    restarted.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert restarted.execution_cursor("d") == "end-4"
    run(restarted, snapshot("5", failed("5")))
    restarted.dispatch(connector)
    assert [c.args[0]["type"] for c in connector.apply_effect.call_args_list] == ["RESET_DELIVERY"]


@pytest.mark.parametrize("number", [1, 3])
def test_reviewed_nonapplication_releases_only_the_restored_uncertain_start(tmp_path, number):
    store = setup(tmp_path, baseline=False)
    asyncio.run(LegacyUpgrade(store, snapshot("2", state(status="PENDING"))).apply(manifest(store)))
    start = event(number, effect_type="START_ROUTE")
    run(store, snapshot("4", state(status="IN_TRANSIT"), [start]))
    connector = Mock()
    connector.apply_effect.side_effect = OSError("lost reply")
    with pytest.raises(OSError):
        store.dispatch(connector)
    run(store, snapshot("5", failed("5")))
    after = dict(waiting("6", "UNDO", False), status="INDETERMINATE", outcomeReconciliationId="decision")
    after["logisticsCorrection"]["status"] = "IN_TRANSIT"
    run(store, snapshot("7", after, [start]))
    connector = Mock()
    connector.verify_effect.return_value = None
    with pytest.raises(RecoveryBlocked, match="matching receipt"):
        store.dispatch(connector)
    value = manifest(store)
    value["migrationId"] = "reviewed-nonapplication"
    value["mappings"][0]["legacyEvents"] = [dict(event=start, disposition="PENDING", evidence=EVIDENCE)]
    asyncio.run(LegacyUpgrade(store, snapshot("8", after)).apply(value))
    store.dispatch(connector)
    assert [call.args[0]["sourceEventId"] for call in connector.apply_effect.call_args_list] == [f"event-{number}"]
    assert store.baselines() == {"d": "2"}


def test_review_cannot_create_post_baseline_writes(tmp_path):
    store = setup(tmp_path, baseline=False)
    asyncio.run(LegacyUpgrade(store, snapshot("2", state(status="PENDING"))).apply(manifest(store)))
    value = manifest(store)
    value["migrationId"] = "invalid"
    value["mappings"][0]["legacyEvents"] = [
        dict(event=event(3, effect_type="START_ROUTE"), disposition="PENDING", evidence=EVIDENCE)]
    with pytest.raises(RecoveryBlocked, match="Missing post-baseline"):
        asyncio.run(LegacyUpgrade(store, snapshot("4", state())).apply(value))
    assert not store.pending()
