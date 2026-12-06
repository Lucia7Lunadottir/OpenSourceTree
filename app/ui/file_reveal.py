"""Showing files of the working copy in the system file manager.

The freedesktop `org.freedesktop.FileManager1.ShowItems` call opens the folder
*with the item selected* (Dolphin, Nautilus, Nemo, Thunar…). When no file
manager answers on D-Bus, the folder itself is opened with xdg-open.

A path may no longer exist (a deleted file is still listed as `D` until it is
committed): then the nearest folder that does exist is opened instead.
"""
import os
import subprocess

from PyQt6.QtCore import QUrl


class FileRevealer:
    """Opens the folders that hold the given repository paths."""

    def __init__(self, repo_root: str):
        self._root = repo_root

    def reveal(self, rel_paths: list[str]) -> None:
        existing, folders = self._split(rel_paths)
        if existing and self._show_items(existing):
            return
        for folder in dict.fromkeys(folders + [os.path.dirname(p) for p in existing]):
            self._open_folder(folder)

    def _split(self, rel_paths: list[str]) -> tuple[list[str], list[str]]:
        """Absolute paths that exist (to select) and folders to open for the ones that don't."""
        existing, folders = [], []
        for rel in rel_paths:
            path = os.path.join(self._root, rel.rstrip("/"))
            if os.path.lexists(path):
                existing.append(path)
            else:
                folders.append(self._nearest_existing_dir(path))
        return existing, folders

    def _nearest_existing_dir(self, path: str) -> str:
        folder = os.path.dirname(path)
        while folder and not os.path.isdir(folder) and folder != self._root:
            folder = os.path.dirname(folder)
        return folder if os.path.isdir(folder) else self._root

    @staticmethod
    def _show_items(paths: list[str]) -> bool:
        try:
            from PyQt6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
        except ImportError:
            return False
        bus = QDBusConnection.sessionBus()
        if not bus.isConnected():
            return False
        iface = QDBusInterface("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                               "org.freedesktop.FileManager1", bus)
        if not iface.isValid():
            return False
        uris = [QUrl.fromLocalFile(p).toString() for p in paths]
        reply = iface.call("ShowItems", uris, "")
        return reply.type() != QDBusMessage.MessageType.ErrorMessage

    @staticmethod
    def _open_folder(folder: str) -> None:
        try:
            subprocess.Popen(["xdg-open", folder], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            pass
