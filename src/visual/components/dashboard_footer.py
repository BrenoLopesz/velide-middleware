from datetime import datetime
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QPushButton, QLabel
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QCursor

from utils.connection_state import ConnectionState
from visual.components.connection_status import ConnectionStatus
from visual.fonts import get_fonts

class DashboardFooter(QWidget):
    # Optional: Custom signal if you want to forward the click event
    deliverymen_settings_clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fonts = get_fonts()
        self._setup_ui()

    def _setup_ui(self):

        # 1. Main Layout
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(0)

        # 2. Left Component: Connection Status
        self.connection_status = ConnectionStatus()
        self.last_read = None
        self.freshness = QLabel("Sem leitura")
        self.freshness.setFont(self.fonts["regular_small"])
        self.freshness.setAlignment(Qt.AlignCenter)
        
        # 3. Right Component: Settings Link
        self.deliverymen_settings_btn = QPushButton("Configurar Entregadores")
        self.deliverymen_settings_btn.setCursor(QCursor(Qt.PointingHandCursor))
        self.deliverymen_settings_btn.setFont(self.fonts["regular_small"])
        
        # Style the button to look like a link (Tailwind Blue-600 hover interaction)
        self.deliverymen_settings_btn.setStyleSheet("""
            QPushButton {
                border: none;
                background: transparent;
                color: #2563eb; /* Blue-600 */
                text-decoration: none;
                font-weight: bold;
            }
            QPushButton:hover {
                text-decoration: underline;
                color: #1d4ed8; /* Blue-700 */
            }
        """)
        
        # Connect internal click to custom signal (optional, but good practice)
        self.deliverymen_settings_btn.clicked.connect(
            self.deliverymen_settings_clicked
        )

        # 4. Assembly
        layout.addWidget(self.connection_status)
        layout.addWidget(self.freshness, 1)
        layout.addWidget(self.deliverymen_settings_btn)

    # --- Public API for the Presenter ---

    def update_connection_state(self, state: ConnectionState):
        """Passes the state down to the child component."""
        self.connection_status.set_status(state)

    def read_success(self, _count):
        self.last_read = datetime.now()
        self.freshness.setStyleSheet("")
        self.freshness.setText("Lista: " + self.last_read.strftime("%H:%M"))
        self.freshness.setToolTip(self.last_read.strftime("Entregas atualizadas em %d/%m às %H:%M:%S."))

    def read_partial(self, _count, pending_sales):
        self.last_read = datetime.now()
        self.freshness.setStyleSheet("color: #a34100;")
        self.freshness.setText(self.last_read.strftime("Velide %H:%M") + f" · Farmax: {pending_sales} pend.")
        self.freshness.setToolTip(
            self.last_read.strftime("Velide consultado em %d/%m às %H:%M:%S.")
            + f" Pedidos sem confirmação no Farmax: {pending_sales}. Confira o status na lista."
        )

    def read_failed(self, _reason):
        when = self.last_read.strftime(" · %H:%M") if self.last_read else ""
        self.freshness.setStyleSheet("color: #a34100;")
        self.freshness.setText("Em atraso" + when)
        self.freshness.setToolTip("Não foi possível atualizar as entregas. Mostrando os últimos dados." +
                                  (self.last_read.strftime(" Última leitura: %d/%m às %H:%M:%S.") if self.last_read else ""))

    def connect_settings_action(self, callback):
        """Allows the presenter to attach a function to the settings button."""
        self.deliverymen_settings_clicked.connect(callback)
