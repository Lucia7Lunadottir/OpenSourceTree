"""Creating a new, empty repository on a hosting service through its API.

Each service is one `RepoHost` subclass; `host_for(account)` picks it from the
account's provider. The token of the account (Settings → Accounts) is used:
GitHub needs the `repo` scope (classic) or "Administration: write" (fine-grained),
GitLab the `api` scope, Gitea `write:repository`.

Nothing is initialised on the server (no README / .gitignore commit), so the
first push of the local repository goes through without a history merge.
"""
import json
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import Account, PROVIDERS

_USER_AGENT = "OpenSourceTree"
_TIMEOUT = 20


@dataclass
class CreatedRemote:
    https_url: str
    ssh_url: str
    web_url: str


class HostingError(Exception):
    pass


class RepoHost(ABC):
    """One hosting service (GitHub, GitLab…) reached with one account's token."""

    def __init__(self, account: Account):
        self._account = account
        self._api = (account.api_url or PROVIDERS.get(account.provider, {}).get("api_url", "")).rstrip("/")
        if not self._api:
            raise HostingError("no_api")
        if not account.token:
            raise HostingError("no_token")

    @abstractmethod
    def create_repository(self, name: str, description: str, private: bool) -> CreatedRemote:
        ...

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._account.token}"}

    def _post(self, path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"{self._api}{path}",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "User-Agent": _USER_AGENT, **self._auth_headers()},
        )
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as err:
            raise HostingError(self._describe(err)) from err
        except urllib.error.URLError as err:
            raise HostingError(str(err.reason)) from err

    @staticmethod
    def _describe(err: urllib.error.HTTPError) -> str:
        """The service's own explanation ("name already exists on this account"…)."""
        try:
            body = json.loads(err.read() or b"{}")
        except ValueError:
            body = {}
        finally:
            err.close()
        parts = [f"HTTP {err.code}"]
        message = body.get("message")
        if isinstance(message, dict):            # GitLab: {"name": ["has already been taken"]}
            message = "; ".join(f"{k} {' '.join(map(str, v))}" for k, v in message.items())
        if message:
            parts.append(str(message))
        for detail in body.get("errors", []) or []:  # GitHub: [{"message": "..."}]
            if isinstance(detail, dict) and detail.get("message"):
                parts.append(detail["message"])
        return " — ".join(parts)


class GitHubHost(RepoHost):
    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._account.token}",
                "X-GitHub-Api-Version": "2022-11-28"}

    def create_repository(self, name, description, private):
        data = self._post("/user/repos", {"name": name, "description": description,
                                          "private": private, "auto_init": False})
        return CreatedRemote(data["clone_url"], data["ssh_url"], data["html_url"])


class GitLabHost(RepoHost):
    def create_repository(self, name, description, private):
        data = self._post("/projects", {"name": name, "path": name, "description": description,
                                        "visibility": "private" if private else "public",
                                        "initialize_with_readme": False})
        return CreatedRemote(data["http_url_to_repo"], data["ssh_url_to_repo"], data["web_url"])


class GiteaHost(RepoHost):
    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"token {self._account.token}"}

    def create_repository(self, name, description, private):
        data = self._post("/user/repos", {"name": name, "description": description,
                                          "private": private, "auto_init": False})
        return CreatedRemote(data["clone_url"], data["ssh_url"], data["html_url"])


_HOSTS: dict[str, type[RepoHost]] = {
    "github": GitHubHost,
    "gitlab": GitLabHost,
    "gitea": GiteaHost,
}


def supports(account: Account) -> bool:
    return account.provider in _HOSTS


def host_for(account: Account) -> RepoHost:
    cls = _HOSTS.get(account.provider)
    if cls is None:
        raise HostingError("unsupported")
    return cls(account)
