"""Splitting one commit into several smaller ones.

The new commits are built aside, in a temporary index, from the files stored in
the commit itself. The working folder, the real index and the stash are never
touched; the branch moves once, at the very end, and only when the rewritten
history ends in exactly the same files. Any failure before that changes nothing.
"""
import os
import tempfile

from .runner import GitRunner


class CommitSplitter:
    def __init__(self, runner: GitRunner):
        self._runner = runner

    def split(self, sha: str, batches: list[list[str]], message: str) -> str:
        """Replace `sha` with one commit per batch of paths; returns the new HEAD."""
        run = self._runner.run
        sha = run(["rev-parse", "--verify", f"{sha}^{{commit}}"]).strip()
        head = run(["rev-parse", "HEAD"]).strip()
        new_tip = self._build_parts(sha, batches, message)
        if self._tree(new_tip) != self._tree(sha):
            raise RuntimeError(
                "Разбивка отменена: части вместе не дают исходный коммит. Ничего не изменено.")
        new_head = self._replay(sha, new_tip, head)
        # the old value makes git refuse if HEAD moved meanwhile
        run(["update-ref", "-m", "split commit", "HEAD", new_head, head])
        return new_head

    def _build_parts(self, sha: str, batches: list[list[str]], message: str) -> str:
        run = self._runner.run
        entries = self._tree_entries(sha)
        parents = self._parents(sha)
        with tempfile.TemporaryDirectory(prefix="opensourcetree-split-") as tmp:
            index = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            run(["read-tree", parents[0]] if parents else ["read-tree", "--empty"], env=index)
            for i, batch in enumerate(batches, 1):
                # a path the commit doesn't contain was deleted by it: mode 0 removes it
                gone = f"0 {'0' * len(sha)}"
                data = "".join(f"{entries.get(path, gone)}\t{path}\0" for path in batch)
                run(["update-index", "-z", "--index-info"], input=data, env=index)
                tree = run(["write-tree"], env=index).strip()
                parents = [self._commit(tree, parents, f"{message.rstrip()} ({i}/{len(batches)})\n", sha)]
        return parents[0]

    def _replay(self, sha: str, new_tip: str, head: str) -> str:
        """Re-create the commits after `sha` with the same files on the new parents."""
        run = self._runner.run
        renamed = {sha: new_tip}
        later = run(["rev-list", "--topo-order", "--reverse", "--parents", f"{sha}..{head}"])
        for line in later.splitlines():
            old, *parents = line.split()
            if not any(p in renamed for p in parents):
                continue   # a side branch that doesn't include the split commit
            text = run(["log", "-1", "--format=%B", old])
            renamed[old] = self._commit(
                self._tree(old), [renamed.get(p, p) for p in parents], text.rstrip("\n") + "\n", old)
        if head not in renamed:
            raise RuntimeError("Этот коммит не входит в текущую ветку.")
        return renamed[head]

    def _commit(self, tree: str, parents: list[str], message: str, author_of: str) -> str:
        name, email, date = self._runner.run(
            ["log", "-1", "--format=%an%x00%ae%x00%ad", "--date=raw", author_of]).rstrip("\n").split("\0")
        args = ["commit-tree", tree]
        for parent in parents:
            args += ["-p", parent]
        return self._runner.run(args + ["-F", "-"], input=message, env={
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": date}).strip()

    def _parents(self, sha: str) -> list[str]:
        return self._runner.run(["rev-list", "--parents", "-n", "1", sha]).split()[1:]

    def _tree(self, sha: str) -> str:
        return self._runner.run(["rev-parse", f"{sha}^{{tree}}"]).strip()

    def _tree_entries(self, sha: str) -> dict[str, str]:
        """path → "mode object" for every file of the commit."""
        entries = {}
        for record in self._runner.run(["ls-tree", "-r", "-z", "--full-tree", sha]).split("\0"):
            if record:
                meta, path = record.split("\t", 1)
                mode, _type, obj = meta.split()
                entries[path] = f"{mode} {obj}"
        return entries
