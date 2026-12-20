import logging
from PyQt5.QtCore import QObject, pyqtSignal

from models.config import InstallerConfig


class ConfigLoadService(QObject):
    config_found = pyqtSignal(InstallerConfig)
    error = pyqtSignal(str)

    def __init__(self, path: str):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self._path = path

    def load_config(self):
        try:
            config = InstallerConfig.from_yaml(self._path)
            self.config_found.emit(config)
        except Exception:
            self.logger.exception("Failed to load updater settings")
            self.error.emit("config")
