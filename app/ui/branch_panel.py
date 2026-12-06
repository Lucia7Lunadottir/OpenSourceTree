from app.ui import theme
from PyQt6.QtWidgets import (
    QTreeWidget, QTreeWidgetItem, QTreeWidgetItemIterator, QMenu, QMessageBox, QInputDialog,
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QDialogButtonBox, QAbstractItemView
)
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QIcon, QColor

from app.i18n import t
from app.git.repo import GitRepo
from app.git.models import BranchInfo, TagInfo, StashInfo
from app.constants import BranchType
from app.workers.git_worker import GitWorker
from PyQt6.QtCore import QThreadPool


class BranchPanel(QTreeWidget):
    branch_checked_out = pyqtSignal(str)
    refresh_requested = pyqtSignal()
    status_message = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    upm_requested = pyqtSignal(str)   # tag name: show the Unity manifest line for it

    def __init__(self, repo: GitRepo, parent=None):
        super().__init__(parent)
        self._repo = repo
        self._upm_available = False   # set by the tab when the repository is a Unity package
        self._is_first_load = True
        self._setup_ui()
        self.refresh()

    def _setup_ui(self):
        self.setHeaderHidden(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        # Enable multiple selection (Ctrl / Shift)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.customContextMenuRequested.connect(self._context_menu)
        self.itemDoubleClicked.connect(self._on_double_click)
        self.setIndentation(12)

    def refresh(self):
        # Save current expansion states of sections
        expanded_sections = {}
        for i in range(self.topLevelItemCount()):
            item = self.topLevelItem(i)
            expanded_sections[item.text(0)] = item.isExpanded()

        # Save all selected items identities
        saved_selected_keys = set()
        for item in self.selectedItems():
            d = item.data(0, Qt.ItemDataRole.UserRole)
            if d:
                kind, obj = d
                saved_selected_keys.add((kind, obj.name))

        # Save active current item identity
        current = self.currentItem()
        saved_current_key = None
        if current:
            d = current.data(0, Qt.ItemDataRole.UserRole)
            if d:
                kind, obj = d
                saved_current_key = (kind, obj.name)

        self.clear()
        try:
            branches = self._repo.get_branches()
            tags = self._repo.get_tags()
            stashes = self._repo.get_stashes()
        except Exception as e:
            self.error_occurred.emit(str(e))
            return

        # LOCAL BRANCHES
        local_root = self._make_section(t("branch_panel.local"))
        for b in branches:
            if not b.is_remote:
                item = QTreeWidgetItem([b.name])
                item.setData(0, Qt.ItemDataRole.UserRole, ("branch", b))
                if b.is_current:
                    font = item.font(0)
                    font.setBold(True)
                    item.setFont(0, font)
                    theme.foreground(item, 0, QColor("#4ec9b0"))
                local_root.addChild(item)

        # REMOTE BRANCHES
        remote_root = self._make_section(t("branch_panel.remote"))
        for b in branches:
            if b.is_remote:
                item = QTreeWidgetItem([b.name])
                item.setData(0, Qt.ItemDataRole.UserRole, ("branch", b))
                theme.foreground(item, 0, QColor("#9cdcfe"))
                remote_root.addChild(item)

        # TAGS
        tags_root = self._make_section(t("branch_panel.tags"))
        for tag in tags:
            item = QTreeWidgetItem([tag.name])
            item.setData(0, Qt.ItemDataRole.UserRole, ("tag", tag))
            theme.foreground(item, 0, QColor("#dcdcaa"))
            tags_root.addChild(item)

        # STASHES
        stash_root = self._make_section(t("branch_panel.stashes"))
        for s in stashes:
            label = f"{s.name}: {s.message}" if s.message else s.name
            item = QTreeWidgetItem([label])
            item.setData(0, Qt.ItemDataRole.UserRole, ("stash", s))
            theme.foreground(item, 0, QColor("#ce9178"))
            stash_root.addChild(item)

        # Restore expansion state or expand all if first load
        for i in range(self.topLevelItemCount()):
            item = self.topLevelItem(i)
            title = item.text(0)
            if self._is_first_load:
                item.setExpanded(True)
            elif title in expanded_sections:
                item.setExpanded(expanded_sections[title])
        
        self._is_first_load = False

        # Restore previously selected items and focus
        if saved_selected_keys or saved_current_key:
            self.blockSignals(True)
            it = QTreeWidgetItemIterator(self)
            while it.value():
                item = it.value()
                d = item.data(0, Qt.ItemDataRole.UserRole)
                if d:
                    kind, obj = d
                    item_key = (kind, obj.name)
                    if item_key in saved_selected_keys:
                        item.setSelected(True)
                    if item_key == saved_current_key:
                        self.setCurrentItem(item)
                it += 1
            self.blockSignals(False)

    def set_upm_available(self, available: bool) -> None:
        self._upm_available = available

    def _make_section(self, title: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem(self, [title])
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        theme.foreground(item, 0, QColor("#888888"))
        return item

    def _on_double_click(self, item: QTreeWidgetItem, column: int):
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data is None:
            return
        kind, obj = data
        if kind != "branch":
            return
        if obj.is_remote:
            self._checkout_remote(obj.name)
        else:
            self._checkout(obj.name)

    def _selected_of_kind(self, kind: str, remote: bool | None = None) -> list:
        """Objects of one kind among the selected rows, in display order.
        For branches `remote` picks local (False) or remote-tracking (True) ones."""
        found = []
        for item in self.selectedItems():
            data = item.data(0, Qt.ItemDataRole.UserRole)
            if not data or data[0] != kind:
                continue
            obj = data[1]
            if kind == "branch" and obj.is_remote != remote:
                continue
            found.append(obj)
        return found

    def _context_menu(self, pos):
        item = self.itemAt(pos)
        if item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data is None:
            return
        kind, obj = data
        # several rows of the clicked kind selected → the menu acts on all of them
        group = self._selected_of_kind(kind, obj.is_remote if kind == "branch" else None)
        if item.isSelected() and len(group) > 1:
            menu = self._batch_menu(kind, obj, group)
            menu.exec(self.mapToGlobal(pos))
            return
        menu = QMenu(self)

        if kind == "branch":
            if not obj.is_remote:
                menu.addAction(t("branch.checkout"), lambda: self._checkout(obj.name))
                menu.addAction(t("branch.merge_into"), lambda: self._merge(obj.name))
                menu.addAction(t("branch.rebase_onto"), lambda: self._rebase(obj.name))
                menu.addSeparator()
                menu.addAction(t("branch.rename"), lambda: self._rename_branch(obj.name))
                menu.addAction(t("branch.delete"), lambda: self._delete_branch(obj.name, force=False))
                menu.addAction(t("branch.force_delete"), lambda: self._delete_branch(obj.name, force=True))
                if obj.tracking:
                    menu.addSeparator()
                    menu.addAction(t("branch.push"), lambda: self._push_branch(obj.name))
                    menu.addAction(t("branch.pull"), lambda: self._pull_branch(obj.name))
            else:
                menu.addAction(t("branch.checkout_local"), lambda: self._checkout_remote(obj.name))
                if not obj.name.endswith("/HEAD"):
                    menu.addSeparator()
                    menu.addAction(t("branch.delete_remote"), lambda: self._delete_remote_branches([obj]))

        elif kind == "tag":
            menu.addAction(t("branch.push_tag"), lambda: self._push_tag(obj.name))
            if self._upm_available:
                menu.addAction(t("upm.menu_tag"), lambda: self.upm_requested.emit(obj.name))
            menu.addSeparator()
            menu.addAction(t("branch.delete_tag"), lambda: self._delete_tags([obj.name]))

        elif kind == "stash":
            menu.addAction(t("branch.stash_apply"), lambda: self._stash_apply(obj.index))
            menu.addAction(t("branch.stash_pop"), lambda: self._stash_pop(obj.index))
            menu.addAction(t("branch.stash_drop"), lambda: self._stash_drop(obj.index))

        menu.exec(self.mapToGlobal(pos))

    def _batch_menu(self, kind: str, clicked, group: list) -> QMenu:
        menu = QMenu(self)
        n = len(group)
        if kind == "branch" and not clicked.is_remote:
            menu.addAction(t("batch.delete_branches", n=n), lambda: self._delete_branches(group, force=False))
            menu.addAction(t("batch.force_delete_branches", n=n), lambda: self._delete_branches(group, force=True))
        elif kind == "branch":
            menu.addAction(t("batch.delete_remote_branches", n=n), lambda: self._delete_remote_branches(group))
        elif kind == "tag":
            menu.addAction(t("batch.delete_tags", n=n), lambda: self._delete_tags([g.name for g in group]))
        elif kind == "stash":
            menu.addAction(t("batch.drop_stashes", n=n), lambda: self._drop_stashes(group))
        return menu

    def _confirm_many(self, title: str, text: str, names: list[str], danger: bool = True) -> bool:
        """Yes/No question that lists every affected name (long lists are cut, with a count)."""
        shown = names[:20]
        listing = "\n".join(f"  • {n}" for n in shown)
        if len(names) > len(shown):
            listing += "\n" + t("batch.and_more", n=len(names) - len(shown))
        box = QMessageBox(QMessageBox.Icon.Warning if danger else QMessageBox.Icon.Question,
                          title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setInformativeText(listing)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _delete_branches(self, branches: list, force: bool):
        current = [b.name for b in branches if b.is_current]
        names = [b.name for b in branches if not b.is_current]
        if not names:
            QMessageBox.information(self, t("batch.title"), t("batch.only_current", name=current[0]))
            return
        text = t("batch.confirm_force_branches" if force else "batch.confirm_branches", n=len(names))
        if current:
            text += "\n\n" + t("batch.current_skipped", name=current[0])
        if self._confirm_many(t("batch.title"), text, names, danger=force):
            self._run(self._repo.delete_branches, names, force,
                      success_msg=t("batch.done_branches", n=len(names)))

    def _delete_remote_branches(self, branches: list):
        refs = []
        for b in branches:
            if b.name.endswith("/HEAD"):
                continue  # a pointer to the default branch, not a branch of its own
            remote = b.remote or b.name.split("/", 1)[0]
            refs.append((remote, b.name[len(remote) + 1:]))
        if not refs:
            return
        names = [f"{r}/{n}" for r, n in refs]
        if self._confirm_many(t("batch.title"), t("batch.confirm_remote_branches", n=len(refs)), names):
            self._run(self._repo.delete_remote_branches, refs,
                      success_msg=t("batch.done_remote_branches", n=len(refs)))

    def _drop_stashes(self, stashes: list):
        labels = [f"{s.name}: {s.message}" if s.message else s.name for s in stashes]
        if self._confirm_many(t("batch.title"), t("batch.confirm_stashes", n=len(stashes)), labels):
            self._run(self._repo.stash_drop_many, [s.index for s in stashes],
                      success_msg=t("batch.done_stashes", n=len(stashes)))

    def _run(self, fn, *args, success_msg="Done", refresh=True):
        worker = GitWorker(fn, *args)
        def on_result(_):
            self.status_message.emit(success_msg)
            if refresh:
                self.refresh_requested.emit()
        def on_error(e):
            self.error_occurred.emit(e)
            if refresh:
                self.refresh_requested.emit()  # refresh even on error — conflicts must be shown
        worker.signals.result.connect(on_result)
        worker.signals.error.connect(on_error)
        QThreadPool.globalInstance().start(worker)

    def _checkout(self, name: str):
        self._run(self._repo.checkout, name, success_msg=f"Checked out {name}")
        self.branch_checked_out.emit(name)

    def _checkout_remote(self, name: str):
        """Checkout a remote branch, e.g. origin/main.

        `checkout -b <local> --track <remote>` unconditionally fails with
        "branch already exists" if a local branch of that short name is
        already there, so check first and just switch to it instead of
        assuming a clean state.
        """
        local_name = name.split("/", 1)[-1] if "/" in name else name
        try:
            local_exists = any(
                not b.is_remote and b.name == local_name for b in self._repo.get_branches()
            )
        except Exception:
            local_exists = False
        if local_exists:
            self._checkout(local_name)
            return
        self._run(
            self._repo.runner.run,
            ["checkout", "-b", local_name, "--track", name],
            success_msg=f"Checked out {local_name}",
        )
        self.branch_checked_out.emit(local_name)

    def _merge(self, name: str):
        try:
            current = self._repo.get_head()
        except Exception:
            current = "HEAD"
        ret = QMessageBox.question(
            self,
            t("branch.merge_confirm.title"),
            t("branch.merge_confirm.text", branch=name, current=current),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._run(self._repo.merge, name, success_msg=f"Merged {name}")

    def _rebase(self, name: str):
        try:
            current = self._repo.get_head()
        except Exception:
            current = "HEAD"
        ret = QMessageBox.question(
            self,
            t("branch.rebase_confirm.title"),
            t("branch.rebase_confirm.text", branch=name, current=current),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._run(self._repo.rebase, name, success_msg=f"Rebased onto {name}")

    def _rename_branch(self, old_name: str):
        new_name, ok = QInputDialog.getText(
            self, "Rename Branch", f"New name for '{old_name}':", text=old_name
        )
        if ok and new_name and new_name != old_name:
            self._run(self._repo.rename_branch, old_name, new_name, success_msg=f"Renamed to {new_name}")

    def _delete_branch(self, name: str, force: bool):
        ret = QMessageBox.question(
            self,
            "Delete Branch",
            f"Delete branch '{name}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._run(self._repo.delete_branch, name, force, success_msg=f"Deleted {name}")

    def _push_tag(self, name: str):
        self._run(self._repo.push_tag, name, success_msg=t("status.tag_pushed", name=name))

    def _delete_tags(self, names: list[str]):
        dlg = QDialog(self)
        dlg.setWindowTitle(t("branch_dialog.title.delete"))
        dlg.setMinimumWidth(430)

        vbox = QVBoxLayout(dlg)
        vbox.setSpacing(10)

        title = (t("tag.delete.text", name=names[0]) if len(names) == 1
                 else t("batch.confirm_tags", n=len(names)))
        lbl_title = QLabel(title)
        theme.style(lbl_title, "font-weight: bold;")
        vbox.addWidget(lbl_title)

        if len(names) > 1:
            shown = names[:20]
            listing = "\n".join(f"  • {n}" for n in shown)
            if len(names) > len(shown):
                listing += "\n" + t("batch.and_more", n=len(names) - len(shown))
            vbox.addWidget(QLabel(listing))

        lbl_info = QLabel(t("tag.delete.info"))
        lbl_info.setWordWrap(True)
        theme.style(lbl_info, "color: #aaa; font-size: 11px;")
        vbox.addWidget(lbl_info)

        vbox.addSpacing(4)

        hbox = QHBoxLayout()
        cancel_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        cancel_box.rejected.connect(dlg.reject)
        local_btn  = QPushButton(t("tag.delete.local_only"))
        remote_btn = QPushButton(t("tag.delete.local_and_remote"))
        theme.style(remote_btn, "color: #f44747;")
        hbox.addWidget(cancel_box)
        hbox.addStretch()
        hbox.addWidget(local_btn)
        hbox.addWidget(remote_btn)
        vbox.addLayout(hbox)

        _result = [None]
        local_btn.clicked.connect(lambda: (_result.__setitem__(0, "local"),  dlg.accept()))
        remote_btn.clicked.connect(lambda: (_result.__setitem__(0, "remote"), dlg.accept()))

        dlg.exec()

        if len(names) == 1:
            done_local = t("tag.delete.success_local", name=names[0])
            done_remote = t("tag.delete.success_remote", name=names[0])
        else:
            done_local = t("batch.done_tags_local", n=len(names))
            done_remote = t("batch.done_tags_remote", n=len(names))
        if _result[0] == "local":
            worker = GitWorker(self._repo.delete_tags, names)
            worker.signals.result.connect(lambda _: (
                self.status_message.emit(done_local),
                self.refresh(),
            ))
            worker.signals.error.connect(lambda e: self.error_occurred.emit(e))
            QThreadPool.globalInstance().start(worker)
        elif _result[0] == "remote":
            self._run_delete_tags_remote(names, done_remote)

    def _run_delete_tags_remote(self, names: list[str], done_msg: str):
        """Delete tags locally first, then from the remote."""
        local_worker = GitWorker(self._repo.delete_tags, names)

        def _after_local(_):
            remote_worker = GitWorker(self._repo.delete_remote_tags, names)
            remote_worker.signals.result.connect(
                lambda _: (
                    self.status_message.emit(done_msg),
                    self.refresh(),
                    self.refresh_requested.emit(),
                )
            )
            remote_worker.signals.error.connect(self._on_remote_tag_delete_error)
            QThreadPool.globalInstance().start(remote_worker)

        local_worker.signals.result.connect(_after_local)
        local_worker.signals.error.connect(lambda e: self.error_occurred.emit(e))
        QThreadPool.globalInstance().start(local_worker)

    def _on_remote_tag_delete_error(self, error: str):
        self.refresh()
        self.refresh_requested.emit()
        QMessageBox.warning(
            self,
            t("tag.delete.remote_error_title"),
            t("tag.delete.remote_error_text", error=error),
        )

    def _push_branch(self, name: str):
        self._run(self._repo.push, "", name, success_msg=f"Pushed {name}")

    def _pull_branch(self, name: str):
        self._run(self._repo.pull, "", name, success_msg=f"Pulled {name}")

    def _stash_apply(self, index: int):
        ret = QMessageBox.question(
            self, t("stash_apply.dialog_title"),
            t("stash_apply.dialog_text"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._run(self._repo.stash_apply, index, success_msg=t("stash_pop.success"))

    def _stash_pop(self, index: int):
        ret = QMessageBox.question(
            self, t("stash_pop.dialog_title"),
            t("stash_pop.dialog_text"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._run(self._repo.stash_pop, index, success_msg=t("stash_pop.success"))

    def _stash_drop(self, index: int):
        ret = QMessageBox.warning(
            self, t("stash_drop.dialog_title"),
            t("stash_drop.dialog_text"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._run(self._repo.stash_drop, index, success_msg=t("stash_drop.success"))