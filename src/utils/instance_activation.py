"""Raise the running dashboard for a second launch in the same Windows session."""
import ctypes
from ctypes import wintypes
import hashlib
import logging
import os

from PyQt5.QtCore import QWinEventNotifier


_kernel = ctypes.WinDLL("kernel32")
_kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
_kernel.CreateEventW.restype = wintypes.HANDLE
_kernel.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
_kernel.OpenEventW.restype = wintypes.HANDLE
_kernel.SetEvent.argtypes = (wintypes.HANDLE,)
_kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
_EVENT_MODIFY_STATE = 0x0002


def _event_name(lock_path):
    path = os.path.normcase(os.path.realpath(lock_path))
    return "Local\\Velide.Reopen." + hashlib.sha256(os.fsencode(path)).hexdigest()


def request_reopen(lock_path):
    # The file lock is the sole writer gate. The event carries no commands,
    # credentials or profile names and can only raise the selected window.
    handle = _kernel.OpenEventW(_EVENT_MODIFY_STATE, False, _event_name(lock_path))
    if not handle:
        return False
    try:
        return bool(_kernel.SetEvent(handle))
    finally:
        _kernel.CloseHandle(handle)


def listen_for_reopen(app, lock_path, show_selected):
    handle = _kernel.CreateEventW(None, False, False, _event_name(lock_path))
    if not handle:
        logging.getLogger(__name__).warning(
            "Não foi possível habilitar a reabertura pelo atalho. "
            "Se o ícone do Velide aparecer ao lado do relógio, clique nele.")
        return
    notifier = QWinEventNotifier(handle, app)
    notifier.activated.connect(lambda _: show_selected())

    def close():
        notifier.setEnabled(False)
        _kernel.CloseHandle(handle)

    app.aboutToQuit.connect(close)
