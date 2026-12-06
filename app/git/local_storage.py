"""A store of bare repositories in a folder on this computer.

A bare repository (`name.git`, no working files) is what a server keeps: it can
be pushed to, pulled and cloned from like GitHub, but lives on a local disk —
a second drive makes it a backup. Unity can install packages from it too
(see `upm.py`).
"""
import os

from .runner import GitRunner


class LocalStorageError(Exception):
    """The store already holds a non-empty repository at this path."""


class RemoteExistsError(Exception):
    """The repository already has a remote of this name."""


class LocalStorage:
    def __init__(self, folder: str):
        self.folder = os.path.realpath(os.path.expanduser(folder))

    def path_for(self, name: str) -> str:
        return os.path.join(self.folder, name if name.endswith(".git") else f"{name}.git")

    def create(self, name: str, branch: str = "main") -> str:
        """Create an empty bare repository; its HEAD names `branch`, so clones check it out."""
        path = self.path_for(name)
        if os.path.exists(path) and os.listdir(path):
            raise LocalStorageError(path)
        os.makedirs(path, exist_ok=True)
        GitRunner(path).run(["init", "--bare", "-b", branch])
        return path


class StorageAttacher:
    """Gives an existing repository a store on disk: creates `name.git`, adds it
    as a remote and, if asked, copies every branch and tag there (LFS files go
    along through git-lfs's pre-push hook)."""

    def __init__(self, repo):
        self._repo = repo

    def default_remote_name(self) -> str:
        names = {r.name for r in self._repo.get_remotes()}
        if "origin" not in names:
            return "origin"
        candidate, n = "storage", 2
        while candidate in names:
            candidate, n = f"storage{n}", n + 1
        return candidate

    def attach(self, storage_dir: str, name: str, remote_name: str, push: bool) -> str:
        repo = self._repo
        if remote_name in {r.name for r in repo.get_remotes()}:
            raise RemoteExistsError(remote_name)
        head = repo.get_head()
        detached = head in ("", "HEAD")
        branch = "main" if detached else head
        path = LocalStorage(storage_dir).create(name, branch)
        repo.add_remote(remote_name, path)
        if push and not repo.is_unborn():
            repo.runner.run(["push", remote_name, "--all"])
            repo.runner.run(["push", remote_name, "--tags"])
            if repo.lfs_is_enabled():
                # the pre-push hook already sent what the pushed commits need;
                # this also covers clones where the hook isn't installed
                repo.runner.run(["lfs", "push", "--all", remote_name])
            if not detached:
                self._track_if_untracked(remote_name, branch)
        return path

    def _track_if_untracked(self, remote_name: str, branch: str) -> None:
        """Link the current branch to the store only when it has no upstream yet
        (an existing GitHub upstream stays as it is)."""
        try:
            self._repo.runner.run(["rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"])
        except Exception:
            self._repo.runner.run(["branch", f"--set-upstream-to={remote_name}/{branch}", branch])
