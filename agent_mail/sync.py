from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any, ContextManager, Dict, Iterator, List, Optional, Union

if os.name == "nt":
    import msvcrt
    fcntl = None
else:
    try:
        import fcntl
    except ImportError:
        fcntl = None

from .ids import default_node
from .models import utc_now_iso
from .store import AgentMailError, MailStore, resolve_home


class SyncError(AgentMailError):
    """Raised when git synchronization fails."""


class GitIndexLocked(SyncError):
    """Git owns the index lock. Retry later without deleting the lock."""


def _find_git() -> str:
    if os.path.isfile("/usr/bin/git") and os.access("/usr/bin/git", os.X_OK):
        return "/usr/bin/git"
    found = shutil.which("git")
    if found:
        return found
    return "git"


DEFAULT_GIT_TIMEOUT = 30.0


def _git_timeout() -> float:
    try:
        return float(os.environ.get("AGENT_MAIL_GIT_TIMEOUT", DEFAULT_GIT_TIMEOUT))
    except ValueError:
        return DEFAULT_GIT_TIMEOUT


def _run_git(
    home: Path,
    args: List[str],
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run git with a timeout, so a hung fetch cannot hold the sync lock forever."""
    git_bin = _find_git()
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    timeout = _git_timeout()
    try:
        # Own process group: on timeout the ssh child dies too, instead of
        # keeping our pipes open and blocking communicate().
        child = subprocess.Popen(
            [git_bin, *args],
            cwd=str(home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        raise SyncError(f"Failed to execute git ({git_bin}): {exc}") from exc
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (OSError, AttributeError):
            child.kill()
        child.communicate()
        raise SyncError(f"git {' '.join(args)} timed out after {timeout:g}s") from None
    proc = subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)

    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise SyncError(f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc


def _ensure_git_identity(home: Path) -> None:
    name_proc = _run_git(home, ["config", "user.name"], check=False)
    if name_proc.returncode != 0 or not name_proc.stdout.strip():
        _run_git(home, ["config", "--local", "user.name", "agent-mail"])

    email_proc = _run_git(home, ["config", "user.email"], check=False)
    if email_proc.returncode != 0 or not email_proc.stdout.strip():
        _run_git(home, ["config", "--local", "user.email", "agent-mail@local"])


def _has_head_commit(home: Path) -> bool:
    proc = _run_git(home, ["rev-parse", "--verify", "HEAD"], check=False)
    return proc.returncode == 0


def _current_branch(home: Path, fallback: str = "main") -> str:
    proc = _run_git(home, ["symbolic-ref", "--short", "HEAD"], check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return fallback


def _has_local_store_data(home: Path) -> bool:
    """Return True if the store already has any user records beyond bootstrap files."""
    for sub in ("registry", "plans", "messages", "cursors", "claims"):
        sub_dir = home / sub
        if sub_dir.exists():
            for child in sub_dir.iterdir():
                if not child.name.startswith("."):
                    return True
    return False


def init_git_sync(
    home: Optional[Union[str, Path]] = None,
    remote_url: Optional[str] = None,
    branch: str = "main",
    remote: str = "origin",
) -> Dict[str, Any]:
    """Initialize a git repository for the agent_mail store and optionally attach a remote.

    If a remote URL is provided and the remote branch already exists while this
    local store has no commits or user data yet, the remote branch is fetched
    and checked out first so this machine joins the existing store cleanly
    without conflicting `.agent_mail.json` root commits.
    """
    resolved_home = resolve_home(home)
    MailStore(resolved_home).require_internal_home()
    resolved_home.mkdir(parents=True, exist_ok=True)

    git_dir = resolved_home / ".git"
    initialized = False
    if not git_dir.exists():
        initialized = True
        proc = _run_git(resolved_home, ["init", "-b", branch], check=False)
        if proc.returncode != 0:
            _run_git(resolved_home, ["init"])
            _run_git(resolved_home, ["checkout", "-B", branch], check=False)

    _ensure_git_identity(resolved_home)

    configured_remote_url: Optional[str] = None
    if remote_url and remote_url.strip():
        clean_url = remote_url.strip()
        existing = _run_git(resolved_home, ["remote", "get-url", remote], check=False)
        if existing.returncode == 0:
            _run_git(resolved_home, ["remote", "set-url", remote, clean_url])
        else:
            _run_git(resolved_home, ["remote", "add", remote, clean_url])
        configured_remote_url = clean_url
    else:
        existing = _run_git(resolved_home, ["remote", "get-url", remote], check=False)
        if existing.returncode == 0:
            configured_remote_url = existing.stdout.strip()

    joined_remote = False
    if configured_remote_url and not _has_head_commit(resolved_home) and not _has_local_store_data(resolved_home):
        fetch_proc = _run_git(resolved_home, ["fetch", remote], check=False)
        if fetch_proc.returncode == 0:
            remote_ref = f"refs/remotes/{remote}/{branch}"
            if _run_git(resolved_home, ["rev-parse", "--verify", remote_ref], check=False).returncode == 0:
                _run_git(resolved_home, ["checkout", "-f", "-B", branch, f"{remote}/{branch}"])
                joined_remote = True

    MailStore(resolved_home).init()

    return {
        "home": str(resolved_home),
        "initialized": initialized,
        "joined_remote": joined_remote,
        "branch": _current_branch(resolved_home, fallback=branch),
        "remote": remote if configured_remote_url else None,
        "remote_url": configured_remote_url,
    }


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    if os.name == "nt":
        # Preserve the public sync timeout without translating exceptions
        # raised by the caller while it owns the lock.
        with ExitStack() as stack:
            try:
                stack.enter_context(_exclusive_lock(lock_path, timeout=150))
            except TimeoutError:
                raise SyncError("Agent Mail lock is busy") from None
            yield
        return
    if fcntl is None:
        raise SyncError("No file locking available")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def _exclusive_lock(path: Path, *, timeout: float = 120.0) -> Iterator[None]:
    """Hold a process-exclusive file lock; only contention is retried."""
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Lock timeout must be finite and non-negative")
    if os.name != "nt" and fcntl is None:
        raise SyncError("No file locking available")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Do not truncate, replace, or unlink the shared lock file. Windows permits
    # byte-range locks past EOF, so even an empty file needs no competing write.
    with open(path, "a+b") as lock_fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if os.name == "nt":
                    winerror = getattr(exc, "winerror", None)
                    # The CRT normally reports lock contention as EACCES without
                    # winerror. A distinct Windows error must not be retried.
                    contended = winerror == 33 or (
                        winerror is None and exc.errno in (errno.EACCES, errno.EAGAIN)
                    )
                else:
                    contended = exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
                if not contended:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {timeout:g}s waiting for lock {path}"
                    ) from exc
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            if os.name == "nt":
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _sync_lock(home: Path) -> ContextManager[None]:
    """Serialize Git syncs without blocking cursor updates during network calls."""
    return _file_lock(home / "tmp" / "sync.lock")


def sync_store(
    home: Optional[Union[str, Path]] = None,
    remote: str = "origin",
    branch: Optional[str] = None,
    commit_message: Optional[str] = None,
    pull_only: bool = False,
    node: Optional[str] = None,
) -> Dict[str, Any]:
    """Commit local store changes, rebase from remote if present, and push."""
    resolved_home = resolve_home(home)
    MailStore(resolved_home).require_internal_home()
    if not (resolved_home / ".git").exists():
        raise SyncError(
            f"Store at {resolved_home} is not a git repository. "
            "Run `amail init --git` first."
        )
    with _sync_lock(resolved_home):
        return _sync_store_locked(resolved_home, remote, branch, commit_message, pull_only, node)


def _sync_store_locked(
    resolved_home: Path,
    remote: str,
    branch: Optional[str],
    commit_message: Optional[str],
    pull_only: bool,
    node: Optional[str],
) -> Dict[str, Any]:
    if (resolved_home / ".git" / "index.lock").exists():
        raise GitIndexLocked("Git index locked. Check for an active writer before retrying sync.")
    _ensure_git_identity(resolved_home)

    target_branch = (branch or "").strip() or _current_branch(resolved_home, fallback="main")

    # Check remote availability early so an uncommitted bootstrap store joins cleanly
    remote_proc = _run_git(resolved_home, ["remote", "get-url", remote], check=False)
    has_remote = remote_proc.returncode == 0 and bool(remote_proc.stdout.strip())
    pulled = False
    has_head = _has_head_commit(resolved_home)

    if has_remote and not has_head and not _has_local_store_data(resolved_home):
        _run_git(resolved_home, ["fetch", remote])
        remote_ref = f"refs/remotes/{remote}/{target_branch}"
        if _run_git(resolved_home, ["rev-parse", "--verify", remote_ref], check=False).returncode == 0:
            _run_git(resolved_home, ["checkout", "-f", "-B", target_branch, f"{remote}/{target_branch}"])
            pulled = True
            has_head = True

    # Ensure .gitignore keeps tmp/ untracked and required dirs exist
    store = MailStore(resolved_home, node=node)
    store.init()

    # 1. Stage and commit any local changes
    _run_git(resolved_home, ["add", "-A"])
    # A message can arrive after add. Only staged changes can be committed.
    staged = _run_git(resolved_home, ["diff", "--cached", "--name-only"])
    committed = False
    if staged.stdout.strip():
        node_label = (node or "").strip() or default_node()
        msg = (
            commit_message.strip()
            if commit_message and commit_message.strip()
            else f"agent-mail sync ({node_label}) {utc_now_iso()}"
        )
        _run_git(resolved_home, ["commit", "-m", msg])
        committed = True
        has_head = True

    commit_sha: Optional[str] = None
    if has_head:
        commit_sha = _run_git(resolved_home, ["rev-parse", "HEAD"]).stdout.strip()

    # 2. Fetch, pull --rebase (skipped when already at remote HEAD), and push
    pushed = False

    if has_remote:
        _run_git(resolved_home, ["fetch", remote])
        remote_ref = f"refs/remotes/{remote}/{target_branch}"
        ref_proc = _run_git(resolved_home, ["rev-parse", "--verify", remote_ref], check=False)
        ref_exists = ref_proc.returncode == 0
        remote_sha = ref_proc.stdout.strip() if ref_exists else None

        if ref_exists:
            if has_head:
                if (not committed) and commit_sha and remote_sha and commit_sha == remote_sha:
                    # Local HEAD already matches fetched remote ref and working tree is clean;
                    # skip redundant `git pull --rebase` network round-trip.
                    pulled = True
                else:
                    try:
                        pull_proc = _run_git(
                            resolved_home,
                            ["pull", "--rebase", "--autostash", remote, target_branch],
                            check=False,
                        )
                    except SyncError:  # timed out, possibly mid-rebase
                        _run_git(resolved_home, ["rebase", "--abort"], check=False)
                        raise
                    if pull_proc.returncode != 0:
                        _run_git(resolved_home, ["rebase", "--abort"], check=False)
                        detail = (pull_proc.stderr or pull_proc.stdout or "").strip()
                        raise SyncError(
                            f"git pull --rebase {remote} {target_branch} failed (aborted rebase): {detail}"
                        )
                    pulled = True
                    commit_sha = _run_git(resolved_home, ["rev-parse", "HEAD"]).stdout.strip()
            else:
                _run_git(
                    resolved_home,
                    ["checkout", "-B", target_branch, f"{remote}/{target_branch}"],
                )
                has_head = True
                pulled = True
                commit_sha = _run_git(resolved_home, ["rev-parse", "HEAD"]).stdout.strip()

        if not pull_only and has_head:
            store.require_internal_home()
            _run_git(resolved_home, ["push", "-u", remote, target_branch])
            pushed = True

    claim_conflicts = store.detect_claim_conflicts()

    parts: List[str] = []
    parts.append("committed local changes" if committed else "working tree clean")
    if has_remote:
        if pulled:
            parts.append(f"pulled {remote}/{target_branch}")
        else:
            parts.append(f"remote branch {remote}/{target_branch} not yet present")
        if pushed:
            parts.append(f"pushed to {remote}/{target_branch}")
        elif pull_only:
            parts.append("push skipped (--pull-only)")
    else:
        parts.append(f"no remote {remote!r} configured (local-only)")

    if claim_conflicts:
        parts.append(
            f"WARNING: {len(claim_conflicts)} overlapping active claim conflict(s) detected after sync"
        )

    return {
        "committed": committed,
        "commit_sha": commit_sha,
        "pulled": pulled,
        "pushed": pushed,
        "remote": remote if has_remote else None,
        "branch": target_branch,
        "claim_conflicts": claim_conflicts,
        "summary": "; ".join(parts),
    }
