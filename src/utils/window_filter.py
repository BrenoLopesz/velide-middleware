from typing import Optional
from PyQt5.QtCore import QObject, QEvent
from PyQt5.QtWidgets import QSystemTrayIcon, QWidget

from utils.tray_manager import AppTrayIcon


class MinimizeToTrayFilter(QObject):
    """
    An event filter that intercepts the Close event of a window.
    Instead of closing, it hides the window and shows a notification.
    """
    def __init__(
            self, 
            tray_icon: AppTrayIcon,
            parent: Optional[QObject] = None
        ) -> None:
        super().__init__(parent)
        self.tray_icon = tray_icon
        self.notification_shown = False # Optional: To show notification only once

    def _hidden_message(self) -> str:
        message = "O Velide continua em execução."
        if not self.tray_icon.has_tray_access():
            return message
        # A left click opens the intake selection, which can be a different window.
        if self.tray_icon.multiple_connections:
            return (message + " Para reabrir, clique com o botão direito no ícone ao lado do relógio "
                    "e escolha “Abrir conexão” com o nome desejado.")
        return message + " Para reabrir, clique no ícone ao lado do relógio."

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        # Only intercept user closes; programmatic closes must still reach the view.
        if event.type() != QEvent.Close or not event.spontaneous():
            return bool(super().eventFilter(obj, event))

        if isinstance(obj, QWidget):
            obj.hide()
        self.tray_icon.showMessage(
            "Janela oculta", self._hidden_message(), QSystemTrayIcon.Information, 2000
        )
        return True
