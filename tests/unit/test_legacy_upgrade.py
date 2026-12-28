import asyncio
from copy import deepcopy
from unittest.mock import Mock
from unittest.mock import AsyncMock

import pytest

from services.integration_recovery import RecoveryStore, RecoveryBlocked
from services.legacy_upgrade import LegacyUpgrade, plan
from test_operation_recovery import Source, event, page, state, setup


EVIDENCE = dict(reviewer="Operator", reviewedAt="2026-10-01T12:00:00-03:00",
                reference="reviewed-export.csv", sha256="a" * 64)


def manifest(store):
    value = plan(store, "migration-1")
    value["installationId"] = "installation"
    for row in value["mappings"]:
        row.update(coverage="COMPLETE_THROUGH_BASELINE", baselineSequence="2",
                   evidence=deepcopy(EVIDENCE))
    return value


def source():
    value = Source()
    value.baselines = {}
    return value


def test_complete_inventory_atomic_upgrade_and_restart_idempotency(tmp_path):
    store = setup(tmp_path, ("d", "archived"), baseline=False)
    src = source()
    src.history["archived"] = [page([], current=state("archived", "PENDING"))]
    value = manifest(store)
    assert asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert store.baselines() == {"d": "2", "archived": "2"}
    assert store.execution_cursor("d") == "c4"
    assert store.head() == ("installation", None, None)  # Not an admin checkpoint.
    assert len(store.pending()) == 2
    restarted = RecoveryStore(store.path, "merchant", "Farmax", "branch")
    assert not asyncio.run(LegacyUpgrade(restarted, Mock()).apply(value))
    changed = deepcopy(value)
    changed["mappings"][0]["evidence"]["reference"] = "changed"
    with pytest.raises(RecoveryBlocked, match="reused"):
        asyncio.run(LegacyUpgrade(restarted, Mock()).apply(changed))


def test_last_mapping_failure_leaves_no_partial_baseline_or_effects(tmp_path):
    store = setup(tmp_path, ("d", "missing"), baseline=False)
    src = source()
    src.history["missing"] = [page([], current=None)]
    value = manifest(store)
    with pytest.raises(RecoveryBlocked, match="authoritative identity"):
        asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert store.baselines() == {} and store.pending() == []
    assert store.head() == (None, None, None)
    with pytest.raises(RecoveryBlocked, match="Unproven"):
        store.execution_cursor("d")
    retry = source()
    retry.history["missing"] = [page([], current=state("missing"))]
    assert asyncio.run(LegacyUpgrade(store, retry).apply(value))


@pytest.mark.parametrize("change", [
    lambda m: m["mappings"].clear(),
    lambda m: m["mappings"][0].update(evidence=None),
    lambda m: m["mappings"][0].update(coverage=None),
    lambda m: m["mappings"][0].update(baselineSequence="11"),
    lambda m: m["mappings"][0].update(coverage="NO_PRIOR_EFFECTS"),
    lambda m: m.update(installationId="other"),
    lambda m: m.update(scope=["other", "Farmax", "branch"]),
])
def test_incomplete_or_unreviewed_manifest_is_rejected(tmp_path, change):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    change(value)
    with pytest.raises(RecoveryBlocked):
        asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.baselines() == {} and store.pending() == []


def test_confirmed_pending_uncertain_legacy_effects_keep_distinct_obligations(tmp_path):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    value["mappings"][0]["baselineSequence"] = "5"
    value["mappings"][0]["legacyEvents"] = [
        dict(event=event(i, effect_type="START_ROUTE"), disposition=disposition, evidence=EVIDENCE)
        for i, disposition in [(1, "CONFIRMED"), (2, "UNCERTAIN"), (3, "PENDING")]
    ]
    src = source()
    src.history["d"] = [page([], current=state())]
    asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert len(store.pending()) == 2
    connector = Mock()
    connector.verify_effect.return_value = None
    with pytest.raises(RecoveryBlocked, match="Uncertain"):
        store.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert len(store.pending()) == 2
    connector.verify_effect.return_value = True
    store.dispatch(connector)
    assert store.pending() == []
    assert connector.apply_effect.call_count == 1


def test_existing_receipts_and_checkpoints_are_not_replayed_or_reset(tmp_path):
    store = setup(tmp_path, baseline=False)
    store.establish_execution_checkpoint("d", "previous-cursor", "installed-proof")
    e = event(3, effect_type="START_ROUTE")
    with store.transaction() as db:
        store.bind_installation(db, "installation")
        store.save_event(db, "installation", e)
        key = store.save_effect(db, "installation", "1", e, e["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (key,))
        db.execute("UPDATE IntegrationScope SET admin_cursor='admin-before',frontier='2'")
    value = manifest(store)
    src = source()
    asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert ("d", "previous-cursor", "10") in src.calls
    assert [e["type"] for e in store.pending()] == ["COMPLETE_DELIVERY"]
    assert store.head() == ("installation", "admin-before", "2")


def test_pruned_mapping_can_be_restored_only_with_reviewed_history(tmp_path):
    store = setup(tmp_path, deliveries=(), baseline=False)
    value = manifest(store)
    value["restoredMappings"] = [dict(deliveryId="d", internalId="1",
        coverage="COMPLETE_THROUGH_BASELINE", baselineSequence="2", evidence=EVIDENCE)]
    asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.mappings() == [("d", "1")]
    assert len(store.pending()) == 2


def test_unfinished_legacy_link_and_nonacceptance_resolutions_preserve_identity(tmp_path):
    store = setup(tmp_path, baseline=False)
    # Legacy intent predates local acknowledgement.
    with store.transaction() as db:
        db.execute("INSERT INTO IntegrationImportIntent VALUES('1','{}',NULL)")
    store.import_intent("2", {"address": "old"})
    value = manifest(store)
    value["imports"][0].update(resolution="LINK_EXISTING", evidence=EVIDENCE,
                              response=dict(id="d", createdAt="2026-10-01T13:00:00Z"))
    value["imports"][1].update(resolution="KNOWN_NOT_ACCEPTED", evidence=EVIDENCE,
        input=dict(merchantId="merchant", idempotencyKey="exact-reviewed-key",
                   createdAtIntent="2026-10-01T13:00:00Z", rawAddress="Original"))
    asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.modern_import_intent("1", {})[1]["id"] == "d"
    assert store.import_job("2") == (None, "UNSENT", None)
    assert store.pending_imports()[0][1]["input"]["idempotencyKey"] == "exact-reviewed-key"


def test_modern_pending_import_is_not_rewritten_by_legacy_upgrade(tmp_path):
    store = setup(tmp_path, baseline=False)
    frozen, _ = store.modern_import_intent("2", {"createdAtIntent": "2026-10-01T13:00:00Z"})
    store.accept_import_job("2", "modern-job")
    value = manifest(store)
    assert value["imports"] == []
    asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.import_job("2") == ("modern-job", "PENDING", None)
    assert store.pending_imports() == [("2", frozen)]


def test_concurrent_inventory_change_cannot_partially_commit_upgrade(tmp_path):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    src = source()
    original = src.history_entity_events

    async def changing(*args):
        store.modern_import_intent("new-order", {"createdAtIntent": "2026-10-01T13:00:00Z"})
        return await original(*args)

    src.history_entity_events = changing
    with pytest.raises(RecoveryBlocked, match="inventory changed"):
        asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert store.baselines() == {} and store.pending() == []


@pytest.mark.parametrize("stored_id", ["1", "1.0"])
@pytest.mark.parametrize("status", ["PENDING", "PROCESSING", "FAILED", "COMPLETED"])
def test_legacy_accepted_job_can_resume_in_every_durable_state(tmp_path, status, stored_id):
    store = setup(tmp_path, deliveries=("d",) if status == "COMPLETED" else (), baseline=False)
    with store.transaction() as db:
        db.execute("INSERT INTO IntegrationImportIntent VALUES(?,'{}',NULL)", (stored_id,))
    value = manifest(store)
    request = dict(merchantId="merchant", idempotencyKey="old-key",
                   createdAtIntent="2026-10-01T13:00:00Z", rawAddress="Original")
    value["imports"][0].update(resolution="RESUME_JOB", evidence=EVIDENCE, input=request, jobId="old-job")
    api = Mock()
    api.query = AsyncMock(return_value={"job": dict(
        id="old-job", merchantId="merchant", status=status, payload=request,
        createdAt="2026-10-01T13:01:00Z", result=dict(deliveryId="d"),
    )})
    asyncio.run(LegacyUpgrade(store, source(), api).apply(value))
    assert store.import_job("1")[0:2] == ("old-job", status)
    with store.transaction() as db:
        assert db.execute("SELECT variables FROM IntegrationLegacyImportOriginal").fetchone() == ("{}",)
    if status == "COMPLETED":
        assert store.modern_import_intent("1", {})[1]["id"] == "d"


def test_failure_after_sql_writes_rolls_back_all_upgrade_tables(tmp_path, monkeypatch):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    original = store.apply_projection

    def fail(*args):
        original(*args)
        raise OSError("injected crash before commit")

    monkeypatch.setattr(store, "apply_projection", fail)
    with pytest.raises(OSError):
        asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.head() == (None, None, None)
    assert store.pending() == [] and store.baselines() == {}
    with store.transaction() as db:
        for table in ("IntegrationEvent", "IntegrationProjection", "IntegrationExecution", "IntegrationUpgrade"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
    monkeypatch.setattr(store, "apply_projection", original)
    assert asyncio.run(LegacyUpgrade(store, source()).apply(value))


def test_numeric_legacy_identity_and_existing_effect_keys_survive_upgrade(tmp_path):
    store = setup(tmp_path, baseline=False)
    with store.transaction() as db:
        db.execute("UPDATE DeliveryMapping SET internal_delivery_id='1.0'")
        e = event(3, effect_type="START_ROUTE")
        key = store.save_effect(db, "installation", "1.0", e, e["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (key,))
    asyncio.run(LegacyUpgrade(store, source()).apply(manifest(store)))
    assert store.mappings() == [("d", "1.0")]
    assert [e["type"] for e in store.pending()] == ["COMPLETE_DELIVERY"]
    with pytest.raises(RecoveryBlocked, match="forbids"):
        store.modern_import_intent("1", {})


def test_minimal_old_schema_and_failed_schema_rebuild_are_restart_safe(tmp_path):
    import sqlite3
    path = str(tmp_path / "minimal.db")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE DeliveryMapping(external_delivery_id TEXT PRIMARY KEY,"
                   "internal_delivery_id TEXT UNIQUE,status TEXT CHECK(status IN ('ENTREGUE')))")
        db.execute("INSERT INTO DeliveryMapping VALUES('d','1','ENTREGUE')")
    migrated = RecoveryStore(path, "merchant", "Farmax", "branch")
    assert migrated.mappings() == [("d", "1")]
    unsupported = str(tmp_path / "unsupported.db")
    with sqlite3.connect(unsupported) as db:
        db.execute("CREATE TABLE DeliveryMapping(external_delivery_id TEXT PRIMARY KEY,"
                   "internal_delivery_id TEXT UNIQUE,status TEXT,custom_evidence TEXT)")
        db.execute("INSERT INTO DeliveryMapping VALUES('d','1','ENTREGUE','keep')")
    with pytest.raises(sqlite3.DatabaseError):
        RecoveryStore(unsupported, "merchant", "Farmax", "branch")
    with sqlite3.connect(unsupported) as db:
        assert db.execute("SELECT custom_evidence FROM DeliveryMapping").fetchone() == ("keep",)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='DeliveryMapping_old'").fetchall()


def test_old_completed_import_receipt_cannot_bypass_reviewed_mapping_upgrade(tmp_path):
    store = setup(tmp_path, deliveries=(), baseline=False)
    store.import_intent("1", {"address": "original"})
    receipt = dict(id="d", createdAt="2026-10-01T13:00:00Z")
    store.save_import_response("1", receipt)
    with pytest.raises(RecoveryBlocked, match="evidence-based"):
        store.modern_import_intent("1", {})
    value = manifest(store)
    value["restoredMappings"] = [dict(deliveryId="d", internalId="1",
        coverage="COMPLETE_THROUGH_BASELINE", baselineSequence="2", evidence=EVIDENCE)]
    value["imports"][0].update(resolution="LINK_EXISTING", evidence=EVIDENCE, response=receipt)
    asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.modern_import_intent("1", {})[1] == receipt
    assert len(store.pending()) == 2


def test_cli_plan_backs_up_original_and_respects_recovery_lock(tmp_path):
    import json
    import sqlite3
    from types import SimpleNamespace
    from filelock import FileLock, Timeout
    from reconciliation_upgrade import run
    store = setup(tmp_path, baseline=False)
    destination = str(tmp_path / "before-upgrade.db")
    args = SimpleNamespace(db=store.path, backup=destination, command="plan",
                           server=None, merchant="merchant", source="Farmax", branch="branch",
                           migration_id="cli-plan")
    result = asyncio.run(run(args))
    assert result["migrationId"] == "cli-plan"
    assert json.loads(json.dumps(result))["mappings"][0]["evidence"] is None
    with sqlite3.connect(destination) as db:
        assert db.execute("SELECT external_delivery_id FROM DeliveryMapping").fetchone() == ("d",)
    args.backup = None
    with FileLock(store.path + ".recovery.lock"):
        with pytest.raises(Timeout):
            asyncio.run(run(args))


def test_uncertain_old_writer_can_be_resolved_by_subsequent_reviewed_evidence(tmp_path):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    obligation = dict(event=event(1, effect_type="START_ROUTE"), disposition="UNCERTAIN", evidence=EVIDENCE)
    value["mappings"][0]["legacyEvents"] = [obligation]
    src = source()
    src.history["d"] = [page([], current=state())]
    asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert len(store.pending()) == 1
    resolved = manifest(store)
    resolved["migrationId"] = "verified-erp-investigation"
    resolved["mappings"][0]["legacyEvents"] = [
        dict(obligation, disposition="CONFIRMED", evidence=dict(EVIDENCE, reference="verified-erp-receipt"))
    ]
    src = source()
    src.history["d"] = [page([], current=state())]
    asyncio.run(LegacyUpgrade(store, src).apply(resolved))
    connector = Mock()
    store.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert store.pending() == []


def test_numeric_legacy_import_identity_can_be_reviewed_without_losing_original(tmp_path):
    store = setup(tmp_path, baseline=False)
    with store.transaction() as db:
        db.execute("UPDATE DeliveryMapping SET internal_delivery_id='1.0'")
        db.execute("INSERT INTO IntegrationImportIntent VALUES('1.0','{}',NULL)")
    value = manifest(store)
    receipt = dict(id="d", createdAt="2026-10-01T13:00:00Z")
    value["imports"][0].update(resolution="LINK_EXISTING", evidence=EVIDENCE, response=receipt)
    asyncio.run(LegacyUpgrade(store, source()).apply(value))
    assert store.modern_import_intent("1", {})[1] == receipt
    assert store.mappings() == [("d", "1.0")]
    with store.transaction() as db:
        assert db.execute(
            "SELECT internal_id,variables FROM IntegrationLegacyImportOriginal"
        ).fetchone() == ("1.0", "{}")


def test_ambiguous_legacy_import_aliases_are_rejected_before_upgrade(tmp_path):
    store = setup(tmp_path, deliveries=(), baseline=False)
    with store.transaction() as db:
        db.execute("INSERT INTO IntegrationImportIntent VALUES('1','{}',NULL)")
        db.execute("INSERT INTO IntegrationImportIntent VALUES('1.0','{}',NULL)")
    with pytest.raises(RecoveryBlocked, match="Ambiguous"):
        plan(store, "ambiguous")


@pytest.mark.parametrize("later_disposition", ["CONFIRMED", "UNCERTAIN"])
@pytest.mark.parametrize("earlier_type", ["START_ROUTE", "COMPLETE_DELIVERY"])
def test_upgrade_rejects_pending_write_before_later_applied_or_uncertain_effect(
    tmp_path, later_disposition, earlier_type,
):
    from services.legacy_upgrade import inventory

    store = setup(tmp_path, baseline=False)
    before = inventory(store)
    value = manifest(store)
    value["mappings"][0].update(baselineSequence="4", legacyEvents=[
        dict(event=event(3, effect_type=earlier_type), disposition="PENDING", evidence=EVIDENCE),
        dict(event=event(4, effect_type="COMPLETE_DELIVERY"),
             disposition=later_disposition, evidence=EVIDENCE),
    ])
    src = source()
    src.history["d"] = [page([], current=state())]
    with pytest.raises(RecoveryBlocked, match="Unsafe ERP effect order"):
        asyncio.run(LegacyUpgrade(store, src).apply(value))
    assert inventory(store) == before
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM IntegrationUpgrade").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM IntegrationEvent").fetchone()[0] == 0


def test_upgrade_checks_existing_confirmations_and_retains_rejected_pending_obligation(tmp_path):
    from services.legacy_upgrade import inventory, inventory_db

    store = setup(tmp_path)
    with store.transaction() as db:
        completed = event(4, effect_type="COMPLETE_DELIVERY")
        key = store.save_effect(db, "installation", "1", completed, completed["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?", (key,))
        started = event(3, effect_type="START_ROUTE")
        pending_key = store.save_effect(db, "installation", "1", started, started["effects"][0])
    before = inventory(store)
    value = manifest(store)
    value["mappings"][0]["baselineSequence"] = "4"
    src = source()
    src.history["d"] = [page([], current=state())]
    with pytest.raises(RecoveryBlocked, match="Unsafe ERP effect order"):
        asyncio.run(LegacyUpgrade(store, src).apply(value))
    with store.transaction() as db:
        # Only the safety hold may survive a rejected upgrade.
        assert db.execute("SELECT * FROM IntegrationHistoryHold").fetchall() == [("d",)]
        db.execute("SAVEPOINT compare_inventory")
        db.execute("DELETE FROM IntegrationHistoryHold")
        assert inventory_db(db) == before
        db.execute("ROLLBACK TO compare_inventory")
    assert [item["effectKey"] for item in store.pending()] == [pending_key]


def test_reviewed_uncertain_older_effect_before_confirmation_is_verification_only(tmp_path):
    store = setup(tmp_path, baseline=False)
    value = manifest(store)
    value["mappings"][0].update(baselineSequence="4", legacyEvents=[
        dict(event=event(3, effect_type="START_ROUTE"), disposition="UNCERTAIN", evidence=EVIDENCE),
        dict(event=event(4, effect_type="COMPLETE_DELIVERY"), disposition="CONFIRMED", evidence=EVIDENCE),
    ])
    src = source()
    src.history["d"] = [page([], current=state())]
    asyncio.run(LegacyUpgrade(store, src).apply(value))
    connector = Mock()
    connector.verify_effect.return_value = None
    with pytest.raises(RecoveryBlocked, match="Uncertain"):
        store.dispatch(connector)
    assert len(store.pending()) == 1
    connector.verify_effect.return_value = True
    store.dispatch(connector)
    connector.apply_effect.assert_not_called()
    assert store.pending() == []


def test_reviewed_nonapplication_clears_uncertainty_but_never_downgrades_confirmation(tmp_path):
    store = setup(tmp_path)
    with store.transaction() as db:
        earlier = event(3, effect_type="START_ROUTE")
        store.save_effect(db, "installation", "1", earlier, earlier["effects"][0])
        later = event(4, effect_type="COMPLETE_DELIVERY")
        key = store.save_effect(db, "installation", "1", later, later["effects"][0])
        db.execute("UPDATE IntegrationEffect SET state='inflight' WHERE effect_key=?", (key,))
    value = manifest(store)
    value["mappings"][0].update(baselineSequence="4", legacyEvents=[
        dict(event=later, disposition="PENDING", evidence=EVIDENCE),
    ])
    src = source()
    src.history["d"] = [page([], current=state())]
    asyncio.run(LegacyUpgrade(store, src).apply(value))
    connector = Mock()
    store.dispatch(connector)
    assert [call.args[0]["type"] for call in connector.apply_effect.call_args_list] == [
        "START_ROUTE", "COMPLETE_DELIVERY",
    ]
    # Even another reviewed PENDING disposition cannot undo an installed receipt.
    again = manifest(store)
    again["migrationId"] = "subsequent-review"
    again["mappings"][0].update(baselineSequence="4", legacyEvents=[
        dict(event=later, disposition="PENDING", evidence=EVIDENCE),
    ])
    src = source()
    src.history["d"] = [page([], current=state())]
    asyncio.run(LegacyUpgrade(store, src).apply(again))
    store.dispatch(connector)
    assert connector.apply_effect.call_count == 2
    assert store.pending() == []
