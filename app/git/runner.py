import os
import shlex
import shutil
import subprocess
import threading
from typing import Iterator, Optional


class GitCommandError(Exception):
    def __init__(self, cmd: list[str], returncode: int, stderr: str, stdout: str = ""):
        self.cmd = cmd
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        shown = " ".join(cmd[1:])
        if len(shown) > 400:   # thousands of paths would bury the actual error
            shown = shown[:400] + " …"
        super().__init__(f"git {shown} failed (exit {returncode}): {stderr}")


_AUTH_PATTERNS = (
    "authentication failed",
    "permission denied",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "enter passphrase",
    "bad credentials",
    "repository not found",
    "403",
    "401",
)


def is_auth_error(stderr: str) -> bool:
    lower = stderr.lower()
    return any(p in lower for p in _AUTH_PATTERNS)


def find_terminal() -> str:
    for t in ("konsole", "xterm", "alacritty", "kitty", "foot"):
        found = shutil.which(t)
        if found:
            return found
    return ""


def open_terminal_in(directory: str) -> None:
    """Open a terminal emulator whose working directory is `directory`.

    The terminal is started detached, so it outlives (and never blocks) the app.
    The directory is passed as the process cwd, which every emulator honours.
    """
    terminal = find_terminal()
    if not terminal:
        raise GitCommandError(["terminal"], -1, "Не найден эмулятор терминала (konsole, xterm)")
    subprocess.Popen(
        [terminal], cwd=directory, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


class GitRunner:
    def __init__(self, repo_path: str):
        self.repo_path = repo_path
        # Held for the duration of multi-step write operations (e.g. split_commit)
        # to prevent concurrent writes from interleaving.
        self.write_lock = threading.Lock()

    def _base_cmd(self, args: list[str]) -> list[str]:
        return ["git", "-C", self.repo_path, "-c", "core.quotePath=false"] + args

    def _build_env(self) -> dict:
        from app.config import get_git_ssh_command, get_askpass_path, ensure_agent_running
        # SSH/ASKPASS config is regenerated from files under ~/.config on
        # every git call. If that directory was deleted (or is mid-recreation
        # right after a fresh launch) these must never be allowed to raise —
        # local operations like add/restore/stash must keep working even
        # with a completely empty/missing config dir.
        try:
            ssh_cmd = get_git_ssh_command()
        except Exception:
            ssh_cmd = None
        # Make sure SSH_AUTH_SOCK points at a live agent *before* os.environ
        # gets copied below -- otherwise a desktop launcher that didn't
        # propagate the session's agent leaves every SSH remote call hitting
        # a passphrase prompt it can't answer (GIT_TERMINAL_PROMPT=0 below
        # just turns that into a hard failure) even though a usable agent
        # exists or was already unlocked in a previous run. Cached after the
        # first call, so this is a no-op on every subsequent git command.
        # Unconditional: plain `ssh` (no custom -F config, i.e. no SSH
        # profile with a hostname set) still consults SSH_AUTH_SOCK, so this
        # must run even when ssh_cmd ends up None.
        try:
            ensure_agent_running()
        except Exception:
            pass
        env = os.environ.copy()
        # Fail fast on auth prompts — we detect and retry in terminal instead
        env["GIT_TERMINAL_PROMPT"] = "0"
        # Pin git's own output to English/C regardless of the user's system
        # locale (e.g. Equestria OS or any non-English setup). We don't
        # currently parse git's free-text messages for anything user-facing,
        # but keeping it deterministic avoids silent locale-dependent
        # mismatches creeping back in later.
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        if ssh_cmd:
            env["GIT_SSH_COMMAND"] = ssh_cmd
        try:
            askpass = get_askpass_path()
        except Exception:
            askpass = None
        if askpass:
            env["GIT_ASKPASS"] = askpass
            env["SSH_ASKPASS"] = askpass
        return env

    def run(self, args: list[str], input: Optional[str] = None, timeout: Optional[int] = None,
            env: Optional[dict[str, str]] = None) -> str:
        """Run git; `env` adds variables on top of the usual environment."""
        cmd = self._base_cmd(args)
        env = {**self._build_env(), **(env or {})}
        try:
            result = subprocess.run(
                cmd,
                input=input,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise GitCommandError(cmd, -1, "Command timed out")
        except FileNotFoundError:
            raise GitCommandError(cmd, -1, "git not found in PATH")
        if result.returncode != 0:
            raise GitCommandError(cmd, result.returncode, result.stderr, result.stdout)
        return result.stdout

    def run_bytes(self, args: list[str], timeout: Optional[int] = None) -> bytes:
        cmd = self._base_cmd(args)
        env = self._build_env()
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise GitCommandError(cmd, -1, "Command timed out")
        if result.returncode != 0:
            raise GitCommandError(
                cmd, result.returncode,
                result.stderr.decode("utf-8", errors="replace"),
            )
        return result.stdout

    def open_binary_stream(self, args: list[str]) -> subprocess.Popen:
        """Start git and hand back the process with a readable binary stdout.

        For commands whose output can be huge (e.g. `git archive`) and must be
        consumed incrementally instead of being buffered in memory. The caller
        owns the process: read stdout, then call `wait()`.
        """
        return subprocess.Popen(
            self._base_cmd(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self._build_env(),
        )

    def run_streaming(self, args: list[str]) -> Iterator[str]:
        import re
        cmd = self._base_cmd(args)
        env = self._build_env()
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env,
        )
        collected: list[str] = []
        buf = ""
        try:
            while True:
                chunk = proc.stdout.read(512)
                if not chunk:
                    if buf.strip():
                        collected.append(buf)
                        yield buf
                    break
                buf += chunk
                # Split on \r or \n so git's \r-based progress lines are emitted promptly
                parts = re.split(r"[\r\n]", buf)
                for line in parts[:-1]:
                    if line.strip():
                        collected.append(line)
                        yield line
                buf = parts[-1]
        finally:
            proc.stdout.close()
            proc.wait()
        if proc.returncode != 0:
            raise GitCommandError(cmd, proc.returncode, "\n".join(collected))

    def run_in_terminal(self, args: list[str]) -> None:
        """Open a terminal window and run the git command interactively."""
        terminal = find_terminal()
        if not terminal:
            raise GitCommandError(args, -1, "Не найден эмулятор терминала (konsole, xterm)")

        cmd_parts = self._base_cmd(args)
        shell_cmd = " ".join(shlex.quote(p) for p in cmd_parts)
        script = f'{shell_cmd}; echo ""; echo "──── Нажмите Enter чтобы закрыть ────"; read _'

        term_name = os.path.basename(terminal)
        if term_name == "konsole":
            proc = subprocess.Popen(
                [terminal, "--hide-menubar", "--hide-tabbar", "-e", "bash", "-c", script]
            )
        elif term_name in ("alacritty", "kitty", "foot"):
            proc = subprocess.Popen([terminal, "-e", "bash", "-c", script])
        else:
            proc = subprocess.Popen([terminal, "-e", f"bash -c {shlex.quote(script)}"])
        proc.wait()
