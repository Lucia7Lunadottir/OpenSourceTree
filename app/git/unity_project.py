"""Preparing a repository for a whole Unity project (not a package).

* `.gitignore` — what Unity rebuilds by itself (Library/, Temp/, Logs/, obj/,
  IDE project files…): gigabytes of cache that must never reach the history.
* `.gitattributes` — textures, models, audio, video and fonts go through
  Git LFS, so every new version of a big file doesn't stay in the history
  in full. LFS works with a store on this disk as well as with a server.

Existing files are extended, never overwritten: only lines that are missing
are appended.
"""
import os
import shutil

from .repo import GitRepo

GITIGNORE_LINES = [
    "/[Ll]ibrary/",
    "/[Tt]emp/",
    "/[Oo]bj/",
    "/[Bb]uild/",
    "/[Bb]uilds/",
    "/[Ll]ogs/",
    "/[Uu]ser[Ss]ettings/",
    "/[Mm]emoryCaptures/",
    "/[Rr]ecordings/",
    "# .meta files belong to their assets and must be committed",
    "!/[Aa]ssets/**/*.meta",
    "/[Aa]ssets/Plugins/Editor/JetBrains*",
    ".vs/",
    ".vscode/",
    ".idea/",
    ".gradle/",
    "ExportedObj/",
    "*.csproj",
    "*.unityproj",
    "*.sln",
    "*.slnx",
    "*.suo",
    "*.tmp",
    "*.user",
    "*.userprefs",
    "*.pidb",
    "*.booproj",
    "*.svd",
    "*.pdb",
    "*.mdb",
    "*.opendb",
    "*.VC.db",
    "*.pidb.meta",
    "*.pdb.meta",
    "*.mdb.meta",
    "sysinfo.txt",
    "crashlytics-build.properties",
    "*.apk",
    "*.aab",
    "*.app",
    "/[Aa]ssets/[Aa]ddressable[Aa]ssets[Dd]ata/*/*.bin*",
    "/[Aa]ssets/[Ss]treamingAssets/aa.meta",
    "/[Aa]ssets/[Ss]treamingAssets/aa/*",
]

LFS_EXTENSIONS = [
    # images
    "png", "jpg", "jpeg", "tga", "tif", "tiff", "psd", "psb", "exr", "hdr", "bmp", "gif", "webp",
    # 3D
    "fbx", "obj", "blend", "dae", "3ds", "max", "ma", "mb", "glb", "gltf", "abc",
    # audio
    "wav", "mp3", "ogg", "aif", "aiff", "flac",
    # video
    "mp4", "mov", "webm", "avi",
    # fonts and other binaries
    "ttf", "otf", "cubemap", "unitypackage", "zip", "so", "dll", "a",
]


def _any_case(ext: str) -> str:
    """png → [pP][nN][gG]: attribute patterns are case-sensitive on Linux."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in ext)


def lfs_available() -> bool:
    return shutil.which("git-lfs") is not None


class UnityProjectTemplate:
    def __init__(self, use_lfs: bool = True):
        self.use_lfs = use_lfs and lfs_available()

    def gitattributes_lines(self) -> list[str]:
        return [f"*.{_any_case(ext)} filter=lfs diff=lfs merge=lfs -text" for ext in LFS_EXTENSIONS]

    def apply(self, repo: GitRepo) -> list[str]:
        """Write the files into the repository; returns the names of the ones changed."""
        changed = []
        if self._merge(os.path.join(repo.path, ".gitignore"), "# Unity", GITIGNORE_LINES):
            changed.append(".gitignore")
        if self.use_lfs:
            if self._merge(os.path.join(repo.path, ".gitattributes"), "# Unity: big files through Git LFS",
                           self.gitattributes_lines()):
                changed.append(".gitattributes")
            repo.runner.run(["lfs", "install", "--local"])
        return changed

    @staticmethod
    def _merge(path: str, header: str, lines: list[str]) -> bool:
        text = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        present = {l.strip() for l in text.splitlines()}
        missing = [l for l in lines if l.strip() not in present]
        if not missing:
            return False
        if text and not text.endswith("\n"):
            text += "\n"
        if text:
            text += "\n"
        text += "\n".join([header] + missing) + "\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return True
