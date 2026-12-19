from PyQt5.QtCore import QObject, pyqtSignal
from datetime import datetime
import logging
from utils.log_messages import dashboard_message

LOG_LEVEL_MAP = {
    "CRITICAL": "Crítico",
    "ERROR": "Erro",
    "WARNING": "Aviso",
    "INFO": "Info",
    "DEBUG": "Debug",
    "NOTSET": "N/A",
}


class PackageFilter(logging.Filter):
    """
    Keep library warnings/errors visible, filtering only routine package chatter.
    """

    def __init__(self, excluded_packages):
        super().__init__()
        if isinstance(excluded_packages, str):
            self.excluded_packages = [excluded_packages]
        else:
            self.excluded_packages = excluded_packages

    def filter(self, record):
        """
        Match package boundaries so similarly named application loggers survive.
        """
        return record.levelno >= logging.WARNING or not any(
            record.name == name or record.name.startswith(name + ".") for name in self.excluded_packages)


PROFILE_LABELS = {"legacy": "Velide Legado", "native": "Velide"}


class ProfileLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        kwargs["extra"] = dict(kwargs.get("extra") or {}, **self.extra)
        return msg, kwargs


def bind_logger(component, name):
    """Bind a runtime instance, never the shared module logger or current intake."""
    if component is None:
        return
    for key in ("logger", "_logger"):
        logger = getattr(component, key, None)
        if isinstance(logger, logging.Logger):
            setattr(component, key, ProfileLogger(logger, {"profile": name}))


class QLogHandler(logging.Handler, QObject):
    # Define a new signal that emits a list of strings
    new_log = pyqtSignal(str, str, str)

    def __init__(self, parent=None):
        logging.Handler.__init__(self)
        QObject.__init__(self, parent)
        self.shared = False

    def emit(self, record):
        """
        This method is called by the logging framework for each log record.
        """
        # Other handlers still receive the original record, including exc_info.
        if getattr(record, "diagnostic_only", False):
            return
        try:
            timestamp = datetime.fromtimestamp(record.created).strftime("%d/%m %H:%M:%S")
            level = LOG_LEVEL_MAP.get(record.levelname, record.levelname)
            message = dashboard_message(record)
            if self.shared:
                label = PROFILE_LABELS.get(getattr(record, "profile", None), "Aplicativo")
                message = f"{label} · {message}"
            self.new_log.emit(timestamp, level, message)
        except Exception:
            self.handleError(record)
