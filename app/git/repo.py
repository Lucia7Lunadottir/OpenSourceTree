import os
import re
from typing import Optional, Iterator
from .runner import GitRunner, GitCommandError
from .models import (
    CommitRecord, FileStatusEntry, BranchInfo, TagInfo,
    StashInfo, RemoteInfo, LfsFileEntry, CommitInfo
)
from .parser import (
    parse_commits, parse_file_status, parse_branches,
    parse_tags, parse_stashes, parse_remotes,
    LOG_FORMAT, RECORD_SEP
)
from .graph_layout import compute_graph_layout


class GitRepo:
    def __init__(self, path: str):
        # realpath (not abspath!) resolves symlinks in the path, e.g. when
        # $HOME itself is a symlink (Fedora Silverblue/Kinoite, NixOS,
        # some container/overlay setups). Using abspath there leaves
        # self.path pointing at a path that differs from what the rest of
        # the app / OS resolves, which surfaces as bogus "pathspec did not
        # match any files" errors from stage/unstage/discard after the
        # config dir (and thus cached bookmark paths) gets regenerated.
        self.path = os.path.realpath(path)
        self.runner = GitRunner(self.path)
        self._validate()
        self.path = self._resolve_toplevel()
        self.runner = GitRunner(self.path)

    @classmethod
    def init(cls, path: str, branch: str = "main") -> "GitRepo":
        """Create a repository in an existing folder, HEAD on the unborn `branch`."""
        GitRunner(path).run(["init", "-b", branch])
        return cls(path)

    def is_unborn(self) -> bool:
        """True while the repository has no commit at all (HEAD points at nothing)."""
        return not self._has_ref("HEAD")

    def _validate(self):
        self.runner.run(["rev-parse", "--git-dir"])

    def _resolve_toplevel(self) -> str:
        """Re-root to the actual working-tree top-level.

        `-C <path>` only controls where git starts its upward search for
        a repository — pathspecs returned by `status`/`diff` (and the
        pathspecs commands like `add`/`restore`/`stash push -- <path>`
        expect) are always relative to that true top-level. If `path` is
        a subdirectory of the repo rather than the root itself (e.g. a
        bookmark pointing one level too deep), read-only commands like
        status/log still "work" because they search upward, but any
        pathspec-bearing write fails with "pathspec ... did not match any
        files" since the path gets resolved one level too deep. Bare
        repos have no toplevel; keep self.path as-is then.
        """
        try:
            toplevel = self.runner.run(["rev-parse", "--show-toplevel"]).strip()
        except GitCommandError:
            return self.path
        return os.path.realpath(toplevel) if toplevel else self.path

    # ------------------------------------------------------------------ Log

    def get_commits(
        self,
        skip: int = 0,
        limit: int = 200,
        branch: str = "",
        search: str = "",
    ) -> list[CommitRecord]:
        args = [
            "log",
            f"--format={LOG_FORMAT}{RECORD_SEP}",
            "--topo-order",
            f"--skip={skip}",
            f"--max-count={limit}",
        ]
        if search:
            args += ["--all-match", f"--grep={search}", f"--author={search}", "-i"]
            # Use a more flexible search
            args = [
                "log",
                f"--format={LOG_FORMAT}{RECORD_SEP}",
                "--topo-order",
                f"--skip={skip}",
                f"--max-count={limit}",
                f"--grep={search}",
                "-i",
            ]
        if branch:
            args.append(branch)
        else:
            # Show all branches including remote tracking refs so fetched changes are visible
            args.append("--all")
        raw = self.runner.run(args)
        commits = parse_commits(raw)
        return compute_graph_layout(commits)

    def get_archive_sha256(self, hash: str) -> str:
        """Return sha256 hex digest of a tar.gz archive of the given commit.
        Useful for AUR sha256sums=() entries."""
        import hashlib
        data = self.runner.run_bytes(["archive", "--format=tar.gz", hash])
        return hashlib.sha256(data).hexdigest()

    def get_commit_detail(self, hash: str) -> CommitRecord:
        fmt = "%H%x00%h%x00%P%x00%an%x00%ae%x00%aI%x00%s%x00%D%x00%b"
        raw = self.runner.run(["show", f"--format={fmt}", "--no-patch", hash])
        from .parser import _parse_commit_block, FIELD_SEP
        commit = _parse_commit_block(raw.strip())
        if commit:
            parts = raw.strip().split(FIELD_SEP)
            if len(parts) >= 9:
                commit.body = parts[8].strip()
        return commit

    def get_commit_info(self, hash: str) -> CommitInfo:
        """Full commit details: both author and committer, full message, stats."""
        from .parser import _parse_date, _parse_refs, FIELD_SEP
        from .trailers import parse_co_authors
        fmt = "%x00".join(["%H", "%P", "%an", "%ae", "%aI", "%cn", "%ce", "%cI", "%D", "%s", "%b"])
        raw = self.runner.run(["show", "--no-patch", f"--format={fmt}", hash])
        parts = raw.rstrip("\n").split(FIELD_SEP, 10)
        parts += [""] * (11 - len(parts))
        h, parents, an, ae, ad, cn, ce, cd, refs, subject, body = parts
        info = CommitInfo(
            hash=h.strip(), parents=parents.split(),
            author=an, author_email=ae, author_date=_parse_date(ad),
            committer=cn, committer_email=ce, committer_date=_parse_date(cd),
            refs=_parse_refs(refs), subject=subject, body=body.strip(),
            co_authors=parse_co_authors(body),
        )
        # --root so the very first commit also gets stats; -m is not used, so
        # a merge commit reports stats against its first parent only.
        stat = self.runner.run(["show", "--format=", "--shortstat", "--root", hash]).strip()
        for num, kind in re.findall(r"(\d+) (file|insertion|deletion)", stat):
            if kind == "file":
                info.files_changed = int(num)
            elif kind == "insertion":
                info.insertions = int(num)
            else:
                info.deletions = int(num)
        return info

    def _is_root_commit(self, sha: str) -> bool:
        try:
            self.runner.run(["rev-parse", "--verify", f"{sha}^"])
            return False
        except GitCommandError:
            return True

    def get_commit_files(self, hash: str) -> list[FileStatusEntry]:
        root_flag = ["--root"] if self._is_root_commit(hash) else []
        raw = self.runner.run(
            ["diff-tree", "--no-commit-id", "-r", "--name-status", "--diff-filter=ACDMRT"]
            + root_flag + [hash]
        )
        entries = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) >= 2:
                status = parts[0][0]
                if len(parts) == 3:
                    entries.append(FileStatusEntry(status=status, path=parts[2], old_path=parts[1]))
                else:
                    entries.append(FileStatusEntry(status=status, path=parts[1]))
        return entries

    def get_diff(self, hash: str, file_path: str = "") -> str:
        args = ["show", "--format=", hash]
        if file_path:
            args += ["--", file_path]
        return self.runner.run(args)

    def _blob_sizes(self, specs: list[str]) -> list[int]:
        """Sizes (bytes) of `<rev>:<path>` blobs via one cat-file process; missing -> 0."""
        try:
            out = self.runner.run(
                ["cat-file", "--batch-check=%(objectsize)"],
                input="".join(f"{spec}\n" for spec in specs),
            )
        except GitCommandError:
            return [0] * len(specs)
        sizes = []
        for line in out.splitlines():
            try:
                sizes.append(int(line))
            except ValueError:
                sizes.append(0)  # "<spec> missing"
        return sizes + [0] * (len(specs) - len(sizes))

    def get_commit_diff_size(self, hash: str, file_path: str) -> int:
        """Upper bound of how much data a diff of this file in this commit involves."""
        return max(self._blob_sizes([f"{hash}:{file_path}", f"{hash}^:{file_path}"]))

    def get_working_copy_diff_size(self, file_path: str, staged: bool) -> int:
        """Same for the working copy: staged diff is HEAD<->index, unstaged is index<->disk."""
        if staged:
            return max(self._blob_sizes([f":{file_path}", f"HEAD:{file_path}"]))
        try:
            on_disk = os.path.getsize(os.path.join(self.path, file_path))
        except OSError:
            on_disk = 0
        return max(on_disk, *self._blob_sizes([f":{file_path}"]))

    def get_working_copy_status(self) -> tuple[list[FileStatusEntry], list[FileStatusEntry]]:
        raw = self.runner.run(["status", "--porcelain=v1", "-u"])
        staged = []
        unstaged = []
        for line in raw.splitlines():
            if len(line) < 2:
                continue
            x, y = line[0], line[1]
            path_part = line[3:]
            old_path = ""
            if " -> " in path_part:
                old_path, path = path_part.split(" -> ", 1)
            else:
                path = path_part
            path = path.strip('"')
            old_path = old_path.strip('"')

            if x != " " and x != "?":
                staged.append(FileStatusEntry(status=x, path=path, old_path=old_path, staged=True))
            if y != " " and y != "?":
                unstaged.append(FileStatusEntry(status=y, path=path, old_path=old_path, staged=False))
            elif y == "?" and x == "?":
                unstaged.append(FileStatusEntry(status="?", path=path, staged=False))
        return staged, unstaged

    def get_working_copy_diff(self, path: str, staged: bool) -> str:
        if staged:
            return self.runner.run(["diff", "--cached", "--", path])
        else:
            return self.runner.run(["diff", "--", path])

    # --------------------------------------------------------------- Staging

    @staticmethod
    def _pathspec_args(paths: list[str]) -> tuple[list[str], str]:
        """Pass paths to git through stdin instead of argv.

        argv is capped by ARG_MAX (~2 MB), which a few thousand long paths
        already exceed. `--pathspec-from-file=-` has no such limit, so any
        number of files (hundreds of thousands in a Unity `Library/`) goes
        through ONE atomic git call - no chunks that could leave the work
        half done when a later chunk fails.
        """
        return (["--pathspec-from-file=-", "--pathspec-file-nul"],
                "\0".join(paths) + "\0")

    def _filter_stageable(self, paths: list[str]) -> list[str]:
        """Drop paths that vanished from disk between the last status
        refresh and this call (e.g. build tools / Unity / IDEs that
        rewrite files on save) *and* are not tracked by git.

        `git add`/`git stash push -- <path>` hard-fail with
        "pathspec '...' did not match any files" for such paths, which
        would otherwise abort the whole batch even though the rest of the
        paths are perfectly fine to stage.  A path that's missing on disk
        but still tracked (a real deletion the user wants to stage) is
        kept, since git handles staging deletions fine.

        Tracked-ness is decided with ONE `git ls-files` for all missing
        paths (not one process per path - with a churning Library/ folder
        that meant tens of thousands of git processes).
        """
        present, missing = [], []
        for p in paths:
            full = os.path.join(self.path, p)
            if os.path.exists(full) or os.path.islink(full):
                present.append(p)
            else:
                missing.append(p)
        if not missing:
            return present
        try:
            tracked = set(self.runner.run(["ls-files", "-z"]).split("\0"))
        except GitCommandError:
            tracked = set()
        # untracked and gone -> nothing left to stage, skip it
        return present + [p for p in missing if p in tracked]

    def stage_file(self, path: str) -> None:
        self.stage_files([path])

    def stage_files(self, paths: list[str]) -> None:
        """Stage any number of files in one atomic `git add`."""
        valid = self._filter_stageable(paths)
        if valid:
            flags, data = self._pathspec_args(valid)
            self.runner.run(["add"] + flags, input=data)

    def unstage_file(self, path: str) -> None:
        self.unstage_files([path])

    def unstage_files(self, paths: list[str]) -> None:
        """Unstage any number of files in one atomic call."""
        if not paths:
            return
        flags, data = self._pathspec_args(paths)
        try:
            self.runner.run(["restore", "--staged"] + flags, input=data)
        except GitCommandError:
            self.runner.run(["reset", "HEAD"] + flags, input=data)

    def stage_all(self) -> None:
        self.runner.run(["add", "-A"])

    def unstage_all(self) -> None:
        try:
            self.runner.run(["restore", "--staged", "."])
        except GitCommandError:
            self.runner.run(["reset", "HEAD"])

    def stage_hunk(self, patch: str) -> None:
        self.runner.run(["apply", "--cached"], input=patch)

    def commit(self, message: str, amend: bool = False) -> str:
        args = ["commit", "-m", message]
        if amend:
            args.append("--amend")
        return self.runner.run(args)

    # ---------------------------------------------------------------- Trailers

    def find_commits_with_co_authors(self) -> list[tuple[str, str, list[tuple[str, str]]]]:
        """Scan the current branch's history for commits with Co-authored-by
        trailers. Returns [(sha, subject, [(name, email), ...]), ...],
        newest first (matches `git log` order)."""
        from .trailers import parse_co_authors

        FS, RS = "\x1f", "\x1e"
        raw = self.runner.run(["log", f"--format=%H{FS}%s{FS}%B{RS}"])
        result = []
        for record in raw.split(RS):
            record = record.strip("\n")
            if not record:
                continue
            parts = record.split(FS)
            if len(parts) < 3:
                continue
            sha, subject, body = parts[0], parts[1], parts[2]
            co_authors = parse_co_authors(body)
            if co_authors:
                result.append((sha, subject, co_authors))
        return result

    def remote_branches_containing(self, sha: str) -> list[str]:
        """Remote-tracking branches (e.g. 'origin/main') that already
        contain `sha` -- i.e. rewriting it would require a force-push."""
        try:
            raw = self.runner.run(["branch", "-r", "--contains", sha])
        except GitCommandError:
            return []
        return [line.strip().split(" -> ")[0] for line in raw.splitlines() if line.strip()]

    def reword_strip_co_authors(self, shas: list[str]) -> str:
        """Rewrite the given commits on the current branch in place,
        stripping Co-authored-by trailers from their messages. Commits not
        listed are replayed unchanged.

        This only ever changes commit *messages* -- the trees/diffs being
        replayed are identical to what's already there, so it cannot
        produce merge conflicts on its own. Still, a
        `backup-coauthor-cleanup-<timestamp>` branch is created pointing at
        the pre-rewrite HEAD before anything happens, and the rebase is
        aborted (leaving history untouched) if it doesn't finish cleanly --
        that backup branch is always the way back with
        `git reset --hard <backup>`.

        Returns the backup branch name.
        """
        import subprocess
        import tempfile
        import textwrap
        import time

        if not shas:
            return ""

        full_shas = {self.runner.run(["rev-parse", s]).strip() for s in shas}

        all_commits = self.runner.run(["rev-list", "--reverse", "HEAD"]).splitlines()
        indices = [i for i, c in enumerate(all_commits) if c in full_shas]
        if not indices:
            raise GitCommandError(
                ["rebase", "-i"], -1,
                "Ни один из указанных коммитов не найден в текущей ветке",
            )
        base_idx = min(indices)
        base_args = ["--root"] if base_idx == 0 else [all_commits[base_idx - 1]]

        backup_ref = f"backup-coauthor-cleanup-{int(time.time())}"
        self.runner.run(["branch", backup_ref])

        # GIT_SEQUENCE_EDITOR rewrites the rebase todo list: only commits in
        # `targets` become "reword" steps, everything else stays "pick".
        seq_script = textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import sys
            targets = {sorted(full_shas)!r}
            path = sys.argv[1]
            with open(path) as f:
                lines = f.readlines()
            out = []
            for line in lines:
                parts = line.split(None, 2)
                if len(parts) >= 2 and parts[0] == "pick" and any(t.startswith(parts[1]) for t in targets):
                    line = "reword " + line[len("pick "):]
                out.append(line)
            with open(path, "w") as f:
                f.writelines(out)
            """)

        # GIT_EDITOR runs once per "reword" step, on the commit message file --
        # it just strips any Co-authored-by lines and nothing else.
        edit_script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import sys, re
            pattern = re.compile(r"^Co-authored-by:\\s*.+?\\s*<[^<>]+>\\s*$", re.IGNORECASE)
            path = sys.argv[1]
            with open(path) as f:
                lines = f.readlines()
            kept = [l for l in lines if not pattern.match(l.strip())]
            while kept and kept[-1].strip() == "":
                kept.pop()
            with open(path, "w") as f:
                f.writelines(kept)
                if kept and not kept[-1].endswith("\\n"):
                    f.write("\\n")
            """)

        seq_file = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False)
        edit_file = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False)
        try:
            seq_file.write(seq_script)
            seq_file.close()
            edit_file.write(edit_script)
            edit_file.close()
            os.chmod(seq_file.name, 0o700)
            os.chmod(edit_file.name, 0o700)

            env = os.environ.copy()
            env["GIT_SEQUENCE_EDITOR"] = seq_file.name
            env["GIT_EDITOR"] = edit_file.name

            result = subprocess.run(
                ["git", "-C", self.path, "rebase", "-i", "--rebase-merges"] + base_args,
                env=env, capture_output=True, text=True,
            )
            if result.returncode != 0:
                subprocess.run(
                    ["git", "-C", self.path, "rebase", "--abort"],
                    capture_output=True, text=True,
                )
                raise GitCommandError(
                    ["rebase", "-i"], result.returncode,
                    f"{result.stderr}\n\nРебейз отменён, история не изменена. "
                    f"Резервная ветка на всякий случай: {backup_ref}",
                )
        finally:
            os.remove(seq_file.name)
            os.remove(edit_file.name)

        return backup_ref

    # -------------------------------------------------------------- Branches

    def get_branches(self) -> list[BranchInfo]:
        raw = self.runner.run(["branch", "-vv", "-a"])
        branches = parse_branches(raw)
        unborn = self._unborn_branch()
        if unborn and not any(b.is_current for b in branches):
            # `git branch` lists nothing until the first commit; show the branch
            # HEAD already points at so a freshly created one is not invisible.
            branches.insert(0, BranchInfo(name=unborn, is_current=True, is_remote=False))
        return branches

    def get_remote_branches(self, remote: str) -> list[str]:
        """Remote-tracking branches fetched from `remote`, as `remote/name` (no `remote/HEAD`)."""
        raw = self.runner.run(["for-each-ref", "--format=%(refname:short)", f"refs/remotes/{remote}/"])
        return [r for r in raw.split() if r != f"{remote}/HEAD"]

    def _unborn_branch(self) -> str:
        """Name of the branch HEAD points at when it has no commit yet, else ''."""
        if self._has_ref("HEAD"):
            return ""
        try:
            ref = self.runner.run(["symbolic-ref", "-q", "HEAD"]).strip()
        except GitCommandError:
            return ""
        return ref.removeprefix("refs/heads/")

    def checkout(self, name: str) -> None:
        self.runner.run(["checkout", name])

    def create_branch(self, name: str, from_ref: str = "HEAD", checkout: bool = True) -> None:
        if from_ref == "HEAD" and not self._has_ref("HEAD"):
            # Unborn branch (no commits yet): there is nothing to branch from,
            # so just point HEAD at the new name; it becomes the first commit's branch.
            # Without a commit the branch cannot exist apart from HEAD, so `checkout`
            # has no effect here.
            self.runner.run(["symbolic-ref", "HEAD", f"refs/heads/{name}"])
            return
        if checkout:
            self.runner.run(["checkout", "-b", name, from_ref])
        else:
            self.runner.run(["branch", name, from_ref])

    def delete_branch(self, name: str, force: bool = False) -> None:
        flag = "-D" if force else "-d"
        self.runner.run(["branch", flag, name])

    def delete_branches(self, names: list[str], force: bool = False) -> None:
        if names:
            self.runner.run(["branch", "-D" if force else "-d", "--", *names])

    def delete_remote_branches(self, refs: list[tuple[str, str]]) -> None:
        """Delete branches on their servers; `refs` are (remote, branch) pairs.
        One push per remote: all of its branches in a single request."""
        by_remote: dict[str, list[str]] = {}
        for remote, branch in refs:
            by_remote.setdefault(remote, []).append(branch)
        for remote, branches in by_remote.items():
            self.runner.run(["push", remote, "--delete", *[f"refs/heads/{b}" for b in branches]])
            # the push already removed the tracking refs it knew about; prune the rest quietly
            for b in branches:
                if self._has_ref(f"refs/remotes/{remote}/{b}"):
                    self.runner.run(["update-ref", "-d", f"refs/remotes/{remote}/{b}"])

    def rename_branch(self, old: str, new: str) -> None:
        self.runner.run(["branch", "-m", old, new])

    def merge(self, branch: str, no_ff: bool = False, squash: bool = False) -> None:
        args = ["merge"]
        if no_ff:
            args.append("--no-ff")
        if squash:
            args.append("--squash")
        args.append(branch)
        self.runner.run(args)

    def rebase(self, branch: str) -> None:
        self.runner.run(["rebase", branch])

    # --------------------------------------------------------------- Remotes

    def get_remotes(self) -> list[RemoteInfo]:
        raw = self.runner.run(["remote", "-v"])
        return parse_remotes(raw)

    def set_remote_url(self, name: str, url: str) -> None:
        self.runner.run(["remote", "set-url", name, url])

    def add_remote(self, name: str, url: str) -> None:
        self.runner.run(["remote", "add", name, url])

    def remove_remote(self, name: str) -> None:
        self.runner.run(["remote", "remove", name])

    def rename_remote(self, old: str, new: str) -> None:
        self.runner.run(["remote", "rename", old, new])

    def fetch(self, remote: str = "", prune: bool = False) -> str:
        args = ["fetch"]
        if prune:
            args.append("--prune")
        if remote:
            args.append(remote)
        else:
            args.append("--all")
        return self.runner.run(args)

    def pull(self, remote: str = "", branch: str = "", rebase: bool = False) -> str:
        args = ["pull"]
        if rebase:
            args.append("--rebase")
        if remote:
            args.append(remote)
        if branch:
            args.append(branch)
        return self.runner.run(args, timeout=120)

    def push(
        self,
        remote: str = "",
        branch: str = "",
        force: bool = False,
        tags: bool = False,
        set_upstream: bool = False,
    ) -> str:
        args = ["push"]
        if force:
            args.append("--force-with-lease")
        if tags:
            args.append("--tags")
        if set_upstream:
            args.append("--set-upstream")
        if remote:
            args.append(remote)
        if branch:
            args.append(branch)
        return self.runner.run(args)

    # ----------------------------------------------------------------- Stash

    def get_stashes(self) -> list[StashInfo]:
        raw = self.runner.run(["stash", "list"])
        return parse_stashes(raw)

    def stash_save(self, message: str = "", include_untracked: bool = True) -> None:
        args = ["stash", "push"]
        if include_untracked:
            args.append("-u")
        if message:
            args += ["-m", message]
        self.runner.run(args)

    def stash_pop(self, index: int = 0) -> None:
        self.runner.run(["stash", "pop", f"stash@{{{index}}}"])

    def stash_apply(self, index: int = 0) -> None:
        self.runner.run(["stash", "apply", f"stash@{{{index}}}"])

    def stash_drop(self, index: int = 0) -> None:
        self.runner.run(["stash", "drop", f"stash@{{{index}}}"])

    def stash_drop_many(self, indexes: list[int]) -> None:
        """Drop several stashes. Highest index first: dropping stash@{N}
        renumbers every stash above it, never the ones below."""
        for index in sorted(set(indexes), reverse=True):
            self.stash_drop(index)

    def stash_diff(self, index: int = 0) -> str:
        return self.runner.run(["stash", "show", "-p", f"stash@{{{index}}}"])

    # ------------------------------------------------------------------ Tags

    def get_tags(self) -> list[TagInfo]:
        raw = self.runner.run(["tag", "-l", "--format=%(objectname:short) %(refname:short)"])
        return parse_tags(raw)

    def create_tag(self, name: str, ref: str = "HEAD", message: str = "") -> None:
        if message:
            self.runner.run(["tag", "-a", name, ref, "-m", message])
        else:
            self.runner.run(["tag", name, ref])

    def delete_tag(self, name: str) -> None:
        self.runner.run(["tag", "-d", name])

    def delete_tags(self, names: list[str]) -> None:
        if names:
            self.runner.run(["tag", "-d", *names])

    def delete_remote_tags(self, names: list[str], remote: str = "origin") -> None:
        if names:
            self.runner.run(["push", remote, "--delete", *[f"refs/tags/{n}" for n in names]])

    def delete_remote_tag(self, name: str, remote: str = "origin") -> None:
        self.runner.run(["push", remote, "--delete", f"refs/tags/{name}"])

    def push_tag(self, name: str, remote: str = "origin") -> None:
        self.runner.run(["push", remote, f"refs/tags/{name}"])

    def push_tag_streaming(self, name: str, remote: str = "origin") -> Iterator[str]:
        return self.runner.run_streaming(["push", "--progress", remote, f"refs/tags/{name}"])

    # ---------------------------------------------------------- Commit actions

    def reset_to_commit(self, hash: str, mode: str = "mixed") -> None:
        """Reset current branch HEAD to hash. mode: soft | mixed | hard."""
        self.runner.run(["reset", f"--{mode}", hash])

    def safe_reset_hard(self, hash: str) -> str:
        """Reset --hard after saving uncommitted changes to a named stash.

        Always attempts to stash before resetting — no TOCTOU window.
        Returns the stash label if changes were stashed, empty string if
        the working tree was already clean.
        Raises GitCommandError on any git failure.
        """
        from datetime import datetime
        label = f"pre-reset-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

        # Count stash entries before: push on a clean tree is a no-op
        # and does NOT add an entry, so we detect that by comparing counts.
        count_before = len(
            [l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()]
        )
        self.runner.run(["stash", "push", "-u", "-m", label])
        count_after = len(
            [l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()]
        )

        stash_created = count_after > count_before
        self.runner.run(["reset", "--hard", hash])
        return label if stash_created else ""

    def safe_discard_files(self, paths: list[str]) -> str:
        """Save files to a named stash, then remove from working tree.

        This is a recoverable alternative to 'git checkout -- file' /
        'git clean -f -- file'.  The files vanish from the working tree
        (what the user asked for) but are retrievable via 'git stash pop'.

        Returns the stash label on success.
        Raises GitCommandError if the stash push fails — in that case the
        working tree is left untouched.
        """
        from datetime import datetime
        valid = self._filter_stageable(paths)
        if not valid:
            # Nothing left to discard — the file(s) already vanished on
            # their own (e.g. rewritten by an external tool) between the
            # status refresh and this call.
            return ""
        label = f"pre-discard-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

        # `git stash push` exits 0 even when there was nothing to stash for
        # the given pathspec (prints "No local changes to save" instead of
        # "Saved working directory..."), which used to be reported to the
        # user as a successful discard even though nothing changed. Detect
        # that locale-independently by comparing the stash count, the same
        # way safe_reset_hard() does below.
        count_before = len(
            [l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()]
        )
        # -u includes untracked files; pathspec scopes it to only these paths
        # Paths go through stdin (not argv) so the stash stays one atomic entry
        # no matter how many files are selected (argv is capped by ARG_MAX).
        self.runner.run(
            ["stash", "push", "-u", "-m", label,
             "--pathspec-from-file=-", "--pathspec-file-nul"],
            input="\0".join(valid) + "\0",
        )
        count_after = len(
            [l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()]
        )
        if count_after == count_before:
            return ""  # nothing was actually stashed — don't claim success
        return label

    def commit_parents(self, hash: str) -> list[str]:
        raw = self.runner.run(["rev-list", "--parents", "-n", "1", hash]).split()
        return raw[1:]

    def is_merge_commit(self, hash: str) -> bool:
        return len(self.commit_parents(hash)) > 1

    def has_staged_changes(self) -> bool:
        try:
            self.runner.run(["diff", "--cached", "--quiet"])
            return False
        except GitCommandError:
            return True

    def cherry_pick(self, hash: str, mainline: int = 0, autostash: bool = False) -> str:
        """Apply `hash` on top of HEAD. `mainline` (1-based) is required for merge commits."""
        extra = ["-m", str(mainline)] if mainline else []
        return self._sequencer_op("cherry-pick", "CHERRY_PICK_HEAD", extra + [hash], autostash)

    def revert_commit(self, hash: str, mainline: int = 0, autostash: bool = False) -> str:
        """Create a commit undoing `hash`. `mainline` (1-based) is required for merge commits."""
        extra = ["-m", str(mainline)] if mainline else []
        return self._sequencer_op("revert", "REVERT_HEAD", ["--no-edit"] + extra + [hash], autostash)

    def _sequencer_op(self, command: str, state_ref: str, args: list[str], autostash: bool) -> str:
        """Run cherry-pick / revert; return the label of a stash left behind ("" if none).

        git refuses to start when the index has staged changes. With `autostash`
        they are shelved first and re-applied afterwards. If the operation stops
        on conflicts the stash is kept (popping into a half-done operation would
        mix two sets of conflicts) and its label is returned for the caller to show.
        """
        from datetime import datetime
        label = ""
        if autostash and self.has_staged_changes():
            label = f"pre-{command}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            self.runner.run(["stash", "push", "-m", label])
        try:
            self.runner.run([command] + args)
        except GitCommandError as err:
            nothing = "nothing to commit" in (err.stdout + err.stderr)
            if (self._has_ref(state_ref) or nothing) and not self.get_conflicted_files():
                # Stopped without conflicts: the change is already present (empty result).
                if self._has_ref(state_ref):
                    self.runner.run([command, "--abort"])
                if label:
                    self.runner.run(["stash", "pop"])
                raise RuntimeError(
                    f"git {command}: нечего применять — изменения коммита уже есть в текущей ветке."
                ) from err
            if label and not self._has_ref(state_ref):
                self.runner.run(["stash", "pop"])
            raise
        if label:
            try:
                self.runner.run(["stash", "pop"])
            except GitCommandError:
                return label  # pop conflicted: work stays safe in the stash
        return ""

    def _has_ref(self, ref: str) -> bool:
        try:
            self.runner.run(["rev-parse", "-q", "--verify", ref])
            return True
        except GitCommandError:
            return False

    def checkout_detached(self, hash: str) -> None:
        self.runner.run(["checkout", hash])

    # ---------------------------------------------------------- Git identity

    def get_identity(self, global_: bool = True) -> tuple[str, str]:
        """Return (user.name, user.email) from git config."""
        scope = ["--global"] if global_ else []
        def _get(key):
            try:
                return self.runner.run(["config"] + scope + [key]).strip()
            except GitCommandError:
                return ""
        return _get("user.name"), _get("user.email")

    def set_identity(self, name: str, email: str, global_: bool = True) -> None:
        scope = ["--global"] if global_ else []
        if name:
            self.runner.run(["config"] + scope + ["user.name", name])
        if email:
            self.runner.run(["config"] + scope + ["user.email", email])

    # ----------------------------------------------------------------- Utils

    def get_head(self) -> str:
        try:
            return self.runner.run(["rev-parse", "--abbrev-ref", "HEAD"]).strip()
        except GitCommandError:
            return self._unborn_branch() or "HEAD"

    def is_clean(self) -> bool:
        raw = self.runner.run(["status", "--porcelain"])
        return not raw.strip()

    # --------------------------------------------------------- Conflict resolution

    def get_conflicted_files(self) -> list[str]:
        """Return paths of all files with merge conflicts."""
        raw = self.runner.run(["status", "--porcelain=v1", "-u"])
        paths = []
        for line in raw.splitlines():
            if len(line) < 4:
                continue
            xy = line[:2]
            path = line[3:]
            if "U" in xy or xy in ("AA", "DD"):
                if " -> " in path:
                    path = path.split(" -> ", 1)[1]
                paths.append(path.strip('"'))
        return paths

    def conflict_content(self, path: str) -> str:
        """Read a conflicted file from the working tree."""
        full = os.path.join(self.path, path)
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except Exception:
            return ""

    def resolve_ours(self, path: str) -> None:
        self.runner.run(["checkout", "--ours", "--", path])
        self.runner.run(["add", "--", path])

    def resolve_theirs(self, path: str) -> None:
        self.runner.run(["checkout", "--theirs", "--", path])
        self.runner.run(["add", "--", path])

    def mark_resolved(self, path: str) -> None:
        self.runner.run(["add", "--", path])

    def is_merging(self) -> bool:
        try:
            self.runner.run(["rev-parse", "MERGE_HEAD"])
            return True
        except GitCommandError:
            return False

    def get_git_dir(self) -> str:
        """Resolve the real git directory, not just `<self.path>/.git`.

        For worktrees and submodules `.git` is a *file* pointing elsewhere,
        so any caller that hardcodes `os.path.join(self.path, ".git")`
        silently watches/reads the wrong (nonexistent) location for those
        repos. `rev-parse --git-dir` is the only reliable source; it can
        return a relative path, which is resolved against self.path.
        """
        try:
            git_dir = self.runner.run(["rev-parse", "--git-dir"]).strip()
        except GitCommandError:
            return os.path.join(self.path, ".git")
        if not git_dir:
            return os.path.join(self.path, ".git")
        return git_dir if os.path.isabs(git_dir) else os.path.join(self.path, git_dir)

    def get_merge_msg(self) -> str:
        try:
            msg_file = os.path.join(self.get_git_dir(), "MERGE_MSG")
            if os.path.exists(msg_file):
                with open(msg_file, encoding="utf-8", errors="replace") as f:
                    return f.read().strip()
        except Exception:
            pass
        return ""

    def is_rebasing(self) -> bool:
        try:
            git_dir = self.get_git_dir()
            return (os.path.isdir(os.path.join(git_dir, "rebase-merge")) or
                    os.path.isdir(os.path.join(git_dir, "rebase-apply")))
        except Exception:
            return False

    def is_cherry_picking(self) -> bool:
        return self._has_ref("CHERRY_PICK_HEAD")

    def is_reverting(self) -> bool:
        return self._has_ref("REVERT_HEAD")

    def abort_merge(self) -> None:
        self.runner.run(["merge", "--abort"])

    def abort_rebase(self) -> None:
        self.runner.run(["rebase", "--abort"])

    def rebase_continue(self) -> None:
        self.runner.run(["rebase", "--continue"])

    def abort_cherry_pick(self) -> None:
        self.runner.run(["cherry-pick", "--abort"])

    def cherry_pick_continue(self) -> None:
        # core.editor=true: no terminal here, git must not wait for an editor
        self.runner.run(["-c", "core.editor=true", "cherry-pick", "--continue"])

    def abort_revert(self) -> None:
        self.runner.run(["revert", "--abort"])

    def revert_continue(self) -> None:
        self.runner.run(["-c", "core.editor=true", "revert", "--continue"])

    def get_last_commit_message(self) -> str:
        """Return full commit message (subject + body) of HEAD."""
        try:
            return self.runner.run(["log", "-1", "--format=%B"]).strip()
        except GitCommandError:
            return ""

    def get_repo_name(self) -> str:
        return os.path.basename(self.path)

    def cleanup_repo(self) -> dict:
        """Kill stale git processes and remove .lock files.

        Returns a dict with keys:
          'locks_removed'  – list of removed file names (relative to .git/)
          'pids_killed'    – list of killed PIDs (int)
          'errors'         – list of error strings encountered
        """
        import glob as _glob
        import signal
        import subprocess as _sp
        import time

        result: dict = {"locks_removed": [], "pids_killed": [], "errors": []}

        # ── 1. Kill stale git processes ──────────────────────────────────────
        try:
            out = _sp.run(
                ["pgrep", "-a", "-x", "git"],
                capture_output=True, text=True,
            )
            for line in out.stdout.splitlines():
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                pid_str, cmdline = parts
                # Only kill processes that reference this repo path
                if self.path not in cmdline:
                    continue
                try:
                    pid = int(pid_str)
                    os.kill(pid, signal.SIGTERM)
                    result["pids_killed"].append(pid)
                except (ValueError, ProcessLookupError, PermissionError) as e:
                    result["errors"].append(f"kill {pid_str}: {e}")
        except FileNotFoundError:
            # pgrep not available – try /proc
            try:
                for entry in os.listdir("/proc"):
                    if not entry.isdigit():
                        continue
                    try:
                        cmdline_path = f"/proc/{entry}/cmdline"
                        with open(cmdline_path, "rb") as f:
                            cmdline = f.read().replace(b"\x00", b" ").decode(errors="replace")
                        if "git" in cmdline and self.path in cmdline:
                            pid = int(entry)
                            os.kill(pid, signal.SIGTERM)
                            result["pids_killed"].append(pid)
                    except (OSError, ValueError):
                        pass
            except OSError as e:
                result["errors"].append(f"proc scan: {e}")

        # ── 1b. Wait for killed processes to exit before touching lock files ─
        # Deleting a .lock file while the process is still writing it corrupts
        # .git/index.  Poll /proc/<pid> existence for up to 2 seconds.
        if result["pids_killed"]:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                still_alive = [
                    pid for pid in result["pids_killed"]
                    if os.path.exists(f"/proc/{pid}")
                ]
                if not still_alive:
                    break
                time.sleep(0.1)

        # ── 2. Remove .lock files ────────────────────────────────────────────
        git_dir = self.get_git_dir()

        for lock_path in _glob.glob(os.path.join(git_dir, "**", "*.lock"), recursive=True):
            try:
                os.remove(lock_path)
                result["locks_removed"].append(os.path.relpath(lock_path, git_dir))
            except OSError as e:
                result["errors"].append(f"rm {os.path.basename(lock_path)}: {e}")

        return result

    @staticmethod
    def is_git_repo(path: str) -> bool:
        try:
            GitRunner(path).run(["rev-parse", "--git-dir"])
            return True
        except (GitCommandError, Exception):
            return False

    # -------------------------------------------------------- Unpushed / sizes

    def get_unpushed_commits(self) -> list[str]:
        """Return list of full SHAs of commits not yet pushed to upstream."""
        try:
            raw = self.runner.run(["log", "@{u}..HEAD", "--format=%H"])
        except GitCommandError:
            # No upstream configured — fall back to all commits not on any remote
            try:
                raw = self.runner.run(["log", "--not", "--remotes", "--format=%H"])
            except GitCommandError:
                return []
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def is_commit_pushed(self, sha: str) -> bool:
        """Return True if sha is reachable from any remote-tracking branch."""
        try:
            raw = self.runner.run(["branch", "-r", "--contains", sha])
            return bool(raw.strip())
        except GitCommandError:
            return False  # uncertain → allow split

    def get_commit_file_sizes(self, sha: str) -> list[tuple[str, int]]:
        """Return list of (path, size_bytes) for all files in a commit, sorted by size desc."""
        try:
            root_flag = ["--root"] if self._is_root_commit(sha) else []
            raw = self.runner.run(
                ["diff-tree", "--no-commit-id", "-r", "--name-only"] + root_flag + [sha]
            )
        except GitCommandError:
            return []
        lfs_paths = self._get_lfs_tracked_paths(sha)
        results = []
        for path in raw.splitlines():
            path = path.strip()
            if not path:
                continue
            size = self._resolve_file_size(sha, path, lfs_paths)
            results.append((path, size))
        results.sort(key=lambda x: x[1], reverse=True)
        return results

    _LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"

    def _get_lfs_tracked_paths(self, sha: str) -> set[str]:
        """Return set of paths stored in LFS for this commit (via .gitattributes filter=lfs)."""
        try:
            raw = self.runner.run(["lfs", "ls-files", "--name-only", sha])
            return {line.strip() for line in raw.splitlines() if line.strip()}
        except GitCommandError:
            return set()

    def _resolve_file_size(self, sha: str, path: str, lfs_paths: set[str]) -> int:
        """Return real file size. For LFS files, parses the pointer; otherwise uses blob size."""
        if path in lfs_paths:
            try:
                pointer = self.runner.run_bytes(["cat-file", "blob", f"{sha}:{path}"])
                for line in pointer.split(b"\n"):
                    if line.startswith(b"size "):
                        try:
                            return int(line[5:].strip())
                        except ValueError:
                            break
            except GitCommandError:
                pass
            return 0
        try:
            size_str = self.runner.run(["cat-file", "-s", f"{sha}:{path}"]).strip()
            return int(size_str)
        except (GitCommandError, ValueError):
            return 0

    def get_staged_file_sizes(self) -> list[tuple[str, int]]:
        """Return list of (path, size_bytes) for files with staged changes only.

        Uses diff-index against HEAD so only files that actually differ from the
        last commit are counted. Falls back to ls-files for the initial commit
        (no HEAD yet).
        """
        try:
            # Files that differ from HEAD — these are the actual staged changes
            raw = self.runner.run(["diff-index", "--cached", "HEAD", "--name-only"])
        except GitCommandError:
            # No HEAD yet (initial commit) — every staged file is new
            try:
                raw = self.runner.run(["ls-files", "--cached"])
            except GitCommandError:
                return []
        paths = [p.strip() for p in raw.splitlines() if p.strip()]
        if not paths:
            return []
        # One `cat-file --batch-check` process for every path instead of one
        # `git cat-file -s` per file (a commit of 100k files used to spawn 100k
        # processes on the UI thread). ":path" resolves to the staged blob.
        try:
            out = self.runner.run(
                ["cat-file", "--batch-check=%(objectsize)"],
                input="".join(f":{p}\n" for p in paths),
            )
            sizes = out.splitlines()
        except GitCommandError:
            sizes = []
        results = []
        for i, path in enumerate(paths):
            try:
                size = int(sizes[i])
            except (IndexError, ValueError):
                size = 0  # Deleted files ("missing") or errors -> treat as 0
            results.append((path, size))
        return results

    def split_commit(self, sha: str, batches: list[list[str]], message: str) -> None:
        """Split a commit into multiple commits, one per batch."""
        # Hold the write lock for the entire multi-step operation so no concurrent
        # git write (e.g. a stage triggered from the UI) can interleave with our
        # reset --hard / cherry-pick sequence.
        with self.runner.write_lock:
            self._split_commit_locked(sha, batches, message)

    def _split_commit_locked(self, sha: str, batches: list[list[str]], message: str) -> None:
        n = len(batches)
        # Resolve HEAD sha for comparison
        head_sha = self.runner.run(["rev-parse", "HEAD"]).strip()
        is_head = (sha == head_sha or sha.startswith(head_sha) or head_sha.startswith(sha))
        is_root = self._is_root_commit(sha)

        # Auto-stash: protect uncommitted working-tree changes from git reset --hard
        # in the non-HEAD path. Without this, files like Unity scenes get silently wiped.
        #
        # We always stash unconditionally (no dirty check) to avoid a TOCTOU race where
        # files change between the dirty check and the actual stash command.  A stash on a
        # clean tree is a safe no-op but it does NOT appear in the stash list, so we
        # compare the stash count before/after to know whether one was created.
        stash_created = False
        if not is_head:
            stash_count_before = len(
                [l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()]
            )
            self.runner.run(["stash", "push", "-u", "-m", "split_commit_autostash"])
            stash_count_after = len(
                [l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()]
            )
            stash_created = stash_count_after > stash_count_before

        try:
            if is_head:
                if is_root:
                    # Root commit has no parent — delete the branch ref to get an unborn branch,
                    # then recreate history from scratch (working tree stays intact).
                    self.runner.run(["rm", "-r", "--cached", "."])
                    self.runner.run(["update-ref", "-d", "HEAD"])
                else:
                    self.runner.run(["reset", "--mixed", "HEAD~"])
                for i, batch in enumerate(batches, 1):
                    self.runner.run(["add", "--"] + batch)
                    self.runner.run(["commit", "-m", f"{message} ({i}/{n})"])
            else:
                # Collect commits after sha
                after_raw = self.runner.run(
                    ["log", f"{sha}..HEAD", "--format=%H", "--reverse"]
                )
                after_shas = [s.strip() for s in after_raw.splitlines() if s.strip()]
                # Reset to parent of sha
                self.runner.run(["reset", "--hard", f"{sha}^"])
                # Cherry-pick sha without committing
                self.runner.run(["cherry-pick", "--no-commit", sha])
                # Unstage everything (keep in worktree)
                self.runner.run(["reset", "HEAD", "--"])
                for i, batch in enumerate(batches, 1):
                    self.runner.run(["add", "--"] + batch)
                    self.runner.run(["commit", "-m", f"{message} ({i}/{n})"])
                for after_sha in after_shas:
                    self.runner.run(["cherry-pick", after_sha])
        except Exception as original_err:
            # Restore original HEAD on any failure (skip for root — no HEAD to restore)
            if not is_root:
                try:
                    self.runner.run(["reset", "--hard", head_sha])
                except Exception:
                    pass
            # Restore uncommitted changes that were auto-stashed
            if stash_created:
                try:
                    self.runner.run(["stash", "pop"])
                except Exception as pop_err:
                    # stash pop failed (e.g. conflicts) — the user's work is still safe
                    # in the stash. Raise a clear message rather than swallowing silently.
                    raise RuntimeError(
                        "Split commit failed and restoring your uncommitted changes "
                        "was not possible automatically.\n\n"
                        "Your work is safe — run  git stash pop  to restore it.\n"
                        f"(Original error: {original_err})"
                    ) from pop_err
            raise

        # Success: restore auto-stashed uncommitted changes
        if stash_created:
            try:
                self.runner.run(["stash", "pop"])
            except Exception as pop_err:
                raise RuntimeError(
                    "Split commit succeeded, but restoring your uncommitted changes "
                    "failed (likely a merge conflict).\n\n"
                    "Your work is safe — run  git stash pop  to restore it."
                ) from pop_err

    # ------------------------------------------------ Extract from a commit

    def list_commit_tree(self, hash: str) -> list[str]:
        """All file paths that exist in the snapshot of `hash`."""
        raw = self.runner.run_bytes(["ls-tree", "-r", "-z", "--name-only", hash])
        return [p.decode("utf-8", errors="replace") for p in raw.split(b"\0") if p]

    def extract_paths(self, hash: str, paths: list[str], dest: str) -> int:
        """Write files/folders as they are in commit `hash` into `dest`.

        Folders are taken whole; the repo-relative layout is kept under `dest`.
        Paths missing from the snapshot (e.g. files deleted by the commit) are
        skipped. Returns the number of files written.
        """
        import tarfile
        tree = self.list_commit_tree(hash)
        tree_set = set(tree)
        wanted: list[str] = []
        for path in paths:
            path = path.rstrip("/")
            if path in tree_set or any(f.startswith(path + "/") for f in tree):
                wanted.append(path)
        os.makedirs(dest, exist_ok=True)
        written = 0
        for i in range(0, len(wanted), 500):  # keep argv well under ARG_MAX
            proc = self.runner.open_binary_stream(
                ["archive", "--format=tar", hash, "--"] + wanted[i:i + 500])
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                    for member in tar:
                        tar.extract(member, dest, filter="tar")
                        written += member.isfile()
            finally:
                proc.stdout.close()
                err = proc.stderr.read().decode("utf-8", errors="replace")
                proc.stderr.close()
                code = proc.wait()
            if code != 0:
                raise GitCommandError(["archive", hash], code, err)
        return written

    # -------------------------------------------- Discard files from a commit

    def discard_files_from_commit(self, sha: str, paths: list[str]) -> str:
        """Rewrite history so that commit `sha` no longer touches `paths`.

        The files take the state they had in the parent. Later commits are
        replayed on top. If the commit ends up empty it is dropped. Uncommitted
        work is auto-stashed and restored; on any failure HEAD goes back to
        where it was. Returns "dropped" if the commit vanished, else "".
        """
        with self.runner.write_lock:
            return self._discard_files_from_commit_locked(sha, paths)

    def _stash_count(self) -> int:
        return len([l for l in self.runner.run(["stash", "list"]).splitlines() if l.strip()])

    def _discard_files_from_commit_locked(self, sha: str, paths: list[str]) -> str:
        if self._is_root_commit(sha):
            raise RuntimeError("Нельзя убрать файлы из корневого коммита.")
        if self.is_merge_commit(sha):
            raise RuntimeError("Нельзя убрать файлы из мерж-коммита.")
        head_sha = self.runner.run(["rev-parse", "HEAD"]).strip()
        after = [s for s in self.runner.run(
            ["rev-list", "--parents", "--reverse", f"{sha}..HEAD"]).splitlines() if s.strip()]
        if any(len(line.split()) > 2 for line in after):
            raise RuntimeError("Между выбранным коммитом и HEAD есть мерж-коммит — история не будет переписана.")
        after_shas = [line.split()[0] for line in after]

        before = self._stash_count()
        self.runner.run(["stash", "push", "-u", "-m", "discard_from_commit_autostash"])
        stashed = self._stash_count() > before
        dropped = False
        try:
            self.runner.run(["reset", "--hard", f"{sha}^"])
            self.runner.run(["cherry-pick", "--no-commit", sha])
            in_parent = set(self.runner.run(
                ["ls-tree", "-r", "--name-only", "HEAD", "--"] + paths).splitlines())
            for path in paths:
                if path in in_parent:
                    self.runner.run(["restore", "--source=HEAD", "--staged", "--worktree", "--", path])
                else:
                    self.runner.run(["rm", "-rf", "--quiet", "--", path])
            try:
                self.runner.run(["diff", "--cached", "--quiet"])
                dropped = True  # nothing left in the commit
            except GitCommandError:
                self.runner.run(["commit", "-C", sha])
            for after_sha in after_shas:
                self.runner.run(["cherry-pick", "--allow-empty", after_sha])
        except Exception as original_err:
            for cmd in (["cherry-pick", "--abort"], ["reset", "--hard", head_sha]):
                try:
                    self.runner.run(cmd)
                except Exception:
                    pass
            self._restore_autostash(stashed, "Операция не удалась", original_err)
            raise
        self._restore_autostash(stashed, "Файлы убраны из коммита, но", None)
        return "dropped" if dropped else ""

    def _restore_autostash(self, stashed: bool, prefix: str, original_err) -> None:
        if not stashed:
            return
        try:
            self.runner.run(["stash", "pop"])
        except Exception as pop_err:
            detail = f" (исходная ошибка: {original_err})" if original_err else ""
            raise RuntimeError(
                f"{prefix}: вернуть несохранённые изменения автоматически не удалось.\n"
                f"Они в безопасности — выполните  git stash pop.{detail}"
            ) from pop_err

    # ------------------------------------------------- Streaming remote ops

    def fetch_tags_silent(self) -> None:
        """Fetch tags from all remotes quietly (no output, ignores errors)."""
        try:
            self.runner.run(["fetch", "--tags", "--quiet"], timeout=15)
        except Exception:
            pass

    def fetch_streaming(self, remote: str = "", prune: bool = False, tags: bool = True) -> Iterator[str]:
        args = ["fetch", "--progress"]
        if prune:
            args.append("--prune")
        if tags:
            args.append("--tags")
        args.append(remote if remote else "--all")
        return self.runner.run_streaming(args)

    def pull_streaming(self, remote: str = "", branch: str = "", rebase: bool = False) -> Iterator[str]:
        args = ["pull", "--progress"]
        if rebase:
            args.append("--rebase")
        # If branch specified without a remote, git would treat branch name as remote name.
        # Use "origin" as the fallback so the argument order stays valid.
        effective_remote = remote or ("origin" if branch else "")
        if effective_remote:
            args.append(effective_remote)
        if branch:
            args.append(branch)
        return self.runner.run_streaming(args)

    def push_streaming(
        self,
        remote: str = "",
        branch: str = "",
        force: bool = False,
        tags: bool = False,
        set_upstream: bool = False,
    ) -> Iterator[str]:
        args = ["push", "--progress"]
        if force:
            args.append("--force-with-lease")
        if tags:
            args.append("--tags")
        if set_upstream:
            args.append("--set-upstream")
        # If branch specified without a remote, git would treat branch name as remote name.
        # Use "origin" as the fallback so the argument order stays valid.
        effective_remote = remote or ("origin" if branch else "")
        if effective_remote:
            args.append(effective_remote)
        if branch:
            args.append(branch)
        return self.runner.run_streaming(args)

    # ------------------------------------------------------------------ LFS

    def lfs_is_enabled(self) -> bool:
        """Return True if git-lfs is installed and initialized in this repo."""
        import shutil
        if not shutil.which("git-lfs"):
            return False
        try:
            hooks_dir = self.runner.run(["rev-parse", "--git-path", "hooks"]).strip()
            hook_path = os.path.join(hooks_dir, "pre-push")
            # Also check if lfs is listed in the config
            self.runner.run(["lfs", "env"])
            return True
        except (GitCommandError, Exception):
            return False

    def lfs_list_files(self) -> list[LfsFileEntry]:
        """Parse `git lfs ls-files -s` output into LfsFileEntry list."""
        try:
            raw = self.runner.run(["lfs", "ls-files", "-s"])
        except GitCommandError:
            return []
        entries = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            # Format: <oid> <*|-> <path>
            # e.g. "abc123... * assets/logo.psd"
            parts = line.split(" ", 2)
            if len(parts) < 3:
                continue
            oid = parts[0]
            marker = parts[1]   # '*' = downloaded, '-' = pointer only
            path = parts[2]
            downloaded = marker == "*"
            # Size is not in ls-files -s; use 0 unless we can get it
            size = self._lfs_file_size(path)
            entries.append(LfsFileEntry(oid=oid, size=size, path=path, downloaded=downloaded))
        return entries

    def _lfs_file_size(self, path: str) -> int:
        """Return LFS object size from pointer file, or 0 on error."""
        try:
            full = os.path.join(self.path, path)
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("size "):
                        return int(line.split()[1])
        except Exception:
            pass
        return 0

    def lfs_pull(self, paths: list[str] = []) -> Iterator[str]:
        args = ["lfs", "pull"]
        if paths:
            args += ["--"] + paths
        return self.runner.run_streaming(args)

    def lfs_fetch(self, remote: str = "", all_: bool = False) -> Iterator[str]:
        args = ["lfs", "fetch"]
        if all_:
            args.append("--all")
        if remote:
            args.append(remote)
        return self.runner.run_streaming(args)

    def lfs_push(self, remote: str = "origin") -> Iterator[str]:
        return self.runner.run_streaming(["lfs", "push", "--all", remote])

    def lfs_track(self, pattern: str) -> None:
        self.runner.run(["lfs", "track", pattern])

    def lfs_untrack(self, pattern: str) -> None:
        self.runner.run(["lfs", "untrack", pattern])

    def lfs_tracked_patterns(self) -> list[str]:
        """Parse .gitattributes for lines containing 'filter=lfs'."""
        attr_path = os.path.join(self.path, ".gitattributes")
        patterns = []
        try:
            with open(attr_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "filter=lfs" in line:
                        patterns.append(line.split()[0])
        except FileNotFoundError:
            pass
        return patterns

    def lfs_prune(self) -> str:
        try:
            return self.runner.run(["lfs", "prune"])
        except GitCommandError as e:
            return str(e)

    def lfs_status(self) -> str:
        try:
            return self.runner.run(["lfs", "status"])
        except GitCommandError as e:
            return str(e)
