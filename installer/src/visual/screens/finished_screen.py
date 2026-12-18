from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLabel
from PyQt5.QtCore import Qt, QTimer, pyqtSignal

from visual.fonts import get_fonts


class FinishedScreen(QWidget):
    # Signal to tell the application to quit
    quit_app = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.update_label = QLabel()
        self.update_label.setObjectName("title")
        self.update_label.setFont(get_fonts()["bold"])
        self.update_label.setAlignment(Qt.AlignCenter)
        self.update_label.setTextFormat(Qt.PlainText)
        self.update_label.setWordWrap(True)

        main_layout = QVBoxLayout(self)
        main_layout.addWidget(self.update_label)

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.quit_app)

    def set_status_text(self, text: str):
        self.update_label.setText(text)

    def wait_to_quit(self):
        self._timer.start()
