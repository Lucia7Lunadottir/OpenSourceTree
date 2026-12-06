import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from app.config import Account
from app.git import hosting
from app.git.hosting import HostingError
from app.git.local_storage import LocalStorage, LocalStorageError, RemoteExistsError, StorageAttacher
from app.git.unity_project import UnityProjectTemplate, lfs_available
from app.git.repo import GitRepo
from app.git.repo_creator import RepoCreator, NoRemote, StorageRemote, HostedRemote, UrlRemote
from app.git.runner import GitCommandError
from app.git.upm import UpmTemplate, UpmPackage, UpmDependency, is_valid_package_id
from app.ui.file_reveal import FileRevealer

_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
os.environ.update({k: v for k, v in _ENV.items() if k.startswith("GIT_")})


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, env=_ENV,
                          capture_output=True, text=True).stdout


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _repo_with_commit(self, name="work") -> GitRepo:
        folder = self.root / name
        folder.mkdir()
        _git(folder, "init", "-q", "-b", "main")
        (folder / "a.txt").write_text("a\n")
        _git(folder, "add", ".")
        _git(folder, "commit", "-q", "-m", "first")
        return GitRepo(str(folder))


class BatchDeleteTests(_Tmp):
    def test_drop_many_stashes_removes_exactly_the_chosen_ones(self):
        repo = self._repo_with_commit()
        for i in range(5):
            (Path(repo.path) / "a.txt").write_text(f"v{i}\n")
            _git(repo.path, "stash", "push", "-q", "-m", f"s{i}")
        # stash@{0}=s4 … stash@{4}=s0; drop s4, s2, s0 (indexes 0, 2, 4), in any order
        repo.stash_drop_many([2, 0, 4])
        left = [s.message for s in repo.get_stashes()]
        self.assertEqual(len(left), 2)
        self.assertTrue(left[0].endswith("s3") and left[1].endswith("s1"), left)

    def test_naive_ascending_order_would_drop_wrong_stash(self):
        # negative control: dropping 0 then 2 in ascending order hits a different stash
        repo = self._repo_with_commit()
        for i in range(3):
            (Path(repo.path) / "a.txt").write_text(f"v{i}\n")
            _git(repo.path, "stash", "push", "-q", "-m", f"s{i}")
        repo.stash_drop(0)
        with self.assertRaises(GitCommandError):
            repo.stash_drop(2)   # only 2 left: stash@{2} no longer exists

    def test_delete_branches_and_unmerged_needs_force(self):
        repo = self._repo_with_commit()
        _git(repo.path, "branch", "b1")
        _git(repo.path, "branch", "b2")
        _git(repo.path, "checkout", "-q", "-b", "unmerged")
        (Path(repo.path) / "u.txt").write_text("u\n")
        _git(repo.path, "add", ".")
        _git(repo.path, "commit", "-q", "-m", "u")
        _git(repo.path, "checkout", "-q", "main")
        repo.delete_branches(["b1", "b2"])
        names = {b.name for b in repo.get_branches()}
        self.assertNotIn("b1", names)
        self.assertNotIn("b2", names)
        with self.assertRaises(GitCommandError):
            repo.delete_branches(["unmerged"])
        repo.delete_branches(["unmerged"], force=True)
        self.assertNotIn("unmerged", {b.name for b in repo.get_branches()})

    def test_delete_remote_branches_and_tags(self):
        repo = self._repo_with_commit()
        bare = LocalStorage(str(self.root / "store")).create("proj")
        repo.add_remote("origin", bare)
        for b in ("x", "y", "keep"):
            _git(repo.path, "branch", b)
        _git(repo.path, "tag", "t1")
        _git(repo.path, "tag", "t2")
        _git(repo.path, "push", "-q", "origin", "main", "x", "y", "keep", "--tags")
        _git(repo.path, "fetch", "-q", "origin")

        repo.delete_remote_branches([("origin", "x"), ("origin", "y")])
        heads = _git(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
        self.assertEqual(sorted(heads), ["keep", "main"])
        remote_names = {b.name for b in repo.get_branches() if b.is_remote}
        self.assertNotIn("origin/x", remote_names)
        self.assertIn("origin/keep", remote_names)

        repo.delete_tags(["t1", "t2"])
        self.assertEqual(repo.get_tags(), [])
        self.assertEqual(sorted(_git(bare, "tag").split()), ["t1", "t2"])  # still on the server
        repo.delete_remote_tags(["t1", "t2"])
        self.assertEqual(_git(bare, "tag").split(), [])


class LocalStorageTests(_Tmp):
    def test_create_bare_and_refuse_existing(self):
        storage = LocalStorage(str(self.root / "store"))
        path = storage.create("pkg", "main")
        self.assertTrue(path.endswith("pkg.git"))
        self.assertEqual(_git(path, "rev-parse", "--is-bare-repository").strip(), "true")
        self.assertEqual(_git(path, "symbolic-ref", "HEAD").strip(), "refs/heads/main")
        with self.assertRaises(LocalStorageError):
            storage.create("pkg")


class UpmTests(_Tmp):
    def test_package_ids(self):
        self.assertTrue(is_valid_package_id("com.company.my-tool"))
        for bad in ("com.company", "Com.Company.Tool", "com..tool", "tool", "com.company.tool "):
            self.assertFalse(is_valid_package_id(bad), bad)

    def test_template_files_and_metas(self):
        folder = self.root / "pkg"
        folder.mkdir()
        written = UpmTemplate("com.acme.my-tool", "My Tool", "2022.3", "me").write(str(folder))
        self.assertIn("package.json", written)
        self.assertTrue((folder / "Runtime" / "Acme.MyTool.asmdef").is_file())
        self.assertTrue((folder / "Editor" / "Acme.MyTool.Editor.asmdef").is_file())
        # every file and folder Unity imports has its .meta, and guids are unique
        for rel in ("package.json", "README.md", "CHANGELOG.md", "Runtime", "Editor",
                    "Runtime/Acme.MyTool.asmdef", "Editor/Acme.MyTool.Editor.asmdef"):
            self.assertTrue((folder / f"{rel}.meta").is_file(), rel)
        guids = [l.split()[1] for p in folder.rglob("*.meta")
                 for l in p.read_text().splitlines() if l.startswith("guid:")]
        self.assertEqual(len(guids), len(set(guids)))
        manifest = json.loads((folder / "package.json").read_text())
        self.assertEqual(manifest["name"], "com.acme.my-tool")
        # existing files are kept
        (folder / "README.md").write_text("mine\n")
        UpmTemplate("com.acme.my-tool", "X", "2022.3").write(str(folder))
        self.assertEqual((folder / "README.md").read_text(), "mine\n")

    def test_find_package_root_subfolder_and_npm(self):
        root = self.root / "r"
        (root / "Pkg").mkdir(parents=True)
        self.assertIsNone(UpmPackage.find(str(root)))
        (root / "package.json").write_text(json.dumps({"name": "my-npm-app", "version": "1.0.0"}))
        self.assertIsNone(UpmPackage.find(str(root)))   # npm project, not Unity
        (root / "Pkg" / "package.json").write_text(json.dumps(
            {"name": "com.acme.tool", "version": "1.2.0", "unity": "2022.3"}))
        found = UpmPackage.find(str(root))
        self.assertEqual((found.name, found.subpath), ("com.acme.tool", "Pkg"))

    def test_manifest_urls(self):
        pkg = UpmPackage("com.acme.tool", "1.0.0", "Tool")
        dep = UpmDependency(pkg)
        self.assertEqual(dep.url("/home/me/store/tool.git", "v1.0.0"),
                         "git+file:///home/me/store/tool.git#v1.0.0")
        self.assertEqual(dep.url("file:///s/tool.git"), "git+file:///s/tool.git")
        self.assertEqual(dep.url("https://github.com/me/tool.git", "v2"),
                         "https://github.com/me/tool.git#v2")
        self.assertEqual(dep.url("https://gitlab.com/me/tool"), "git+https://gitlab.com/me/tool")
        self.assertEqual(dep.url("git@github.com:me/tool.git"), "git@github.com:me/tool.git")
        self.assertEqual(dep.line("X"), '"com.acme.tool": "X"')
        sub = UpmDependency(UpmPackage("com.acme.tool", "", "", "Pkg"))
        # Unity: ?path= must come before #revision
        self.assertEqual(sub.url("/s/t.git", "v1"), "git+file:///s/t.git?path=/Pkg#v1")


class _FakeApi(BaseHTTPRequestHandler):
    status = 201
    seen: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, self.headers.get("Authorization"), body))
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if type(self).status == 201:
            name = body["name"]
            reply = {"clone_url": f"https://h/me/{name}.git", "ssh_url": f"git@h:me/{name}.git",
                     "html_url": f"https://h/me/{name}",
                     "http_url_to_repo": f"https://h/me/{name}.git",
                     "ssh_url_to_repo": f"git@h:me/{name}.git", "web_url": f"https://h/me/{name}"}
        else:
            reply = {"message": "Repository creation failed.",
                     "errors": [{"message": "name already exists on this account"}]}
        self.wfile.write(json.dumps(reply).encode())

    def log_message(self, *args):
        pass


class HostingTests(_Tmp):
    def setUp(self):
        super().setUp()
        _FakeApi.seen = []
        _FakeApi.status = 201
        self.server = HTTPServer(("127.0.0.1", 0), _FakeApi)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.api = f"http://127.0.0.1:{self.server.server_port}"

    def _account(self, provider):
        return Account(provider=provider, token="TKN", api_url=self.api)

    def test_github_and_gitlab_requests(self):
        made = hosting.host_for(self._account("github")).create_repository("proj", "d", True)
        self.assertEqual(made.ssh_url, "git@h:me/proj.git")
        path, auth, body = _FakeApi.seen[-1]
        self.assertEqual((path, auth), ("/user/repos", "Bearer TKN"))
        self.assertEqual(body, {"name": "proj", "description": "d", "private": True, "auto_init": False})
        hosting.host_for(self._account("gitlab")).create_repository("proj", "", False)
        path, _, body = _FakeApi.seen[-1]
        self.assertEqual((path, body["visibility"]), ("/projects", "public"))
        hosting.host_for(self._account("gitea")).create_repository("proj", "", True)
        self.assertEqual(_FakeApi.seen[-1][1], "token TKN")

    def test_errors(self):
        _FakeApi.status = 422
        with self.assertRaises(HostingError) as ctx:
            hosting.host_for(self._account("github")).create_repository("proj", "", True)
        self.assertIn("name already exists", str(ctx.exception))
        with self.assertRaises(HostingError):
            hosting.host_for(Account(provider="github", token="", api_url=self.api))
        with self.assertRaises(HostingError):
            hosting.host_for(self._account("bitbucket"))
        self.assertFalse(hosting.supports(self._account("custom")))

    def test_creator_hosted_and_failure_leaves_disk_untouched(self):
        folder = self.root / "new" / "proj"
        (self.root / "new").mkdir()
        result = RepoCreator(str(folder), "main",
                             HostedRemote(self._account("github"), "proj", use_ssh=True)).create()
        self.assertEqual(result.web_url, "https://h/me/proj")
        self.assertEqual(_git(folder, "remote", "get-url", "origin").strip(), "git@h:me/proj.git")

        _FakeApi.status = 422
        other = self.root / "new" / "other"
        with self.assertRaises(HostingError):
            RepoCreator(str(other), "main", HostedRemote(self._account("github"), "other")).create()
        self.assertFalse(other.exists())


class CreatorTests(_Tmp):
    def test_storage_upm_roundtrip_unity_can_clone_tag(self):
        folder = self.root / "tool"
        result = RepoCreator(str(folder), "main", StorageRemote(str(self.root / "store"), "tool"),
                             [UpmTemplate("com.acme.tool", "Tool", "2022.3")]).create()
        self.assertIn("package.json", result.template_files)
        _git(folder, "add", ".")
        _git(folder, "commit", "-q", "-m", "first")
        _git(folder, "tag", "v0.1.0")
        _git(folder, "push", "-q", "-u", "origin", "main", "--tags")
        # what Unity does with the URL: a shallow clone of that tag from the store
        pkg = UpmPackage.find(str(folder))
        url = UpmDependency(pkg).url(result.remote_url, "v0.1.0")
        self.assertTrue(url.startswith("git+file:///") and url.endswith(".git#v0.1.0"), url)
        plain, tag = url[len("git+"):].split("#")
        out = self.root / "unity-clone"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", tag, plain, str(out)],
                       check=True, env=_ENV)
        self.assertTrue((out / "package.json").is_file())

    def test_no_remote_and_url_remote(self):
        a = RepoCreator(str(self.root / "a"), "dev", NoRemote()).create()
        self.assertEqual(_git(a.path, "remote").strip(), "")
        self.assertEqual(_git(a.path, "symbolic-ref", "--short", "HEAD").strip(), "dev")
        b = RepoCreator(str(self.root / "b"), "main", UrlRemote("git@x:y/z.git")).create()
        self.assertEqual(_git(b.path, "remote", "get-url", "origin").strip(), "git@x:y/z.git")


class StorageAttacherTests(_Tmp):
    def test_existing_repo_without_remote_gets_origin_and_upstream(self):
        repo = self._repo_with_commit()
        _git(repo.path, "branch", "feature")
        _git(repo.path, "tag", "v1")
        attacher = StorageAttacher(repo)
        self.assertEqual(attacher.default_remote_name(), "origin")
        path = attacher.attach(str(self.root / "store"), "work", "origin", push=True)
        self.assertEqual(sorted(_git(path, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()),
                         ["feature", "main"])
        self.assertEqual(_git(path, "tag").split(), ["v1"])
        self.assertEqual(_git(repo.path, "rev-parse", "--abbrev-ref", "main@{upstream}").strip(), "origin/main")

    def test_existing_upstream_is_kept_and_name_is_free(self):
        repo = self._repo_with_commit()
        github = LocalStorage(str(self.root / "fake-github")).create("w")
        repo.add_remote("origin", github)
        _git(repo.path, "push", "-q", "-u", "origin", "main")
        attacher = StorageAttacher(repo)
        self.assertEqual(attacher.default_remote_name(), "storage")
        attacher.attach(str(self.root / "store"), "work", "storage", push=True)
        self.assertEqual(_git(repo.path, "rev-parse", "--abbrev-ref", "main@{upstream}").strip(), "origin/main")
        with self.assertRaises(RemoteExistsError):
            attacher.attach(str(self.root / "store"), "other", "storage", push=False)
        self.assertFalse((self.root / "store" / "other.git").exists())  # nothing made on refusal

    def test_unborn_repo_only_adds_remote(self):
        folder = self.root / "empty"
        folder.mkdir()
        repo = GitRepo.init(str(folder))
        path = StorageAttacher(repo).attach(str(self.root / "store"), "empty", "origin", push=True)
        self.assertEqual(_git(repo.path, "remote", "get-url", "origin").strip(), path)
        self.assertEqual(_git(path, "for-each-ref").strip(), "")


class UnityProjectTests(_Tmp):
    def test_gitignore_merges_and_cache_stays_out(self):
        folder = self.root / "game"
        folder.mkdir()
        (folder / ".gitignore").write_text("my-secret.txt")      # no trailing newline
        repo = RepoCreator(str(folder), "main", NoRemote(), [UnityProjectTemplate(use_lfs=False)]).create()
        text = (folder / ".gitignore").read_text()
        self.assertTrue(text.startswith("my-secret.txt\n"))
        self.assertIn("/[Ll]ibrary/", text)
        self.assertFalse((folder / ".gitattributes").exists())
        # applying again adds nothing
        self.assertEqual(UnityProjectTemplate(False).apply(GitRepo(repo.path)), [])
        for rel in ("Library/cache.bin", "Temp/x", "Assets/Player.cs", "Assets/Player.cs.meta",
                    "ProjectSettings/ProjectSettings.asset", "Game.sln", "Logs/a.log"):
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text("x")
        status = _git(folder, "status", "--porcelain", "--untracked-files=all")
        self.assertIn("Assets/Player.cs.meta", status)
        self.assertIn("ProjectSettings/ProjectSettings.asset", status)
        for ignored in ("Library/", "Temp/", "Game.sln", "Logs/"):
            self.assertNotIn(ignored, status)

    @unittest.skipUnless(lfs_available(), "git-lfs not installed")
    def test_lfs_files_reach_local_store_and_come_back(self):
        folder = self.root / "game"
        result = RepoCreator(str(folder), "main", StorageRemote(str(self.root / "store"), "game"),
                             [UnityProjectTemplate(use_lfs=True)]).create()
        self.assertIn(".gitattributes", result.template_files)
        tex = os.urandom(300_000)
        (folder / "Assets").mkdir()
        (folder / "Assets" / "Rock.PNG").write_bytes(tex)          # upper-case extension too
        _git(folder, "add", ".")
        _git(folder, "commit", "-q", "-m", "first")
        self.assertIn("Assets/Rock.PNG", _git(folder, "lfs", "ls-files", "--name-only"))
        _git(folder, "push", "-q", "-u", "origin", "main")
        store = Path(result.remote_url)
        self.assertTrue(any((store / "lfs" / "objects").rglob("*")))
        clone = self.root / "clone"
        subprocess.run(["git", "clone", "-q", str(store), str(clone)], check=True, env=_ENV)
        self.assertEqual((clone / "Assets" / "Rock.PNG").read_bytes(), tex)


class RevealTests(_Tmp):
    def test_split_existing_and_deleted(self):
        (self.root / "dir" / "sub").mkdir(parents=True)
        (self.root / "dir" / "f.txt").write_text("x")
        revealer = FileRevealer(str(self.root))
        existing, folders = revealer._split(["dir/f.txt", "dir/sub/gone.txt", "gone/deep/x.txt", "dir"])
        self.assertEqual(existing, [str(self.root / "dir" / "f.txt"), str(self.root / "dir")])
        self.assertEqual(folders, [str(self.root / "dir" / "sub"), str(self.root)])


if __name__ == "__main__":
    unittest.main()
