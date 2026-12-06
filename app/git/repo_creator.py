"""Creating a new repository: the local one plus, optionally, the place it pushes to.

The remote is one `RemoteSpec`: none, an address typed by hand, a bare
repository in the local store, or a new repository on GitHub / GitLab / Gitea.
The remote is made first — if the service refuses (name taken, bad token),
nothing has been touched on disk yet.
"""
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Protocol

from app.config import Account
from .hosting import CreatedRemote, host_for
from .local_storage import LocalStorage
from .repo import GitRepo


class RepoTemplate(Protocol):
    """Lays files into a just-created repository (Unity package, Unity project…)."""

    def apply(self, repo: GitRepo) -> list[str]:
        """Returns the paths it wrote."""
        ...


class RemoteSpec(ABC):
    @abstractmethod
    def provide(self, branch: str) -> str:
        """Make the remote exist if needed; return the URL to add as `origin` ("" = none)."""

    def web_url(self) -> str:
        """Page of the new repository on its service, if it has one."""
        return ""


class NoRemote(RemoteSpec):
    def provide(self, branch: str) -> str:
        return ""


@dataclass
class UrlRemote(RemoteSpec):
    url: str

    def provide(self, branch: str) -> str:
        return self.url


@dataclass
class StorageRemote(RemoteSpec):
    storage_dir: str
    name: str

    def provide(self, branch: str) -> str:
        return LocalStorage(self.storage_dir).create(self.name, branch)


@dataclass
class HostedRemote(RemoteSpec):
    account: Account
    name: str
    description: str = ""
    private: bool = True
    use_ssh: bool = False
    created: CreatedRemote | None = field(default=None, init=False)

    def provide(self, branch: str) -> str:
        self.created = host_for(self.account).create_repository(self.name, self.description, self.private)
        return self.created.ssh_url if self.use_ssh else self.created.https_url

    def web_url(self) -> str:
        return self.created.web_url if self.created else ""


@dataclass
class CreationResult:
    path: str
    remote_url: str = ""
    web_url: str = ""
    template_files: list[str] = field(default_factory=list)


class RepoCreator:
    def __init__(self, folder: str, branch: str, remote: RemoteSpec,
                 templates: list[RepoTemplate] | None = None):
        self._folder = folder
        self._branch = branch or "main"
        self._remote = remote
        self._templates = templates or []

    def create(self) -> CreationResult:
        url = self._remote.provide(self._branch)
        os.makedirs(self._folder, exist_ok=True)
        repo = GitRepo.init(self._folder, self._branch)
        written = [f for template in self._templates for f in template.apply(repo)]
        if url:
            repo.add_remote("origin", url)
        return CreationResult(repo.path, url, self._remote.web_url(), written)
