"""Real local cutover/receipt recovery; only HTTP and the runtime graph are doubles."""
import logging
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QMenu

import middleware_rollout
import test_middleware_rollout as rollout_fixtures
from middleware_transport import MiddlewareError
from models.exceptions import NetworkError, TokenPollingError
from services.rollout_controller import RolloutController
from utils.access_token import AccessToken
from utils.device_code import DeviceCode
from utils.log_messages import dashboard_message


rollout = rollout_fixtures.rollout


@pytest.fixture
def controllers(qtbot, monkeypatch):
    created = []

    def make(coordinator, server, name, token):
        graph = rollout_fixtures.Graph()
        monkeypatch.setattr("services.rollout_quiescence.GraphQuiescence", lambda runtimes: graph)

        class Auth(QObject):
            access_token = pyqtSignal(str)

        runtime = QObject()
        auth = Auth(runtime)
        auth._bundle_access_token = token
        menu = QMenu()
        runtime.tray = SimpleNamespace(contextMenu=lambda: menu)
        runtime.runtimes = {name: SimpleNamespace(services=SimpleNamespace(auth=auth))}
        controller = RolloutController(
            runtime, coordinator.config_path, coordinator.bundle_dir, transport=server)
        qtbot.addWidget(controller.dialog)
        controller.timer.stop()
        created.append((runtime, controller))
        return controller, graph, auth

    yield make
    for _, controller in reversed(created):
        controller.shutdown()


def test_restarted_pilot_requires_login_before_finish_and_explains_intake(rollout, controllers):
    coordinator, server, _, bundle, _ = rollout
    server.future_only = True
    coordinator.discover()
    coordinator.prepare(bundle)
    controller, _, _ = controllers(coordinator, server, "legacy", "legacy-access")
    assert controller.login.isEnabled() and not controller.finish.isEnabled()
    assert controller.login.text() == "Entrar no Velide"
    assert controller.action.text() == "Configuração / atualização do Velide"
    assert "pedidos existentes continuam no Velide Legado" in controller.message.text()
    controller._perform(lambda: controller.coordinator.prepare(bundle))
    assert "Velide Legado continuará selecionado" in controller.message.text()
    assert "Novos pedidos: Velide" in controller.message.text()
    assert controller.finish.isEnabled()


@pytest.mark.parametrize("pilot", [True, False])
def test_background_discovery_and_cancel_do_not_interrupt_pilot_cashier(rollout, controllers, pilot):
    coordinator, server, _, _, _ = rollout
    coordinator.cancel()
    server.future_only = pilot
    controller, graph, _ = controllers(coordinator, server, "legacy", "legacy-access")
    controller.tick()
    assert controller.dialog.isVisible() == (not pilot)
    controller.action.trigger()
    assert controller.dialog.isVisible() and controller.login.isEnabled()
    controller.dialog.close()
    assert not controller.dialog.isVisible()
    controller.tick()
    assert controller.dialog.isVisible() == (not pilot)
    assert controller.coordinator.state["state"] == "AWAITING_LOGIN"
    assert not graph.paused and not controller.finish.isEnabled()


@pytest.mark.parametrize("failure,reason", [
    ("deadline", "expirado"),
    ("expired_token", "expirado"),
    ("access_denied", "negado"),
    ("network", "conectar"),
])
def test_pilot_device_login_can_retry_without_rediscovery_or_stale_grant(
        rollout, controllers, monkeypatch, qtbot, caplog, failure, reason):
    caplog.set_level(logging.INFO, logger="workers.authorization_flow_worker")
    coordinator, server, _, bundle, _ = rollout
    server.future_only = True
    coordinator.discover()
    coordinator.prepare(bundle)
    controller, graph, legacy = controllers(coordinator, server, "legacy", "legacy-access")
    calls = len(server.calls)
    codes = iter(["FIRST", "SECOND"])

    def request_code(_):
        code = next(codes)
        expired = failure == "deadline" and code == "FIRST"
        return dict(user_code=code, device_code=code, expires_in=0 if expired else 60, interval=1,
                    verification_uri="https://native-auth.invalid/activate")

    def poll(client):
        if client.data["device_code"] == "FIRST":
            if failure == "network":
                raise NetworkError("provider diagnostic")
            raise TokenPollingError(failure, "provider diagnostic")
        return dict(bundle)

    monkeypatch.setattr(DeviceCode, "request", request_code)
    monkeypatch.setattr(AccessToken, "request", poll)
    controller.login.click()
    assert not controller.retry.isEnabled() and not controller.finish.isEnabled()
    qtbot.waitUntil(controller.login.isEnabled)
    assert controller.retry.isEnabled() and not controller.finish.isEnabled()
    assert reason in controller.message.text() and "Entrar no Velide" in controller.message.text()
    logs = [r for r in caplog.records if r.name == "workers.authorization_flow_worker"]
    assert len(logs) == 1 and reason in dashboard_message(logs[0])
    assert logs[0].levelno == (logging.ERROR if failure == "network" else logging.INFO)
    for message in (controller.message.text(), dashboard_message(logs[0])):
        assert not any(text in message for text in ("FIRST", "Traceback", "provider diagnostic", "No exception info"))
    assert len(server.calls) == calls and not graph.paused

    controller.login.click()
    qtbot.waitUntil(controller.finish.isEnabled)
    assert server.calls[calls:] == [("verify", bundle["access_token"])]
    assert "Velide Legado continuará selecionado" in controller.message.text()
    assert legacy._bundle_access_token == "legacy-access" and not graph.paused


def test_refused_replacement_cannot_finish_previous_preparation(rollout, controllers, monkeypatch, qtbot):
    coordinator, server, _, bundle, _ = rollout
    controller, graph, _ = controllers(coordinator, server, "legacy", "legacy-access")
    controller._perform(lambda: controller.coordinator.prepare(bundle))
    assert controller.finish.isEnabled()

    def forbidden(*args):
        raise MiddlewareError("FORBIDDEN", "provider diagnostic")

    monkeypatch.setattr(DeviceCode, "request", lambda _: dict(user_code="TEST", device_code="device",
        expires_in=60, interval=1, verification_uri="https://native-auth.invalid/activate"))
    monkeypatch.setattr(AccessToken, "request", lambda _: dict(bundle))
    monkeypatch.setattr(server, "verify", forbidden)
    controller.login.click()
    assert not controller.finish.isEnabled()
    qtbot.waitUntil(controller.login.isEnabled)
    assert not controller.finish.isEnabled() and not graph.paused
    assert "conta" in controller.message.text() and "provider diagnostic" not in controller.message.text()


@pytest.mark.parametrize("failure", ["offline", "receipt_write"])
def test_active_native_ack_failures_retry_without_rebuilding(rollout, controllers, monkeypatch, failure):
    coordinator, server, _, bundle, _ = rollout
    server.fail_ack = True
    coordinator.begin()
    coordinator.poll()
    receipt = coordinator.state["receipt_id"]
    original_config = coordinator.config_path.read_bytes()

    controller, graph, auth = controllers(coordinator, server, "native", bundle["access_token"])
    activated = []
    controller.activated.connect(activated.append)
    assert controller.coordinator.state["state"] == "ACK_PENDING"
    assert not controller.coordinator._paused
    with monkeypatch.context() as patch:
        if failure == "receipt_write":
            server.fail_ack = False
            atomic_json = middleware_rollout.atomic_json

            def fail_applied(path, state):
                if state["state"] == "APPLIED":
                    raise OSError("acknowledgement receipt disk failure")
                return atomic_json(path, state)

            patch.setattr(middleware_rollout, "atomic_json", fail_applied)

        # Exercise both automatic paths, including another token publication
        # after the startup timer's failed acknowledgement.
        for trigger in (controller.tick, lambda: auth.access_token.emit(bundle["access_token"])):
            trigger()
            assert activated == []
            assert not graph.paused and graph.resumed == graph.released == 0
            assert controller.coordinator.state["state"] == "ACK_PENDING"
            assert middleware_rollout.read_state(coordinator.config_path)["state"] == "ACK_PENDING"
            assert controller.timer.isActive() and controller.timer.interval() == 30000
            assert "ativa" in controller.message.text() and "reenviada automaticamente" in controller.message.text()
            assert controller.retry.isHidden() and controller.finish.isHidden()
            assert controller.cancel_button.text() == "Fechar"
            controller.dialog.show()
            controller.cancel_button.click()
            assert controller.dialog.isHidden() and controller.timer.isActive()

    server.fail_ack = False
    controller.tick()
    assert controller.coordinator.state["state"] == "APPLIED"
    assert middleware_rollout.read_state(coordinator.config_path)["state"] == "APPLIED"
    assert not controller.timer.isActive()
    assert activated == []
    assert coordinator.config_path.read_bytes() == original_config
    assert {call[2] for call in server.calls if call[0] == "ack"} == {receipt}
    # A retained controller's queued work is inert after runtime shutdown too.
    controller.shutdown()
    calls = len(server.calls)
    auth.access_token.emit(bundle["access_token"])
    controller.tick()
    controller.schedule()
    assert len(server.calls) == calls and not controller.timer.isActive()


@pytest.mark.parametrize("failure", ["none", "lost_ack", "post_commit_state_write"])
def test_committed_legacy_graph_hands_off_once_and_recovers_ack(
        rollout, controllers, monkeypatch, failure):
    coordinator, server, _, bundle, _ = rollout
    controller, graph, auth = controllers(coordinator, server, "legacy", "legacy-access")
    activated = []

    def handoff(result):
        activated.append(result)
        # main.rebuild shuts down the controller synchronously from this signal.
        # Also cover a receiver that defers the rebuild until a later event turn.
        if failure != "lost_ack":
            controller.shutdown()

    controller.activated.connect(handoff)
    controller._perform(controller.coordinator.begin)
    assert graph.paused
    server.fail_ack = failure == "lost_ack"
    with monkeypatch.context() as patch:
        if failure == "post_commit_state_write":
            atomic_json = middleware_rollout.atomic_json

            def fail_ack_pending(path, state):
                if state["state"] == "ACK_PENDING":
                    raise OSError("post-commit state disk failure")
                return atomic_json(path, state)

            patch.setattr(middleware_rollout, "atomic_json", fail_ack_pending)
        controller.tick()

    assert len(activated) == 1
    if failure == "post_commit_state_write":
        assert activated[0] is None
    else:
        assert activated[0].native_applied
    assert middleware_rollout.committed_receipt(
        coordinator.config_path, coordinator.bundle_dir, controller.coordinator.state)
    assert graph.resumed == 0
    expected = {"none": "APPLIED", "lost_ack": "ACK_PENDING", "post_commit_state_write": "APPLYING"}
    assert middleware_rollout.read_state(coordinator.config_path)["state"] == expected[failure]
    assert not controller.timer.isActive()
    calls = len(server.calls)
    auth.access_token.emit("legacy-access")
    controller.tick()
    controller.schedule()
    controller._perform(lambda: pytest.fail("retired controller ran another operation"))
    assert len(activated) == 1 and len(server.calls) == calls
    assert not controller.timer.isActive()
    controller.shutdown()

    # Startup/rebuild reads the actual DB receipt, including a durable APPLYING
    # state left behind by a failed post-commit sidecar write.
    server.fail_ack = False
    native, native_graph, _ = controllers(coordinator, server, "native", bundle["access_token"])
    native.activated.connect(activated.append)
    native.tick()
    assert native.coordinator.state["state"] == "APPLIED"
    assert len(activated) == 1
    assert not native_graph.paused and native_graph.resumed == native_graph.released == 0
    receipt = controller.coordinator.state["receipt_id"]
    assert {call[2] for call in server.calls if call[0] == "ack"} == {receipt}


def test_rejected_package_resumes_legacy_without_handoff(rollout, controllers):
    coordinator, server, _, _, _ = rollout
    controller, graph, _ = controllers(coordinator, server, "legacy", "legacy-access")
    activated = []
    controller.activated.connect(activated.append)
    original_config = coordinator.config_path.read_bytes()
    controller._perform(controller.coordinator.begin)
    server.corruption = "package_json"
    controller.tick()
    assert coordinator.config_path.read_bytes() == original_config
    assert controller.coordinator.state["state"] == "INVALIDATED"
    assert activated == []
    assert graph.resumed == 1 and not graph.paused
