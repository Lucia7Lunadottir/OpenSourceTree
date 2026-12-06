"""Unity packages (UPM) kept in git repositories.

Unity's Package Manager installs a package straight from a git repository,
including one on this computer:

    "com.company.tool": "git+file:///home/me/git-storage/tool.git#v1.0.0"

so a folder of bare repositories works as a private package store, with tags
as versions. This module knows the three parts of that:

* `UpmTemplate`  — writes a minimal package skeleton (package.json, Runtime/,
                   Editor/, their .asmdef files and the .meta files Unity needs:
                   git packages are read-only, so Unity can't create metas itself).
* `UpmPackage`   — finds the package.json inside a repository.
* `UpmDependency` — turns a remote URL plus a tag into the manifest.json line.
"""
import json
import os
import re
import uuid
from dataclasses import dataclass

PACKAGE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9\-_]*(\.[a-z0-9][a-z0-9\-_]*){2,}$")


def is_valid_package_id(package_id: str) -> bool:
    """Unity's rule: reverse-domain, lower case, at least three parts (com.company.tool)."""
    return bool(PACKAGE_ID_RE.match(package_id)) and len(package_id) <= 214


# ── Skeleton ──────────────────────────────────────────────────────────────────

_META_TAIL = "  externalObjects: {}\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n"


def _meta(importer: str, folder: bool = False) -> str:
    head = f"fileFormatVersion: 2\nguid: {uuid.uuid4().hex}\n"
    if folder:
        head += "folderAsset: yes\n"
    return f"{head}{importer}:\n{_META_TAIL}"


class UpmTemplate:
    """Writes a minimal UPM package into a folder. Existing files are never overwritten."""

    def __init__(self, package_id: str, display_name: str, unity_version: str, author: str = ""):
        self.package_id = package_id
        self.display_name = display_name or package_id
        self.unity_version = unity_version
        self.author = author

    @property
    def assembly_name(self) -> str:
        """com.company.my-tool → Company.MyTool (the C# assembly / namespace)."""
        parts = self.package_id.split(".")[1:]
        return ".".join("".join(w.capitalize() for w in re.split(r"[-_]", p)) for p in parts)

    def files(self) -> dict[str, str]:
        asm = self.assembly_name
        manifest: dict[str, object] = {
            "name": self.package_id,
            "version": "0.1.0",
            "displayName": self.display_name,
            "description": "",
            "unity": self.unity_version,
        }
        if self.author:
            manifest["author"] = {"name": self.author}
        runtime_asmdef = {"name": asm, "rootNamespace": asm, "references": [],
                          "autoReferenced": True}
        editor_asmdef = {"name": f"{asm}.Editor", "rootNamespace": f"{asm}.Editor",
                         "references": [asm], "includePlatforms": ["Editor"],
                         "autoReferenced": True}
        text = "TextScriptImporter"
        return {
            "package.json": json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            "package.json.meta": _meta("PackageManifestImporter"),
            "README.md": f"# {self.display_name}\n",
            "README.md.meta": _meta(text),
            "CHANGELOG.md": "# Changelog\n\n## [0.1.0]\n\n- First version.\n",
            "CHANGELOG.md.meta": _meta(text),
            "Runtime.meta": _meta("DefaultImporter", folder=True),
            f"Runtime/{asm}.asmdef": json.dumps(runtime_asmdef, indent=2) + "\n",
            f"Runtime/{asm}.asmdef.meta": _meta("AssemblyDefinitionImporter"),
            "Editor.meta": _meta("DefaultImporter", folder=True),
            f"Editor/{asm}.Editor.asmdef": json.dumps(editor_asmdef, indent=2) + "\n",
            f"Editor/{asm}.Editor.asmdef.meta": _meta("AssemblyDefinitionImporter"),
        }

    def apply(self, repo) -> list[str]:
        return self.write(repo.path)

    def write(self, folder: str) -> list[str]:
        """Create the files that don't exist yet; returns the ones written."""
        written = []
        for rel, content in self.files().items():
            path = os.path.join(folder, rel)
            if os.path.exists(path):
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            written.append(rel)
        return written


# ── Finding the package ──────────────────────────────────────────────────────

@dataclass
class UpmPackage:
    name: str
    version: str
    display_name: str
    subpath: str = ""          # "" when package.json is at the repository root

    @classmethod
    def find(cls, repo_root: str) -> "UpmPackage | None":
        """package.json at the root, else in a first-level folder (→ ?path= in the URL)."""
        found = cls._read(repo_root, "")
        if found:
            return found
        try:
            entries = sorted(os.scandir(repo_root), key=lambda e: e.name)
        except OSError:
            return None
        for entry in entries:
            if entry.is_dir() and not entry.name.startswith("."):
                found = cls._read(entry.path, entry.name)
                if found:
                    return found
        return None

    @classmethod
    def _read(cls, folder: str, subpath: str) -> "UpmPackage | None":
        try:
            with open(os.path.join(folder, "package.json"), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        name = data.get("name") if isinstance(data, dict) else None
        # npm projects have package.json too; a Unity package has a dotted name
        # and (almost always) the "unity" field.
        if not isinstance(name, str) or not is_valid_package_id(name):
            return None
        if "unity" not in data and "displayName" not in data:
            return None
        return cls(name, str(data.get("version", "")), str(data.get("displayName", "")), subpath)


# ── manifest.json line ───────────────────────────────────────────────────────

class UpmDependency:
    """Builds what goes into Packages/manifest.json for a package in git."""

    def __init__(self, package: UpmPackage):
        self._package = package

    @staticmethod
    def git_url(remote_url: str) -> str:
        """A remote URL in the form Unity recognises as git.

        Unity treats `file:` without `git+` or `.git` as a plain folder, so local
        stores become `git+file:///…`; https URLs without `.git` get `git+`."""
        url = remote_url.strip()
        if url.startswith("file://"):
            return "git+" + url
        if url.startswith("/"):
            return "git+file://" + url
        if url.startswith(("http://", "https://")) and not url.endswith(".git"):
            return "git+" + url
        return url

    def url(self, remote_url: str, revision: str = "") -> str:
        url = self.git_url(remote_url)
        if self._package.subpath:
            url += f"?path=/{self._package.subpath}"
        if revision:
            url += f"#{revision}"
        return url

    def line(self, url: str) -> str:
        return f'"{self._package.name}": "{url}"'

    @staticmethod
    def folder_url(repo_root: str, package: UpmPackage) -> str:
        """Linking the working folder itself (no versions: Unity sees live edits)."""
        path = os.path.join(repo_root, package.subpath) if package.subpath else repo_root
        return "file:" + path
