import os
import re
from pathlib import Path

from PyQt6 import uic
from PyQt6.QtCore import QThreadPool, QTimer
from PyQt6.QtWidgets import (
    QDialog, QLineEdit, QPushButton, QFileDialog, QDialogButtonBox, QMessageBox,
    QComboBox, QStackedWidget, QCheckBox, QGroupBox, QLabel,
)

from app.config import load_accounts, get_local_storage_dir, set_local_storage_dir, PROVIDERS
from app.git import hosting
from app.git.hosting import HostingError
from app.git.local_storage import LocalStorage, LocalStorageError
from app.git.repo_creator import (
    RepoCreator, RemoteSpec, NoRemote, UrlRemote, StorageRemote, HostedRemote, CreationResult,
)
from app.git.upm import UpmTemplate, is_valid_package_id
from app.git.unity_project import UnityProjectTemplate, lfs_available
from app.i18n import t
from app.ui.ui_translator import UiTranslator
from app.workers.git_worker import GitWorker

_UI_FILE = Path(__file__).with_name("init_dialog.ui")

# remoteModeCombo rows = remoteStack pages
_MODE_NONE, _MODE_STORAGE, _MODE_HOSTED, _MODE_URL = range(4)

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _repo_name_from(folder: str) -> str:
    """Folder name as a repository name: services allow only [A-Za-z0-9._-]."""
    base = os.path.basename(os.path.normpath(folder)) if folder else ""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-.")


class InitDialog(QDialog):
    """Creates a repository in a folder (made if missing) and, optionally, the
    place it pushes to: a bare repository in the store on this computer, a new
    repository on GitHub / GitLab / Gitea, or an address typed by hand.
    Can also lay out a Unity package (UPM) skeleton in it."""

    # widgets created by loadUi from init_dialog.ui
    folderEdit: QLineEdit
    browseButton: QPushButton
    branchEdit: QLineEdit
    remoteGroup: QGroupBox
    remoteModeCombo: QComboBox
    nameLabel: QLabel
    nameEdit: QLineEdit
    remoteStack: QStackedWidget
    storageEdit: QLineEdit
    storageBrowseButton: QPushButton
    storagePreview: QLabel
    accountCombo: QComboBox
    accountsButton: QPushButton
    descriptionEdit: QLineEdit
    protocolCombo: QComboBox
    privateCheck: QCheckBox
    remoteEdit: QLineEdit
    unityGroup: QGroupBox
    lfsCheck: QCheckBox
    unityHint: QLabel
    upmGroup: QGroupBox
    upmIdEdit: QLineEdit
    upmNameEdit: QLineEdit
    upmUnityEdit: QLineEdit
    busyLabel: QLabel
    buttonBox: QDialogButtonBox

    def __init__(self, folder: str = "", parent=None):
        super().__init__(parent)
        self._result: CreationResult | None = None
        self._name_touched = False
        self._busy = False
        uic.loadUi(_UI_FILE, self)
        UiTranslator().apply(self)
        # a standard button's text can't be set in Designer
        self.buttonBox.button(QDialogButtonBox.StandardButton.Ok).setText(t("init.btn"))

        for key in ("init.mode_none", "init.mode_storage", "init.mode_hosted", "init.mode_url"):
            self.remoteModeCombo.addItem(t(key))
        self.protocolCombo.addItem("HTTPS", False)
        self.protocolCombo.addItem("SSH", True)
        self.storageEdit.setText(get_local_storage_dir())
        self._load_accounts()

        self.folderEdit.textChanged.connect(self._on_folder_changed)
        self.nameEdit.textEdited.connect(self._on_name_edited)
        self.nameEdit.textChanged.connect(self._update_preview)
        self.storageEdit.textChanged.connect(self._update_preview)
        self.remoteModeCombo.currentIndexChanged.connect(self._on_mode_changed)
        self.browseButton.clicked.connect(self._browse)
        self.storageBrowseButton.clicked.connect(self._browse_storage)
        self.accountsButton.clicked.connect(self._open_accounts)
        self.buttonBox.accepted.connect(self._on_create)
        self.buttonBox.rejected.connect(self.reject)

        self.upmGroup.toggled.connect(self._on_upm_toggled)
        self.unityGroup.toggled.connect(self._on_unity_toggled)
        if not lfs_available():
            self.lfsCheck.setChecked(False)
            self.lfsCheck.setEnabled(False)
            self.lfsCheck.setToolTip(t("init.unity_no_lfs"))

        self.folderEdit.setText(folder)
        self.busyLabel.hide()
        self._on_upm_toggled(False)
        self._on_unity_toggled(False)
        self._on_mode_changed(_MODE_NONE)

    # ── form state ───────────────────────────────────────────────────────────

    def _on_folder_changed(self, folder: str):
        if not self._name_touched:
            self.nameEdit.setText(_repo_name_from(folder))

    def _on_name_edited(self, _text: str):
        self._name_touched = True

    def _on_mode_changed(self, mode: int):
        self.remoteStack.setCurrentIndex(mode)
        needs_name = mode in (_MODE_STORAGE, _MODE_HOSTED)
        self.nameLabel.setVisible(needs_name)
        self.nameEdit.setVisible(needs_name)
        self._update_preview()
        self._fit()

    def _on_upm_toggled(self, on: bool):
        """An unchecked group folds to its title, so the dialog stays short."""
        for child in self.upmGroup.findChildren(QLabel) + self.upmGroup.findChildren(QLineEdit):
            child.setVisible(on)
        if on:
            self.unityGroup.setChecked(False)   # a package and a project are different things
        self._fit()

    def _on_unity_toggled(self, on: bool):
        self.lfsCheck.setVisible(on)
        self.unityHint.setVisible(on)
        if on:
            self.upmGroup.setChecked(False)
        self._fit()

    def _fit(self):
        # after the layout has seen the shown/hidden widgets, shrink to fit them
        QTimer.singleShot(0, self._fit_now)

    def _fit_now(self):
        # QStackedLayout's height-for-width is the tallest page's even when the
        # others are hidden: pin the stack to the shown page
        page = self.remoteStack.currentWidget().layout()
        width = self.remoteStack.width()
        page_height = page.totalHeightForWidth(width) if page.hasHeightForWidth() else page.totalSizeHint().height()
        self.remoteStack.setFixedHeight(page_height)
        # the new height reaches the dialog's layout on the next pass
        QTimer.singleShot(0, lambda: self.resize(self.width(), self.sizeHint().height()))

    def _update_preview(self, *_):
        name = self.nameEdit.text().strip()
        folder = self.storageEdit.text().strip()
        if name and folder:
            path = LocalStorage(folder).path_for(name)
            self.storagePreview.setText(t("init.storage_preview", path=path))
        else:
            self.storagePreview.setText("")

    def _load_accounts(self):
        self.accountCombo.clear()
        for acc in load_accounts():
            if hosting.supports(acc):
                provider = PROVIDERS.get(acc.provider, {}).get("label", acc.provider)
                title = acc.label or acc.username or provider
                self.accountCombo.addItem(f"{title}  ({provider})", acc)
        if self.accountCombo.count() == 0:
            self.accountCombo.addItem(t("init.no_accounts"), None)

    def _open_accounts(self):
        from app.ui.dialogs.accounts_dialog import AccountsDialog
        AccountsDialog(self).exec()
        self._load_accounts()

    def _browse(self):
        start = self.folderEdit.text() or os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self, t("init.select_folder"), start)
        if path:
            self.folderEdit.setText(path)

    def _browse_storage(self):
        start = self.storageEdit.text() or os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self, t("init.select_storage"), start)
        if path:
            self.storageEdit.setText(path)

    # ── creating ─────────────────────────────────────────────────────────────

    def _warn(self, key: str, **kwargs):
        QMessageBox.warning(self, t("init.title"), t(key, **kwargs))

    def _validate_folder(self) -> str | None:
        folder = os.path.expanduser(self.folderEdit.text().strip())
        if not folder:
            self._warn("init.error.no_folder")
            return None
        folder = os.path.abspath(folder)
        if os.path.exists(os.path.join(folder, ".git")):
            self._warn("init.error.already_repo")
            return None
        if not os.path.isdir(folder) and not os.path.isdir(os.path.dirname(folder)):
            self._warn("init.error.no_parent")
            return None
        return folder

    def _remote_spec(self) -> RemoteSpec | None:
        mode = self.remoteModeCombo.currentIndex()
        name = self.nameEdit.text().strip()
        if mode in (_MODE_STORAGE, _MODE_HOSTED) and not _NAME_RE.match(name):
            self._warn("init.error.bad_name")
            return None
        if mode == _MODE_STORAGE:
            storage = self.storageEdit.text().strip()
            if not storage:
                self._warn("init.error.no_storage")
                return None
            target = LocalStorage(storage).path_for(name)
            if os.path.exists(target) and os.listdir(target):
                self._warn("init.error.storage_exists", path=target)
                return None
            return StorageRemote(storage, name)
        if mode == _MODE_HOSTED:
            account = self.accountCombo.currentData()
            if account is None:
                self._warn("init.error.no_account")
                return None
            return HostedRemote(account, name, self.descriptionEdit.text().strip(),
                                self.privateCheck.isChecked(), bool(self.protocolCombo.currentData()))
        if mode == _MODE_URL:
            url = self.remoteEdit.text().strip()
            return UrlRemote(url) if url else NoRemote()
        return NoRemote()

    def _upm_template(self) -> UpmTemplate | None | bool:
        """The template, None when the group is off, False when its fields are wrong."""
        if not self.upmGroup.isChecked():
            return None
        package_id = self.upmIdEdit.text().strip()
        if not is_valid_package_id(package_id):
            self._warn("init.error.bad_upm_id")
            return False
        author = self._git_user_name()
        return UpmTemplate(package_id, self.upmNameEdit.text().strip(),
                           self.upmUnityEdit.text().strip() or "2022.3", author)

    @staticmethod
    def _git_user_name() -> str:
        import subprocess
        try:
            return subprocess.run(["git", "config", "--global", "user.name"],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    def _on_create(self):
        if self._busy:
            return
        folder = self._validate_folder()
        if folder is None:
            return
        remote = self._remote_spec()
        if remote is None:
            return
        upm = self._upm_template()
        if upm is False:
            return
        templates = [upm] if upm else []
        if self.unityGroup.isChecked():
            templates.append(UnityProjectTemplate(self.lfsCheck.isChecked()))
        creator = RepoCreator(folder, self.branchEdit.text().strip() or "main", remote, templates)
        self._set_busy(True)
        worker = GitWorker(self._create_safely, creator)
        worker.signals.result.connect(self._on_created)
        QThreadPool.globalInstance().start(worker)

    @staticmethod
    def _create_safely(creator: RepoCreator) -> CreationResult | str:
        """Runs in a worker; returns the result or an explanation to show."""
        try:
            return creator.create()
        except HostingError as err:
            code = str(err)
            known = {"no_token": "init.error.no_token", "no_api": "init.error.no_api",
                     "unsupported": "init.error.unsupported"}
            return t(known[code]) if code in known else t("init.error.hosting", error=code)
        except LocalStorageError as err:
            return t("init.error.storage_exists", path=str(err))
        except Exception as err:  # git or file system: show what it said
            return str(err)

    def _set_busy(self, busy: bool):
        self._busy = busy
        self.busyLabel.setText(t("init.creating") if busy else "")
        self.busyLabel.setVisible(busy)
        for w in (self.remoteGroup, self.unityGroup, self.upmGroup, self.folderEdit, self.browseButton,
                  self.branchEdit, self.buttonBox):
            w.setEnabled(not busy)

    def _on_created(self, outcome):
        self._set_busy(False)
        if isinstance(outcome, str):
            QMessageBox.critical(self, t("init.title"), outcome)
            return
        self._result = outcome
        mode = self.remoteModeCombo.currentIndex()
        if mode == _MODE_STORAGE:
            set_local_storage_dir(self.storageEdit.text().strip())
            QMessageBox.information(self, t("init.title"),
                                    t("init.done_storage", path=outcome.remote_url))
        elif mode == _MODE_HOSTED:
            QMessageBox.information(self, t("init.title"),
                                    t("init.done_hosted", url=outcome.web_url or outcome.remote_url))
        self.accept()

    def result_path(self) -> str | None:
        return self._result.path if self._result else None
