import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.git.repo import GitRepo
from app.git.runner import GitCommandError
from app.ui.dialogs.split_commit_dialog import _compute_batches

for _k in ("AUTHOR", "COMMITTER"):
    os.environ.setdefault(f"GIT_{_k}_NAME", "t")
    os.environ.setdefault(f"GIT_{_k}_EMAIL", "t@t")

# what broke: a Windows path saved as a file name on Linux, plus other names git quotes
ODD = ["C:\\ProgramData/Chat (1).docx", 'say "hi".txt', "a -> b.txt", "таб\tчик.txt", " space .txt", "[x]*.txt"]


class SplitCommitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.repo = GitRepo(str(self.root))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, name, text="x"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def big_commit(self):
        """Deletes the odd names, adds and edits files."""
        for name in ODD:
            self.write(name)
        self.write("keep.txt")
        self.commit("base")
        for name in ODD:
            (self.root / name).unlink()
        self.write("keep.txt", "edited")
        self.write("new/one.txt", "1")
        self.write("new/two.txt", "2")
        return self.commit("big")

    def batches(self, sha):
        paths = [p for p, _ in self.repo.get_commit_file_sizes(sha)]
        self.assertEqual(set(paths), set(ODD) | {"keep.txt", "new/one.txt", "new/two.txt"})
        self.assertEqual({p for b in _compute_batches(self.repo.get_commit_file_sizes(sha)) for p in b}, set(paths))
        return [["new/one.txt", "keep.txt"], ["new/two.txt", *ODD]]

    def test_head_with_odd_deleted_names_keeps_uncommitted_work(self):
        sha = self.big_commit()
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.write("keep.txt", "UNSAVED")
        self.write("untracked.txt")
        self.repo.split_commit(sha, self.batches(sha), "big")
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), tree)
        self.assertEqual(self.git("log", "--format=%s").splitlines(), ["big (2/2)", "big (1/2)", "base"])
        self.assertEqual((self.root / "keep.txt").read_text(), "UNSAVED")
        self.assertEqual({e.path for e in self.repo.get_working_copy_status()[1]}, {"keep.txt", "untracked.txt"})
        self.assertEqual(self.git("stash", "list"), "")

    def test_older_commit_and_later_merge(self):
        sha = self.big_commit()
        self.git("checkout", "-qb", "side")
        self.write("side.txt")
        self.commit("side")
        self.git("checkout", "-q", "main")
        self.write("main.txt")
        self.commit("later")
        self.git("merge", "-q", "--no-ff", "-m", "merged", "side")
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.repo.split_commit(sha, self.batches(sha), "big")
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), tree)
        self.assertEqual(len(self.git("rev-list", "--parents", "-n1", "HEAD").split()), 3)
        self.assertNotIn(sha, self.git("rev-list", "HEAD").split())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_root_commit(self):
        self.write("a")
        self.write("b")
        sha = self.commit("root")
        self.repo.split_commit(sha, [["a"], ["b"]], "root")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_failure_changes_nothing(self):
        sha = self.big_commit()
        self.write("keep.txt", "UNSAVED")
        for bad in ([["keep.txt"], ["new/one.txt"]],                      # files left out
                    [["keep.txt"], ['"C:\\\\ProgramData/Chat (1).docx"']]):  # the old quoted name
            with self.assertRaises((RuntimeError, GitCommandError)):
                self.repo.split_commit(sha, bad, "big")
            self.assertEqual(self.git("rev-parse", "HEAD"), sha)
            self.assertEqual((self.root / "keep.txt").read_text(), "UNSAVED")

    def test_odd_names_can_be_listed_staged_and_unstaged(self):
        self.write("base")
        self.commit("base")
        for name in ODD:
            self.write(name)
        self.assertEqual({e.path for e in self.repo.get_working_copy_status()[1]}, set(ODD))
        self.repo.stage_files(ODD)
        self.assertEqual({e.path for e in self.repo.get_working_copy_status()[0]}, set(ODD))
        self.assertEqual({p for p, _ in self.repo.get_staged_file_sizes()}, set(ODD))
        self.repo.unstage_files(ODD)
        self.assertEqual(self.repo.get_working_copy_status()[0], [])
        sha = self.commit("odd")
        self.assertEqual({e.path for e in self.repo.get_commit_files(sha)}, set(ODD))
        self.git("mv", "base", "renamed -> x")
        entry, = self.repo.get_working_copy_status()[0]
        self.assertEqual((entry.status, entry.path, entry.old_path), ("R", "renamed -> x", "base"))

    def test_conflicts_with_odd_name(self):
        name = ODD[0]
        self.write(name, "0")
        self.commit("base")
        self.git("checkout", "-qb", "side")
        self.write(name, "1")
        self.commit("side")
        self.git("checkout", "-q", "main")
        self.write(name, "2")
        self.commit("main")
        subprocess.run(["git", "-C", str(self.root), "merge", "side"], capture_output=True)
        self.assertEqual(self.repo.get_conflicted_files(), [name])


if __name__ == "__main__":
    unittest.main()
