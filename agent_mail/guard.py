from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from .models import utc_now
from .store import (
    MailStore,
    ValidationError,
    _normalize_path,
    _normalize_repo,
    parse_repo_identity,
    paths_overlap,
    repos_match,
)
from .sync import _find_git

MARKER_START = "# >>> amail-claim-guard >>>"
MARKER_END = "# <<< amail-claim-guard <<<"

VALID_HOOKS: Tuple[str, ...] = ("pre-commit", "pre-push", "both")
VALID_MODES: Tuple[str, ...] = ("block", "warn")
VALID_STAGES: Tuple[str, ...] = ("staged", "push")

_SCP_REMOTE_RE = re.compile(r"^[^@/\s]+@[^:/\s]+:(.+)$")
_URL_REMOTE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]+/(.+)$")


def _run_git(cwd: Path, args: List[str]) -> subprocess.CompletedProcess:
    git_bin = _find_git()
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        [git_bin, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _resolve_git_context(repo_path: Union[str, Path] = ".") -> Tuple[Path, Path]:
    """Return ``(repo_root, hooks_dir)`` for a git repository or worktree."""
    cwd = Path(repo_path).expanduser().resolve()
    if not cwd.exists():
        raise ValidationError(f"Repository path does not exist: {cwd}")
    if cwd.is_file():
        cwd = cwd.parent

    top_proc = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if top_proc.returncode != 0 or not top_proc.stdout.strip():
        detail = (top_proc.stderr or top_proc.stdout or "").strip()
        raise ValidationError(f"Not a git repository: {cwd}" + (f" ({detail})" if detail else ""))
    repo_root = Path(top_proc.stdout.strip()).resolve()

    hooks_proc = _run_git(repo_root, ["rev-parse", "--git-path", "hooks"])
    if hooks_proc.returncode != 0 or not hooks_proc.stdout.strip():
        hooks_dir = repo_root / ".git" / "hooks"
    else:
        raw_hooks = Path(hooks_proc.stdout.strip())
        hooks_dir = raw_hooks.resolve() if raw_hooks.is_absolute() else (repo_root / raw_hooks).resolve()
    return repo_root, hooks_dir


def _parse_remote_org_repo(remote_url: str) -> Optional[str]:
    """Parse ``org/repo`` from HTTPS, SSH, or SCP-style git remote URLs."""
    raw = (remote_url or "").strip()
    if not raw:
        return None
    path_part: Optional[str] = None
    url_match = _URL_REMOTE_RE.match(raw)
    if url_match:
        path_part = url_match.group(1)
    else:
        scp_match = _SCP_REMOTE_RE.match(raw)
        if scp_match:
            path_part = scp_match.group(1)
    if not path_part:
        return None

    cleaned = path_part.strip().strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return None


@dataclass(frozen=True)
class PushRefUpdate:
    """One ref-update line supplied on stdin by git's pre-push hook."""

    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str

    @property
    def is_delete(self) -> bool:
        return _is_zero_sha(self.local_sha)

    @property
    def is_new_remote(self) -> bool:
        return _is_zero_sha(self.remote_sha)


def _is_zero_sha(sha: str) -> bool:
    return len(sha) >= 40 and all(ch == "0" for ch in sha)


def _parse_push_ref_updates(stdin_text: Optional[str]) -> List[PushRefUpdate]:
    """Parse git pre-push stdin lines: ``<local_ref> <local_sha> <remote_ref> <remote_sha>``."""
    updates: List[PushRefUpdate] = []
    for raw_line in (stdin_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        updates.append(
            PushRefUpdate(
                local_ref=parts[0],
                local_sha=parts[1],
                remote_ref=parts[2],
                remote_sha=parts[3],
            )
        )
    return updates


def _candidate_repo_identifiers(
    repo_root: Path,
    repo_name: Optional[str] = None,
    is_git_repo: bool = True,
) -> List[str]:
    """Build canonical repo identifiers for alias-aware claim matching."""
    raw_candidates: List[str] = []
    if repo_name and repo_name.strip():
        raw_candidates.append(_normalize_repo(repo_name))

    if is_git_repo:
        rem_proc = _run_git(repo_root, ["remote", "get-url", "origin"])
        if rem_proc.returncode == 0 and rem_proc.stdout.strip():
            org_repo = _parse_remote_org_repo(rem_proc.stdout.strip())
            if org_repo:
                raw_candidates.append(_normalize_repo(org_repo))

    raw_candidates.append(_normalize_repo(repo_root.name))

    qualified_names: Set[str] = set()
    for cand in raw_candidates:
        ident = parse_repo_identity(cand)
        if ident.name and ident.namespace:
            qualified_names.add(ident.name)

    deduped: List[str] = []
    seen: Set[Tuple[str, str]] = set()
    for cand in raw_candidates:
        ident = parse_repo_identity(cand)
        if not ident.name:
            continue
        if not ident.namespace and ident.name in qualified_names:
            continue
        key = (ident.namespace, ident.name)
        if key not in seen:
            seen.add(key)
            deduped.append(cand)
    return deduped


def _collect_new_ref_files(repo_root: Path, local_sha: str) -> List[str]:
    proc = _run_git(
        repo_root,
        ["log", "--format=", "--name-only", "--no-renames", local_sha, "--not", "--remotes"],
    )
    if proc.returncode == 0:
        return proc.stdout.splitlines()
    fallback = _run_git(
        repo_root,
        ["diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "--no-renames", local_sha],
    )
    return fallback.stdout.splitlines() if fallback.returncode == 0 else []


def _collect_changed_files(
    repo_root: Path,
    stage: str,
    stdin_text: Optional[str] = None,
) -> List[str]:
    """Collect repo-relative paths for staged changes or unpushed/HEAD commits."""
    if stage == "staged":
        proc = _run_git(
            repo_root,
            ["diff", "--cached", "--no-renames", "--name-only", "--diff-filter=ACMRD"],
        )
        raw_lines = proc.stdout.splitlines() if proc.returncode == 0 else []
    elif stage == "push":
        push_updates = _parse_push_ref_updates(stdin_text)
        if push_updates:
            raw_lines = []
            for upd in push_updates:
                if upd.is_delete:
                    continue
                if upd.is_new_remote:
                    raw_lines.extend(_collect_new_ref_files(repo_root, upd.local_sha))
                else:
                    diff_proc = _run_git(
                        repo_root,
                        ["diff", "--no-renames", "--name-only", f"{upd.remote_sha}..{upd.local_sha}"],
                    )
                    if diff_proc.returncode == 0:
                        raw_lines.extend(diff_proc.stdout.splitlines())
                    else:
                        raw_lines.extend(_collect_new_ref_files(repo_root, upd.local_sha))
        else:
            proc = _run_git(repo_root, ["diff", "--no-renames", "--name-only", "@{u}..HEAD"])
            if proc.returncode == 0:
                raw_lines = proc.stdout.splitlines()
            else:
                fallback = _run_git(
                    repo_root,
                    ["diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "HEAD"],
                )
                raw_lines = fallback.stdout.splitlines() if fallback.returncode == 0 else []
    else:
        raise ValidationError(f"Invalid stage {stage!r}; expected one of {VALID_STAGES}")

    result: List[str] = []
    seen: Set[str] = set()
    for line in raw_lines:
        norm = _normalize_path(line)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _resolve_amail_bin(amail_bin: Optional[str] = None) -> str:
    if amail_bin and str(amail_bin).strip():
        return str(amail_bin).strip()

    if sys.argv and sys.argv[0]:
        argv0 = Path(sys.argv[0])
        if argv0.name == "amail" and argv0.is_file() and os.access(str(argv0), os.X_OK):
            return str(argv0.resolve())

    local_bin = Path(__file__).resolve().parent.parent / "bin" / "amail"
    if local_bin.is_file() and os.access(str(local_bin), os.X_OK):
        return str(local_bin)

    found = shutil.which("amail")
    if found:
        return found
    return "amail"


def _render_hook_block(
    hook_name: str,
    mode: str,
    home: Optional[Union[str, Path]],
    amail_bin: str,
    repo_name: Optional[str],
) -> str:
    stage = "staged" if hook_name == "pre-commit" else "push"
    quoted_bin = shlex.quote(amail_bin)

    extra_args: List[str] = []
    if home is not None and str(home).strip():
        extra_args.extend(["--home", shlex.quote(str(Path(home).expanduser().resolve()))])
    if repo_name and repo_name.strip():
        extra_args.extend(["--repo-name", shlex.quote(repo_name.strip())])
    extra_str = (" " + " ".join(extra_args)) if extra_args else ""

    lines = [
        MARKER_START,
        'if [ "${AGENT_MAIL_GUARD_MODE:-}" != "off" ] && [ "${AMAIL_ALLOW_CLAIM_CONFLICT:-0}" != "1" ] && [ "${AGENT_MAIL_ALLOW_CLAIM_CONFLICT:-0}" != "1" ]; then',
        f"  _amail_bin={quoted_bin}",
        '  if [ ! -x "$_amail_bin" ]; then',
        '    _amail_bin="$(command -v amail 2>/dev/null || true)"',
        "  fi",
        '  if [ -n "$_amail_bin" ]; then',
        '    _amail_repo="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"',
        f'    _amail_mode="${{AGENT_MAIL_GUARD_MODE:-{mode}}}"',
        '    if [ -n "${AGENT_MAIL_AGENT:-}" ]; then',
        f'      "$_amail_bin" claim check-guard --quiet --repo "$_amail_repo" --stage {stage} --mode "$_amail_mode" --as "$AGENT_MAIL_AGENT"{extra_str}',
        "    else",
        f'      "$_amail_bin" claim check-guard --quiet --repo "$_amail_repo" --stage {stage} --mode "$_amail_mode"{extra_str}',
        "    fi",
        "    _amail_rc=$?",
        '    if [ "$_amail_rc" -ne 0 ]; then',
        '      exit "$_amail_rc"',
        "    fi",
        "  else",
        '    echo "agent-mail guard warning: amail binary not found; skipping claim check" >&2',
        "  fi",
        "fi",
        MARKER_END,
    ]
    return "\n".join(lines)


def _insert_or_replace_block(existing: Optional[str], block: str) -> str:
    """Insert or idempotently replace the guard block in a hook script.

    When adding to an existing hook without our marker, inserts immediately
    after the ``#!`` shebang line so existing ``exit 0`` or ``exec`` statements
    cannot bypass the guard.
    """
    if not existing or not existing.strip():
        return "#!/bin/sh\n" + block + "\n"

    start_idx = existing.find(MARKER_START)
    end_idx = existing.find(MARKER_END)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        end_line_end = end_idx + len(MARKER_END)
        before = existing[:start_idx]
        after = existing[end_line_end:]
        combined = before + block + after
        return combined if combined.endswith("\n") else combined + "\n"

    lines = existing.splitlines(keepends=True)
    if lines and lines[0].startswith("#!"):
        shebang = lines[0]
        if not shebang.endswith("\n"):
            shebang += "\n"
        rest = "".join(lines[1:])
        sep = "\n" if rest and not rest.startswith("\n") else ""
        combined = shebang + block + "\n" + sep + rest
    else:
        combined = "#!/bin/sh\n" + block + "\n\n" + existing

    return combined if combined.endswith("\n") else combined + "\n"


def _strip_block(existing: str) -> Tuple[Optional[str], bool]:
    """Remove the guard marker block. Returns ``(new_content_or_none_to_delete, removed)``."""
    start_idx = existing.find(MARKER_START)
    end_idx = existing.find(MARKER_END)
    if start_idx == -1 or end_idx == -1 or end_idx <= start_idx:
        return existing, False

    end_pos = end_idx + len(MARKER_END)
    if end_pos < len(existing) and existing[end_pos] == "\n":
        end_pos += 1
    before = existing[:start_idx]
    after = existing[end_pos:]
    # Collapse extra blank line we may have added right after the block
    if before.endswith("\n") and after.startswith("\n"):
        after = after[1:]

    remaining = before + after
    non_empty = [ln.strip() for ln in remaining.splitlines() if ln.strip()]
    if not non_empty or (len(non_empty) == 1 and non_empty[0].startswith("#!")):
        return None, True
    if not remaining.endswith("\n"):
        remaining += "\n"
    return remaining, True


def install_guard(
    repo_path: Union[str, Path] = ".",
    hook: str = "pre-commit",
    mode: str = "block",
    home: Optional[Union[str, Path]] = None,
    amail_bin: Optional[str] = None,
    repo_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Install idempotent claim-guard git hook(s) without clobbering existing hooks."""
    clean_hook = (hook or "").strip()
    if clean_hook not in VALID_HOOKS:
        raise ValidationError(f"Invalid hook {hook!r}; expected one of {VALID_HOOKS}")
    clean_mode = (mode or "").strip()
    if clean_mode not in VALID_MODES:
        raise ValidationError(f"Invalid mode {mode!r}; expected one of {VALID_MODES}")

    repo_root, hooks_dir = _resolve_git_context(repo_path)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    resolved_bin = _resolve_amail_bin(amail_bin)

    target_hooks = ["pre-commit", "pre-push"] if clean_hook == "both" else [clean_hook]
    installed: List[Dict[str, Any]] = []

    for hook_name in target_hooks:
        hook_path = hooks_dir / hook_name
        existing_text = hook_path.read_text(encoding="utf-8") if hook_path.exists() else None
        had_existing = existing_text is not None and bool(existing_text.strip())
        had_marker = bool(existing_text and MARKER_START in existing_text and MARKER_END in existing_text)

        block = _render_hook_block(
            hook_name=hook_name,
            mode=clean_mode,
            home=home,
            amail_bin=resolved_bin,
            repo_name=repo_name,
        )
        updated = _insert_or_replace_block(existing_text, block)
        with open(hook_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(updated)
        os.chmod(hook_path, 0o755)

        installed.append(
            {
                "hook": hook_name,
                "path": str(hook_path),
                "mode": clean_mode,
                "updated_existing": had_marker,
                "chained_existing": had_existing and not had_marker,
            }
        )

    return {
        "ok": True,
        "repo_root": str(repo_root),
        "hooks_dir": str(hooks_dir),
        "mode": clean_mode,
        "amail_bin": resolved_bin,
        "installed": installed,
    }


def uninstall_guard(
    repo_path: Union[str, Path] = ".",
    hook: str = "both",
) -> Dict[str, Any]:
    """Cleanly remove claim-guard blocks from git hooks, preserving user hook logic."""
    clean_hook = (hook or "").strip()
    if clean_hook not in VALID_HOOKS:
        raise ValidationError(f"Invalid hook {hook!r}; expected one of {VALID_HOOKS}")

    repo_root, hooks_dir = _resolve_git_context(repo_path)
    target_hooks = ["pre-commit", "pre-push"] if clean_hook == "both" else [clean_hook]

    removed: List[str] = []
    deleted_files: List[str] = []
    restored_files: List[str] = []

    for hook_name in target_hooks:
        hook_path = hooks_dir / hook_name
        if not hook_path.exists() or not hook_path.is_file():
            continue
        existing = hook_path.read_text(encoding="utf-8")
        new_content, did_remove = _strip_block(existing)
        if not did_remove:
            continue
        removed.append(hook_name)
        if new_content is None:
            hook_path.unlink()
            deleted_files.append(str(hook_path))
        else:
            with open(hook_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(new_content)
            restored_files.append(str(hook_path))

    return {
        "ok": True,
        "repo_root": str(repo_root),
        "hooks_dir": str(hooks_dir),
        "removed": removed,
        "deleted_files": deleted_files,
        "restored_files": restored_files,
    }


def check_guard(
    store: MailStore,
    repo_path: Union[str, Path] = ".",
    agent_id: Optional[str] = None,
    stage: str = "staged",
    mode: str = "block",
    repo_name: Optional[str] = None,
    paths: Optional[Sequence[str]] = None,
    stdin_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Check staged/push (or explicit) paths against active peer claims."""
    clean_stage = (stage or "staged").strip()
    if clean_stage not in VALID_STAGES:
        raise ValidationError(f"Invalid stage {stage!r}; expected one of {VALID_STAGES}")

    env_mode = os.environ.get("AGENT_MAIL_GUARD_MODE", "").strip().lower()
    raw_mode = (mode or "block").strip().lower()
    effective_mode = env_mode if env_mode in ("block", "warn", "off") else raw_mode
    if effective_mode not in ("block", "warn", "off"):
        raise ValidationError(f"Invalid mode {mode!r}; expected one of {VALID_MODES}")

    bypassed = (
        effective_mode == "off"
        or os.environ.get("AMAIL_ALLOW_CLAIM_CONFLICT", "").strip() == "1"
        or os.environ.get("AGENT_MAIL_ALLOW_CLAIM_CONFLICT", "").strip() == "1"
    )

    is_git_repo = True
    if paths is None:
        repo_root, _hooks_dir = _resolve_git_context(repo_path)
        checked_files = _collect_changed_files(repo_root, clean_stage, stdin_text=stdin_text)
    else:
        try:
            repo_root, _hooks_dir = _resolve_git_context(repo_path)
        except ValidationError:
            repo_root = Path(repo_path).expanduser().resolve()
            is_git_repo = False
        checked_files = []
        seen: Set[str] = set()
        for raw_p in paths:
            norm = _normalize_path(str(raw_p))
            if norm and norm not in seen:
                seen.add(norm)
                checked_files.append(norm)

    clean_agent = (agent_id or "").strip() or None
    candidates = _candidate_repo_identifiers(
        repo_root=repo_root,
        repo_name=repo_name,
        is_git_repo=is_git_repo,
    )

    now = utc_now()
    conflicts: List[Dict[str, Any]] = []
    if checked_files and effective_mode != "off":
        for claim, _path in store._load_all_claims():
            if not claim.is_active(now=now):
                continue
            if not any(repos_match(claim.repo, cand) for cand in candidates):
                continue
            if clean_agent and claim.agent_id == clean_agent:
                continue

            overlapping: List[Dict[str, str]] = []
            seen_pairs: Set[Tuple[str, str]] = set()
            for changed_file in checked_files:
                for claim_path in claim.paths:
                    if paths_overlap(changed_file, claim_path) and (changed_file, claim_path) not in seen_pairs:
                        seen_pairs.add((changed_file, claim_path))
                        overlapping.append({"file": changed_file, "claim_path": claim_path})
            if overlapping:
                entry = claim.to_dict(now=now)
                entry["overlapping_paths"] = overlapping
                conflicts.append(entry)

    blocked = bool(conflicts) and effective_mode == "block" and not bypassed
    result: Dict[str, Any] = {
        "ok": not blocked,
        "blocked": blocked,
        "mode": effective_mode,
        "stage": clean_stage,
        "repo": (repo_name.strip() if repo_name and repo_name.strip() else repo_root.name),
        "repo_root": str(repo_root),
        "checked_files": checked_files,
        "conflicts": conflicts,
    }
    if clean_agent:
        result["agent_id"] = clean_agent
    elif conflicts:
        holders = ", ".join(sorted({c["agent_id"] for c in conflicts}))
        result["note"] = (
            f"No agent identity set; active claim(s) held by {holders}. "
            "Set AGENT_MAIL_AGENT=<you> or pass --as <you> if you are the claim holder."
        )
    if bypassed:
        result["bypassed"] = True
    return result
