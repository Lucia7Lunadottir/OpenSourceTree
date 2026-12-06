import os
from pathlib import Path

from PyQt6 import uic
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QDialog, QLabel, QComboBox, QLineEdit, QPushButton, QDialogButtonBox, QApplication,
)

from app.git.repo import GitRepo
from app.git.runner import GitCommandError
from app.git.upm import UpmPackage, UpmDependency
from app.i18n import t
from app.ui.ui_translator import UiTranslator

_UI_FILE = Path(__file__).with_name("upm_dialog.ui")

_FOLDER = "__folder__"   # sourceCombo data: link the working folder itself


def _is_local(url: str) -> bool:
    return url.startswith(("/", "file://"))


class UpmDialog(QDialog):
    """What to put into a Unity project's Packages/manifest.json to install
    this repository's package: from a remote (a version = a tag) or straight
    from the working folder."""

    # widgets created by loadUi from upm_dialog.ui
    packageLabel: QLabel
    sourceCombo: QComboBox
    revisionCombo: QComboBox
    urlEdit: QLineEdit
    copyUrlButton: QPushButton
    lineEdit: QLineEdit
    copyLineButton: QPushButton
    warningLabel: QLabel
    buttonBox: QDialogButtonBox

    def __init__(self, repo: GitRepo, package: UpmPackage, tag: str = "", parent=None):
        super().__init__(parent)
        self._repo = repo
        self._package = package
        self._dependency = UpmDependency(package)
        uic.loadUi(_UI_FILE, self)
        UiTranslator().apply(self)

        title = package.display_name or package.name
        version = f"  v{package.version}" if package.version else ""
        where = f"  ({package.subpath}/)" if package.subpath else ""
        self.packageLabel.setText(f"<b>{title}</b>  —  {package.name}{version}{where}")

        self._fill_sources()
        self._fill_revisions(tag)

        self.sourceCombo.currentIndexChanged.connect(self._update)
        self.revisionCombo.currentIndexChanged.connect(self._update)
        self.copyUrlButton.clicked.connect(lambda: self._copy(self.urlEdit.text(), self.copyUrlButton))
        self.copyLineButton.clicked.connect(lambda: self._copy(self.lineEdit.text(), self.copyLineButton))
        self.buttonBox.rejected.connect(self.reject)
        self._update()

    def _fill_sources(self):
        try:
            remotes = self._repo.get_remotes()
        except GitCommandError:
            remotes = []
        seen = set()
        # local stores first: that is what the feature is mostly for
        for remote in sorted(remotes, key=lambda r: not _is_local(r.fetch_url)):
            if remote.name in seen:
                continue
            seen.add(remote.name)
            self.sourceCombo.addItem(f"{remote.name}:  {remote.fetch_url}", remote.fetch_url)
        self.sourceCombo.addItem(t("upm.source_folder"), _FOLDER)

    def _fill_revisions(self, wanted_tag: str):
        run = self._repo.runner.run
        try:
            tags = run(["tag", "--sort=-v:refname"]).split()
        except GitCommandError:
            tags = []
        try:
            branches = run(["for-each-ref", "--format=%(refname:short)", "refs/heads/"]).split()
        except GitCommandError:
            branches = []
        # item data is "kind:name" — PyQt's findData can't compare tuples
        self.revisionCombo.addItem(t("upm.revision_default"), "")
        for tag in tags:
            self.revisionCombo.addItem(t("upm.revision_tag", name=tag), f"tag:{tag}")
        for branch in branches:
            self.revisionCombo.addItem(t("upm.revision_branch", name=branch), f"branch:{branch}")
        index = self.revisionCombo.findData(f"tag:{wanted_tag}") if wanted_tag else -1
        if index < 0 and tags:
            index = 1    # newest tag: a fixed version is what a manifest should point at
        self.revisionCombo.setCurrentIndex(max(index, 0))

    def _update(self, *_):
        source = self.sourceCombo.currentData()
        kind, _, name = (self.revisionCombo.currentData() or "").partition(":")
        folder = source == _FOLDER
        self.revisionCombo.setEnabled(not folder)
        if folder:
            url = UpmDependency.folder_url(self._repo.path, self._package)
        else:
            url = self._dependency.url(source, name)
        self.urlEdit.setText(url)
        self.lineEdit.setText(self._dependency.line(url))
        self.warningLabel.setText(self._warning(source, kind, name))

    def _warning(self, source: str, kind: str, name: str) -> str:
        if source == _FOLDER:
            return t("upm.warn_folder")
        if not name:
            return ""
        if not _is_local(source):
            return t("upm.warn_push_remote", name=name)
        # a store on this disk answers instantly: check the version is really there
        ref = f"refs/tags/{name}" if kind == "tag" else f"refs/heads/{name}"
        try:
            found = self._repo.runner.run(["ls-remote", source, ref]).strip()
        except GitCommandError:
            return t("upm.warn_unreachable", url=source)
        return "" if found else t("upm.warn_not_pushed", name=name)

    def _copy(self, text: str, button: QPushButton):
        QApplication.clipboard().setText(text)
        button.setText(t("upm.copied"))
        QTimer.singleShot(1500, lambda: button.setText(t("upm.copy")))


def open_upm_dialog(repo: GitRepo, tag: str = "", parent=None) -> bool:
    """Show the dialog if the repository holds a Unity package; False when it doesn't."""
    package = UpmPackage.find(repo.path)
    if package is None:
        return False
    UpmDialog(repo, package, tag, parent).exec()
    return True


def repo_has_upm_package(path: str) -> bool:
    return os.path.isdir(path) and UpmPackage.find(path) is not None
