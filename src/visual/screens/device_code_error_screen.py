from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLabel, QPushButton
from PyQt5.QtCore import Qt, pyqtSignal

from visual.fonts import get_fonts


class ErrorScreen(QWidget):
    retry = pyqtSignal()

    def __init__(self):
        super().__init__()
        fonts = get_fonts()

        self.main_layout = QVBoxLayout()

        self.main_title = QLabel("Não foi possível gerar o código")
        self.main_title.setWordWrap(True)
        self.main_title.setTextFormat(Qt.PlainText)
        self.main_title.setFont(fonts["bold"])
        self.main_title.setAlignment(Qt.AlignCenter)

        self.error_description = QLabel("Tente novamente.")
        self.error_description.setTextFormat(Qt.PlainText)
        self.error_description.setFont(fonts["regular"])
        self.error_description.setObjectName("error")
        self.error_description.setAlignment(Qt.AlignCenter)
        self.error_description.setWordWrap(True)

        self.button = QPushButton("Gerar novo código")
        self.button.setFont(fonts["bold"])
        self.button.clicked.connect(self.retry)

        self.main_layout.addStretch()
        # Center the text, but let Qt calculate wrapping at the full layout width.
        self.main_layout.addWidget(self.main_title)
        self.main_layout.addWidget(self.error_description)
        self.main_layout.addWidget(self.button, alignment=Qt.AlignHCenter)
        self.main_layout.addStretch()

        self.main_layout.setSpacing(64)

        self.setLayout(self.main_layout)

    def set_error_title(self, error_title: str):
        self.main_title.setText(error_title)

    def set_error_description(self, error_description: str):
        self.error_description.setText(error_description)
