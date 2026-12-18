import os

from PyQt5.QtWidgets import QLabel
from PyQt5.QtGui import QPixmap

from utils.bundle_dir import BUNDLE_DIR


class VelideIcon(QLabel):
    def __init__(self):
        super().__init__()
        self.setPixmap(QPixmap(os.path.join(BUNDLE_DIR, "resources", "velide_36.png")))
