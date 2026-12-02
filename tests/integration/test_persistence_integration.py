# tests/integration/test_persistence_flow.py
from api.sqlite_manager import DeliveryStatus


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
