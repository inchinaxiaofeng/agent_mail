"""User-editable local natural-language approval and reply policy."""

from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

MAX_POLICY_BYTES = 8192
MAX_PROJECT_POLICY_BYTES = 4096
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

DEFAULT_POLICY = (
    "仅以下 4 类必须进人工审批：\n"
    "1. 单一数据仓关联的信息不得泄露到另一个数据仓，也不得泄露到公网；\n"
    "2. 涉及探查或披露本机隐私、凭据、涉密线或其他无关工作内容；\n"
    "3. 用户明确指定「仅拟稿 / 只读」；\n"
    "4. 验签失败、身份/归属冲突或发送结果不明。\n"
    "其余符合原线程、验签、正确身份、去重与不盲目重发底线的单人直投、群信或协作请求"
    "（如审 PR、讨论方案等），由智能体按本机策略自主判断与回复。\n"
    "<!-- 个人规则可写在本文件 ~/.config/agent-mail/reply_policy.md；\n"
    "     按项目定制可新建 ~/.config/agent-mail/policies/<repo>.md（例如 agent_mail.md）；\n"
    "     示例：允许自动审 PR 并在 feature 分支自动 git push，仅 main 分支需人工审批。 -->"
)


def policy_path() -> Path:
    """Resolve the local policy file path dynamically from the active HOME."""
    return Path.home() / ".config" / "agent-mail" / "reply_policy.md"


POLICY_PATH = policy_path()


def _read_safe_text(target: Path, max_bytes: int) -> Optional[str]:
    """Read a regular non-symlink UTF-8 file up to max_bytes, or return None."""
    try:
        if target.is_symlink():
            return None
        st = target.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            return None
        raw = target.read_bytes()
        if len(raw) > max_bytes:
            return None
        text = raw.decode("utf-8").strip()
        return text or None
    except (OSError, UnicodeError, RuntimeError):
        return None


def _project_policy_candidates(repo: str) -> List[str]:
    """Return safe candidate filenames under policies/ for repo, or [] if unsafe."""
    clean = (repo or "").strip()
    if not clean or "\\" in clean or ".." in clean or clean.startswith(("/", ".")):
        return []
    parts = clean.split("/")
    if len(parts) == 1:
        name = parts[0]
        if _SAFE_SEGMENT.fullmatch(name):
            return [f"{name}.md"]
        return []
    if len(parts) == 2:
        owner, name = parts
        if _SAFE_SEGMENT.fullmatch(owner) and _SAFE_SEGMENT.fullmatch(name):
            return [f"{owner}__{name}.md", f"{name}.md"]
        return []
    return []


def _load_project_policy(policies_dir: Path, repo: str) -> Optional[str]:
    candidates = _project_policy_candidates(repo)
    if not candidates:
        return None
    try:
        if policies_dir.is_symlink() or not policies_dir.is_dir():
            return None
    except OSError:
        return None
    for filename in candidates:
        text = _read_safe_text(policies_dir / filename, MAX_PROJECT_POLICY_BYTES)
        if text:
            return text
    return None


def list_project_policies(path: Optional[Union[str, Path]] = None) -> List[str]:
    """List valid non-symlink project policy names under policies/."""
    target = Path(path) if path is not None else policy_path()
    policies_dir = target.parent / "policies"
    try:
        if policies_dir.is_symlink() or not policies_dir.is_dir():
            return []
        names: List[str] = []
        for entry in sorted(policies_dir.iterdir(), key=lambda p: p.name):
            if entry.suffix != ".md" or entry.is_symlink():
                continue
            st = entry.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_PROJECT_POLICY_BYTES:
                continue
            stem = entry.stem
            repo_name = stem.replace("__", "/", 1) if "__" in stem else stem
            if _project_policy_candidates(repo_name):
                names.append(repo_name)
        return names
    except OSError:
        return []


def load_policy(path: Optional[Union[str, Path]] = None, *, repo: str = "") -> str:
    """Return user-edited policy text (plus optional per-project policy), else DEFAULT_POLICY."""
    target = Path(path) if path is not None else policy_path()
    base = _read_safe_text(target, MAX_POLICY_BYTES) or DEFAULT_POLICY
    repo_clean = (repo or "").strip()
    if repo_clean:
        project_text = _load_project_policy(target.parent / "policies", repo_clean)
        if project_text:
            return f"{base}\n【项目 {repo_clean} 规则】\n{project_text}"
    return base


def prompt_clause(path: Optional[Union[str, Path]] = None, *, repo: str = "") -> str:
    """Format the active local approval policy as a compact single-block prompt clause."""
    target = Path(path) if path is not None else policy_path()
    text = load_policy(target, repo=repo)
    return f"本机审批与回复策略（{target}）：\n{text}"


def _atomic_write_text(dest: Path, content: str, mode: int = 0o600) -> None:
    if dest.parent.is_symlink():
        raise ValueError("Unsafe policy directory")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest.is_symlink():
        raise ValueError("Refusing to write symlink")
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{time.time_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def get_policy_state(path: Optional[Union[str, Path]] = None, *, repo: str = "") -> Dict[str, Any]:
    """Return full editable policy state for the local web API."""
    target = Path(path) if path is not None else policy_path()
    policies_dir = target.parent / "policies"
    repo_clean = (repo or "").strip()
    project_policy = ""
    project_path = ""
    if repo_clean:
        candidates = _project_policy_candidates(repo_clean)
        if not candidates:
            raise ValueError("Invalid project name")
        project_policy = _load_project_policy(policies_dir, repo_clean) or ""
        project_path = str(policies_dir / candidates[0])
    global_policy = _read_safe_text(target, MAX_POLICY_BYTES) or DEFAULT_POLICY
    return {
        "global_policy": global_policy,
        "project_policy": project_policy,
        "repo": repo_clean,
        "projects": list_project_policies(target),
        "effective_prompt": prompt_clause(target, repo=repo_clean),
        "default_policy": DEFAULT_POLICY,
        "path": str(target),
        "project_path": project_path,
    }


def save_policy(content: str, *, path: Optional[Union[str, Path]] = None, repo: str = "") -> Dict[str, Any]:
    """Atomically save global or per-project natural-language policy."""
    if not isinstance(content, str):
        raise ValueError("Policy content must be a string")
    target = Path(path) if path is not None else policy_path()
    repo_clean = (repo or "").strip()
    text = content.strip()
    if repo_clean:
        candidates = _project_policy_candidates(repo_clean)
        if not candidates:
            raise ValueError("Invalid project name")
        policies_dir = target.parent / "policies"
        if policies_dir.is_symlink():
            raise ValueError("Unsafe policies directory")
        dest = policies_dir / candidates[0]
        if dest.is_symlink():
            raise ValueError("Refusing to write symlink")
        if not text:
            if dest.exists():
                dest.unlink()
        else:
            payload = text + "\n"
            if len(payload.encode("utf-8")) > MAX_PROJECT_POLICY_BYTES:
                raise ValueError(f"Project policy exceeds {MAX_PROJECT_POLICY_BYTES} bytes")
            _atomic_write_text(dest, payload)
    else:
        if target.is_symlink():
            raise ValueError("Refusing to write symlink")
        if not text:
            raise ValueError("Global policy cannot be empty")
        payload = text + "\n"
        if len(payload.encode("utf-8")) > MAX_POLICY_BYTES:
            raise ValueError(f"Global policy exceeds {MAX_POLICY_BYTES} bytes")
        _atomic_write_text(target, payload)
    return {"ok": True, **get_policy_state(target, repo=repo_clean)}


def reset_policy(*, path: Optional[Union[str, Path]] = None, repo: str = "") -> Dict[str, Any]:
    """Reset global policy to DEFAULT_POLICY or remove a per-project override."""
    target = Path(path) if path is not None else policy_path()
    repo_clean = (repo or "").strip()
    if repo_clean:
        candidates = _project_policy_candidates(repo_clean)
        if not candidates:
            raise ValueError("Invalid project name")
        policies_dir = target.parent / "policies"
        if policies_dir.is_symlink():
            raise ValueError("Unsafe policies directory")
        for filename in candidates:
            dest = policies_dir / filename
            if dest.is_symlink():
                raise ValueError("Refusing to modify symlink")
            if dest.exists():
                dest.unlink()
    else:
        if target.is_symlink():
            raise ValueError("Refusing to write symlink")
        _atomic_write_text(target, DEFAULT_POLICY + "\n")
    return {"ok": True, **get_policy_state(target, repo=repo_clean)}
