import os
import re
from pathlib import Path

from PyQt6 import uic
from PyQt6.QtCore import QThreadPool
from PyQt6.QtWidgets import (
    QDialog, QLineEdit, QPushButton, QCheckBox, QLabel, QDialogButtonBox, QFileDialog, QMessageBox,
)

from app.config import get_local_storage_dir, set_local_storage_dir
from app.git.local_storage import LocalStorage, LocalStorageError, RemoteExistsError, StorageAttacher
from app.git.repo import GitRepo
from app.i18n import t
from app.ui.ui_translator import UiTranslator
from app.workers.git_worker import GitWorker

_UI_FILE = Path(__file__).with_name("storage_remote_dialog.ui")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class StorageRemoteDialog(QDialog):
    """Creates a store on disk (`name.git`) for a repository that already exists,
    adds it as a remote and, by default, copies all branches and tags there."""

    # widgets created by loadUi from storage_remote_dialog.ui
    storageEdit: QLineEdit
    storageBrowseButton: QPushButton
    nameEdit: QLineEdit
    remoteNameEdit: QLineEdit
    pushCheck: QCheckBox
    previewLabel: QLabel
    busyLabel: QLabel
    buttonBox: QDialogButtonBox

    def __init__(self, repo: GitRepo, parent=None):
        super().__init__(parent)
        self._repo = repo
        self._attacher = StorageAttacher(repo)
        self._busy = False
        uic.loadUi(_UI_FILE, self)
        UiTranslator().apply(self)
        self.buttonBox.button(QDialogButtonBox.StandardButton.Ok).setText(t("init.btn"))

        self.storageEdit.setText(get_local_storage_dir())
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(repo.path)).strip("-.")
        self.nameEdit.setText(name)
        self.remoteNameEdit.setText(self._attacher.default_remote_name())
        if repo.is_unborn():
            # nothing to copy before the first commit
            self.pushCheck.setChecked(False)
            self.pushCheck.setEnabled(False)
        self.busyLabel.hide()

        self.storageEdit.textChanged.connect(self._update_preview)
        self.nameEdit.textChanged.connect(self._update_preview)
        self.storageBrowseButton.clicked.connect(self._browse)
        self.buttonBox.accepted.connect(self._on_create)
        self.buttonBox.rejected.connect(self.reject)
        self._update_preview()

    def _update_preview(self, *_):
        name, folder = self.nameEdit.text().strip(), self.storageEdit.text().strip()
        self.previewLabel.setText(
            t("init.storage_preview", path=LocalStorage(folder).path_for(name)) if name and folder else "")

    def _browse(self):
        start = self.storageEdit.text() or os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self, t("init.select_storage"), start)
        if path:
            self.storageEdit.setText(path)

    def _on_create(self):
        if self._busy:
            return
        folder = self.storageEdit.text().strip()
        name = self.nameEdit.text().strip()
        remote = self.remoteNameEdit.text().strip()
        if not folder:
            QMessageBox.warning(self, t("storage.title"), t("init.error.no_storage"))
            return
        if not _NAME_RE.match(name) or not _NAME_RE.match(remote):
            QMessageBox.warning(self, t("storage.title"), t("init.error.bad_name"))
            return
        self._set_busy(True)
        worker = GitWorker(self._attach_safely, folder, name, remote, self.pushCheck.isChecked())
        worker.signals.result.connect(self._on_done)
        QThreadPool.globalInstance().start(worker)

    def _attach_safely(self, folder: str, name: str, remote: str, push: bool):
        try:
            return ("ok", self._attacher.attach(folder, name, remote, push))
        except LocalStorageError as err:
            return ("error", t("init.error.storage_exists", path=str(err)))
        except RemoteExistsError as err:
            return ("error", t("storage.error.remote_exists", name=str(err)))
        except Exception as err:
            # the store and the remote may already exist: say so, the push can be redone
            return ("error", t("storage.error.push", error=str(err)))

    def _set_busy(self, busy: bool):
        self._busy = busy
        self.busyLabel.setText(t("storage.working") if busy else "")
        self.busyLabel.setVisible(busy)
        for w in (self.storageEdit, self.storageBrowseButton, self.nameEdit,
                  self.remoteNameEdit, self.pushCheck, self.buttonBox):
            w.setEnabled(not busy)

    def _on_done(self, outcome):
        self._set_busy(False)
        kind, value = outcome
        if kind == "error":
            QMessageBox.critical(self, t("storage.title"), value)
            if self._remote_added():
                self.accept()   # the remote is there now; the dialog's job is done
            return
        set_local_storage_dir(self.storageEdit.text().strip())
        QMessageBox.information(self, t("storage.title"), t("storage.done", path=value))
        self.accept()

    def _remote_added(self) -> bool:
        remote = self.remoteNameEdit.text().strip()
        try:
            return remote in {r.name for r in self._repo.get_remotes()}
        except Exception:
            return False
