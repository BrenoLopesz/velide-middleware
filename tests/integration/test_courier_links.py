from types import SimpleNamespace as Item
from unittest.mock import Mock

import pytest

from presenters.deliverymen_mapping_presenter import DeliverymenMappingPresenter, validate_links
from services.sqlite_service import SQLiteService


remote = [Item(id="a"), Item(id="b")]
local = [Item(id="1", name="Ana"), Item(id="2", name="Ana")]


def test_duplicate_names_and_swaps_keep_ids():
    assert validate_links({"a": "Ana · 2", "b": "Ana · 1"}, {"a": "1", "b": "2"},
                          remote, local) == {"a": "2", "b": "1"}
    for selected in ({}, {"a": "Ana"}, {"a": "Ana · 1"}, {"a": "Ana · 2", "b": "Ana · 2"}):
        with pytest.raises(ValueError):
            validate_links(selected, {"hidden": "1"}, remote, local)


def test_save_failure_leaves_previous_cache_and_unlocks_form(qtbot, tmp_path):
    db = SQLiteService(str(tmp_path / "links.db"))
    services = Item(sqlite=db, deliverymen_retriever=Mock())
    services.deliverymen_retriever.get_deliverymen.return_value = remote, local
    presenter = DeliverymenMappingPresenter(Mock(), services, Mock())
    presenter.saved = {"a": "1"}
    presenter.screen.get_mappings.return_value = {"a": "Ana · 2"}
    # Force a conflicting retained mapping that appeared after opening the form.
    from api.sqlite_manager import SQLiteManager
    with SQLiteManager(db.db_path) as store:
        store.add_many_mappings([("a", "1"), ("c", "2")])
    with qtbot.waitSignal(db.mappings_save_failed):
        presenter.validate_mapping()
    assert presenter.pending is None
    assert "Não foi possível salvar" in presenter.screen.report.call_args.args[0]
    presenter.retriever.update_mapping_cache.assert_not_called()
    with SQLiteManager(db.db_path) as store:
        assert store.get_local_id("a") == "1"
