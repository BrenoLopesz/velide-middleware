# tests/integration/test_persistence_flow.py
from api.sqlite_manager import DeliveryStatus


def test_bad_history_is_not_an_empty_success(persistence_stack, qtbot, caplog):
    from utils.log_messages import dashboard_message
    store = persistence_stack["sqlite"]
    with persistence_stack["db_manager"] as db:
        db.add_delivery_mapping("private-uuid", "4310", DeliveryStatus.ADDED)
        db._get_conn().execute("PRAGMA ignore_check_constraints=ON")
        db._get_conn().execute("UPDATE DeliveryMapping SET status='BAD'")
    loaded = []
    store.all_deliveries_found.connect(loaded.append)
    with qtbot.waitSignal(store.error_occurred):
        store.request_get_all_deliveries()
    assert not loaded
    messages = [dashboard_message(record) for record in caplog.records if record.name == "workers.sqlite_worker"]
    assert len(messages) == 1 and "situação salva" in messages[0] and "BAD" not in messages[0]


def test_local_failures_distinguish_operation_and_cause():
    from utils.log_messages import history_failure
    assert "ocupado" in history_failure("open", "database is locked")
    assert "Libere espaço" in history_failure("update_delivery_status", "disk full")
    assert "manutenção" in history_failure("prune_old_deliveries", "database is locked")
    assert "4310" in history_failure("add_delivery_mapping", "readonly", "4310")


class TestPersistenceIntegration:
    def test_register_new_delivery_writes_to_disk(self, persistence_stack, qtbot):
        """
        Tests that register_new_delivery updates the Cache immediately
        AND commits to SQLite before the cache acknowledges the mapping.
        """
        # --- ARRANGE ---
        tps = persistence_stack["tps"]
        db_manager = persistence_stack["db_manager"]

        # --- ACT ---
        tps.register_new_delivery(
            internal_id="555.0",
            external_id="UUID-999",
            status=DeliveryStatus.ADDED,
        )

        # --- ASSERT (Synchronous Cache) ---
        # The cache should update instantly, even if the thread is slow
        assert tps.get_current_status("555") == DeliveryStatus.ADDED
        assert tps.get_external_id("555") == "UUID-999"

        # Verify the actual data on disk using a fresh connection
        with db_manager as db:
            result = db.get_delivery_by_internal_id("555")

        assert result is not None
        external_id, status = result
        assert external_id == "UUID-999"
        assert status == DeliveryStatus.ADDED

    def test_hydration_loads_data_from_disk(self, persistence_stack, qtbot):
        """
        Tests that .initialize() reads existing data from disk and populates the cache.
        """
        # --- ARRANGE ---
        tps = persistence_stack["tps"]
        db_manager = persistence_stack["db_manager"]

        # 1. Seed the database manually (Backdoor setup)
        with db_manager as db:
            db.add_delivery_mapping(
                external_id="OLD-UUID", internal_id="100", status=DeliveryStatus.PENDING
            )

        # Ensure cache is empty before we start
        assert tps.get_current_status("100") is None

        # --- ACT ---
        # We wait for the 'hydrated' signal which TPS emits when done
        with qtbot.waitSignal(tps.hydrated, timeout=2000):
            tps.initialize()

        # --- ASSERT ---
        # Data should now be in the in-memory cache
        assert tps.get_current_status("100") == DeliveryStatus.PENDING
