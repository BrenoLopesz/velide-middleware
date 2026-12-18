from pathlib import Path
from unittest.mock import Mock

import pytest
from PyQt5.QtGui import QCloseEvent
from PyQt5.QtWidgets import QWidget

from presenters.dashboard_presenter import DashboardPresenter
from utils.tray_manager import AppTrayIcon


@pytest.fixture
def window(qapp, qtbot):
    previous = qapp.quitOnLastWindowClosed()
    view = QWidget()
    qtbot.addWidget(view)
    view.dashboard_screen = Mock()
    view.tray_icon = None
    try:
        yield view
    finally:
        qapp.setQuitOnLastWindowClosed(previous)


@pytest.mark.parametrize("quit_on_close", [True, False])
def test_no_tray_only_warns_of_exit_when_last_window_quits(
        window, qapp, caplog, quit_on_close):
    qapp.setQuitOnLastWindowClosed(quit_on_close)
    presenter = DashboardPresenter(window, Mock(), Mock(), Mock(capabilities=[]))
    presenter.on_authenticate()

    assert qapp.quitOnLastWindowClosed() == quit_on_close
    if quit_on_close:
        assert caplog.messages == [
            "Mantenha esta janela aberta. Fechar a última janela do Velide encerra a integração."
        ]
    else:
        assert caplog.messages == [
            "Não foi possível configurar o acesso pelo ícone ao lado do relógio. "
            "Minimize a janela em vez de fechá-la."
        ]


@pytest.mark.parametrize("multiple,available", [(False, True), (True, True), (True, False)])
def test_signed_in_user_close_hides_but_programmatic_close_passes_through(
        window, qapp, monkeypatch, multiple, available):
    class UserClose(QCloseEvent):
        def spontaneous(self):
            return True

    monkeypatch.setattr(AppTrayIcon, "show", lambda self: None)
    monkeypatch.setattr(AppTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    icon = Path(__file__).parents[2] / "resources" / "velide_white.png"
    stop = Mock()
    tray = AppTrayIcon(str(icon), window, window.showNormal, stop, multiple_connections=multiple)
    tray.showMessage = Mock()
    window.tray_icon = tray
    presenter = DashboardPresenter(window, Mock(), Mock(), Mock(capabilities=[]))
    presenter.on_authenticate()
    assert not qapp.quitOnLastWindowClosed()

    # The tray may have disappeared since sign-in.
    monkeypatch.setattr(AppTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: available))
    window.show()
    qapp.sendEvent(window, UserClose())
    assert window.isHidden()
    message = tray.showMessage.call_args.args[1]
    assert "O Velide continua em execução." in message
    if not available:
        assert "ícone" not in message
        window.show()
    elif multiple:
        assert "ícone ao lado do relógio" in message
        assert "botão direito" in message and "Abrir conexão" in message
    else:
        assert "clique no ícone ao lado do relógio" in message
        assert "Encerrar integração" in [action.text() for action in tray.contextMenu().actions()]

    if available:
        tray.activated.emit(tray.Trigger)
    assert window.isVisible()
    assert window.close()
    tray.showMessage.assert_called_once()
    stop.assert_not_called()
