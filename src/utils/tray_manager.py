import logging
from typing import Callable
from PyQt5.QtWidgets import QSystemTrayIcon, QMenu, QAction, QStyle, QWidget
from PyQt5.QtGui import QIcon

TRAY_UNAVAILABLE = (
    "Não foi possível configurar o acesso pelo ícone ao lado do relógio. "
    "Minimize a janela em vez de fechá-la."
)


class AppTrayIcon(QSystemTrayIcon):
    """
    A reusable System Tray Icon class for PyQt5 applications.
    
    Args:
        icon_path (str): Path to the icon image file.
        parent (QWidget): The parent widget (usually the MainWindow).
        callback_open_ui (callable): Function to call when 'Open UI' is clicked 
                                    or icon is double-clicked.
        callback_close_app (callable): Function to call when 'Close' is clicked.
        tooltip (str): Text to show when hovering over the icon.
        multiple_connections (bool): Whether the tray controls more than one connection.
    """
    def __init__(
        self, 
        icon_path: str, 
        parent: QWidget, 
        callback_open_ui: Callable[[], None], 
        callback_close_app: Callable[[], None], 
        tooltip: str = "My App",
        multiple_connections: bool = False,
    ) -> None:
        super().__init__(parent)
        self.logger = logging.getLogger(__name__)
        
        # Store dependencies
        self.callback_open_ui = callback_open_ui
        self.callback_close_app = callback_close_app
        self.multiple_connections = multiple_connections
        
        # 1. Setup Icon (with fallback)
        self._set_icon_safe(icon_path)
        
        # 2. Setup Tooltip
        self.setToolTip(tooltip)
        
        # 3. Setup Menu
        self._setup_menu()
        
        # 4. Handle Activation (Double-click behavior)
        self.activated.connect(self._on_activated)
        
        # 5. Show the icon immediately
        self.show()

    def _set_icon_safe(self, icon_path: str) -> None:
        """Attempts to load the user icon; falls back to system icon on failure."""
        icon = QIcon(icon_path)
        # QIcon loads files lazily: a missing PNG can still give a non-null icon.
        fallback = icon.pixmap(16, 16).isNull()
        if fallback:
            icon = self.parent().style().standardIcon(QStyle.SP_ComputerIcon)  # type: ignore[attr-defined]
        self.setIcon(icon)

        if not self.has_tray_access():
            self.logger.warning(
                "Acesso pelo ícone indisponível (imagem: %s).", icon_path,
                extra={"user_message": TRAY_UNAVAILABLE},
            )
        elif fallback:
            self.logger.warning(
                "Não foi possível carregar o ícone em '%s'. Usando o ícone padrão.", icon_path,
                extra={"user_message": "O Velide está usando o ícone padrão do Windows."},
            )

    def has_tray_access(self) -> bool:
        # The system tray can become available after startup.
        return self.isSystemTrayAvailable() and not self.icon().pixmap(16, 16).isNull()

    def _setup_menu(self) -> None:
        """Creates the context menu with injected callbacks."""
        menu = QMenu(parent=self.parent()) # type: ignore[call-overload]

        # Option 1: Open UI
        action_open = QAction("Abrir", self.parent())
        action_open.triggered.connect(self.callback_open_ui)
        menu.addAction(action_open)

        # Separator
        menu.addSeparator()

        # Option 2: Close
        label = "Encerrar integração"
        if self.multiple_connections:
            label += " (todas as conexões)"
        action_close = QAction(label, self.parent())
        action_close.triggered.connect(self.callback_close_app)
        menu.addAction(action_close)

        self.setContextMenu(menu)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        """Handles clicks on the tray icon itself."""
        # Open UI on Left Click (Trigger) or Double Click
        if reason == QSystemTrayIcon.Trigger or reason == QSystemTrayIcon.DoubleClick:
            self.callback_open_ui()

    def cleanup(self) -> None:
        """
        Manually hides the icon. Call this before app exit to prevent ghost icons.
        """
        self.hide()
