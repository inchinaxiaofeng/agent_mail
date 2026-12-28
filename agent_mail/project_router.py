"""Deterministic Initiative -> Antigravity Project router for AGY Agent Mail.

Maps `/Users/marinus/Lab/Initiatives/registry.json` initiatives to local
Antigravity projects under `~/.gemini/config/projects/*.json` via `folderUri`
matching `agy_project_dir`, and creates project-scoped conversations through
`ConversationService/CreateConversation`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REGISTRY_PATH = Path("/Users/marinus/Lab/Initiatives/registry.json")
DEFAULT_PROJECTS_DIR = Path.home() / ".gemini" / "config" / "projects"

# Sidecar project IDs must never be chosen as destination projects.
SIDECAR_PROJECT_IDS = frozenset({"ff3ba830-fdec-4157-abac-5a70de6f6fbc"})

# Generic directory/repo basenames that are too broad to uniquely identify a project.
_GENERIC_BASENAMES = frozenset(
    {
        "lab",
        "dev",
        "base",
        "note",
        "notes",
        "claude",
        "src",
        "docs",
        "doc",
        "code",
        "repo",
        "repos",
        "projects",
        "agyprojects",
        "codexprojects",
        "前沿探索部",
    }
)


def _norm_path(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("file://"):
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.netloc:
            return ""
        cleaned = urllib.parse.unquote(parsed.path or "")
        if not cleaned:
            return ""
    expanded = os.path.expanduser(cleaned)
    return os.path.normpath(expanded)


def _norm_repo_basename(raw: str) -> str:
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned:
        return ""
    name = Path(cleaned).name
    if name.lower().endswith(".git"):
        name = name[:-4]
    return name.strip().casefold()


def _is_path_within(candidate: str, prefix: str) -> bool:
    if not candidate or not prefix:
        return False
    c = os.path.normpath(candidate)
    p = os.path.normpath(prefix)
    if c == p:
        return True
    sep = os.sep
    if not p.endswith(sep):
        p += sep
    return c.startswith(p)


def _token_matches_text(token: str, haystack_cf: str) -> bool:
    tok = token.strip().casefold()
    if not tok or not haystack_cf:
        return False
    # For ASCII alphanumeric tokens, enforce word/identifier boundaries so
    # e.g. "bach" does not match "batch" or "fallback".
    if tok.isascii() and any(ch.isalnum() for ch in tok):
        pattern = r"(?<![a-z0-9_])" + re.escape(tok) + r"(?![a-z0-9_])"
        return bool(re.search(pattern, haystack_cf))
    return tok in haystack_cf


def _extract_project_folders(data: Dict[str, Any]) -> List[str]:
    folders: List[str] = []
    seen: Set[str] = set()

    def _add(uri: Any) -> None:
        if not isinstance(uri, str) or not uri.strip():
            return
        normed = _norm_path(uri)
        if normed and normed not in seen:
            seen.add(normed)
            folders.append(normed)

    _add(data.get("folderUri"))
    resources = (data.get("projectResources") or {}).get("resources")
    if isinstance(resources, list):
        for item in resources:
            if isinstance(item, dict):
                _add(item.get("folderUri"))
    return folders


def load_antigravity_projects(
    projects_dir: Optional[Path | str] = None,
) -> Dict[str, Dict[str, str]]:
    """Scan `~/.gemini/config/projects/*.json` and map normalized folder path -> project metadata.

    Sidecar projects (those carrying a truthy `sidecar` field or in
    `SIDECAR_PROJECT_IDS`) are skipped so they are never selected as targets.
    """
    root = Path(projects_dir).expanduser() if projects_dir is not None else DEFAULT_PROJECTS_DIR
    if not root.is_dir():
        return {}

    folder_map: Dict[str, Dict[str, str]] = {}
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("sidecar"):
            continue
        pid = str(data.get("id") or "").strip()
        if not pid or pid in SIDECAR_PROJECT_IDS:
            continue
        name = str(data.get("name") or "").strip() or pid
        for folder in _extract_project_folders(data):
            folder_map.setdefault(
                folder,
                {"project_id": pid, "project_name": name, "folder_path": folder},
            )
    return folder_map


@dataclass(frozen=True)
class InitiativeEntry:
    initiative_id: str
    initiative_name: str
    owner: str
    project_id: str  # empty string for codex-only guard entries
    project_name: str
    agy_project_dir: str
    canonical_workdir: str
    amail_plan_id: str
    repo_paths: Tuple[str, ...] = field(default_factory=tuple)
    repo_basenames: Tuple[str, ...] = field(default_factory=tuple)
    path_prefixes: Tuple[str, ...] = field(default_factory=tuple)
    relative_dir_tokens: Tuple[str, ...] = field(default_factory=tuple)
    keyword_tokens: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_codex_only(self) -> bool:
        return not self.project_id


@dataclass(frozen=True)
class ProjectIndex:
    targets: Tuple[InitiativeEntry, ...] = field(default_factory=tuple)
    codex_guards: Tuple[InitiativeEntry, ...] = field(default_factory=tuple)

    def mapping_table(self) -> List[Dict[str, str]]:
        return [
            {
                "initiative_id": t.initiative_id,
                "initiative_name": t.initiative_name,
                "owner": t.owner,
                "agy_project_dir": t.agy_project_dir,
                "project_id": t.project_id,
                "project_name": t.project_name,
            }
            for t in self.targets
        ]


def _build_entry(
    init: Dict[str, Any],
    *,
    lab_root: str,
    project_id: str,
    project_name: str,
    duplicate_repo_paths: Sequence[str],
) -> InitiativeEntry:
    init_id = str(init.get("id") or "").strip()
    init_name = str(init.get("name") or "").strip()
    owner = str(init.get("owner") or "").strip().lower()
    agy_dir = _norm_path(str(init.get("agy_project_dir") or ""))
    codex_dir = _norm_path(str(init.get("codex_project_dir") or ""))
    workdir = _norm_path(str(init.get("canonical_workdir") or ""))
    plan_id = str(init.get("amail_plan_id") or "").strip()

    repo_paths: List[str] = []
    seen_repos: Set[str] = set()

    def _add_repo_path(p: str) -> None:
        np = _norm_path(p)
        if np and np not in seen_repos:
            seen_repos.add(np)
            repo_paths.append(np)

    for repo in init.get("repos") or []:
        if isinstance(repo, dict) and repo.get("path"):
            _add_repo_path(str(repo["path"]))
    for dup in duplicate_repo_paths:
        _add_repo_path(dup)

    basenames: List[str] = []
    seen_bn: Set[str] = set()

    def _add_bn(raw: str) -> None:
        bn = _norm_repo_basename(raw)
        if bn and bn not in _GENERIC_BASENAMES and bn not in seen_bn:
            seen_bn.add(bn)
            basenames.append(bn)

    for rp in repo_paths:
        _add_bn(rp)
    if workdir:
        _add_bn(workdir)
    if agy_dir:
        _add_bn(agy_dir)
    if not project_id and codex_dir:
        _add_bn(codex_dir)

    prefixes: List[str] = []
    seen_pref: Set[str] = set()

    def _add_prefix(raw: str) -> None:
        np = _norm_path(raw)
        if np and np not in seen_pref:
            seen_pref.add(np)
            prefixes.append(np)

    for rp in repo_paths:
        _add_prefix(rp)
    for base_p in (workdir, agy_dir, codex_dir if not project_id else ""):
        if base_p:
            _add_prefix(base_p)
    for np_item in init.get("note_paths") or []:
        if isinstance(np_item, str) and np_item.strip():
            _add_prefix(np_item)

    rel_tokens: List[str] = []
    seen_rel: Set[str] = set()

    def _add_rel_dir(raw: str) -> None:
        cleaned = str(raw or "").strip().strip("/")
        if not cleaned:
            return
        if os.path.isabs(cleaned) or cleaned.startswith("~"):
            np = _norm_path(cleaned)
            _add_prefix(np)
            bn = _norm_repo_basename(np)
            if bn and bn not in _GENERIC_BASENAMES and bn not in seen_rel:
                seen_rel.add(bn)
                rel_tokens.append(bn)
        else:
            if lab_root:
                _add_prefix(os.path.join(lab_root, cleaned))
            low = cleaned.casefold()
            if low not in _GENERIC_BASENAMES and low not in seen_rel:
                seen_rel.add(low)
                rel_tokens.append(low)

    for d in init.get("lab_dirs") or []:
        if isinstance(d, str):
            _add_rel_dir(d)
    for d in init.get("artifact_dirs") or []:
        if isinstance(d, str):
            _add_rel_dir(d)

    # Keyword tokens for Tier 4: initiative id, initiative name, specific dir tokens,
    # and repo basenames (excluding generic terms).
    kw_tokens: List[str] = []
    seen_kw: Set[str] = set()

    def _add_kw(raw: str, *, min_len: int = 2) -> None:
        cleaned = str(raw or "").strip().casefold()
        if len(cleaned) < min_len or cleaned in _GENERIC_BASENAMES or cleaned in seen_kw:
            return
        seen_kw.add(cleaned)
        kw_tokens.append(cleaned)

    _add_kw(init_id, min_len=3)
    # Split names like "Island / Glass Island" or "InfiniLM / GrooveMind" on "/"
    for part in init_name.split("/"):
        _add_kw(part, min_len=2)
    for tok in rel_tokens:
        if len(tok) >= 5:
            _add_kw(tok, min_len=5)
    for rp in repo_paths:
        bn = _norm_repo_basename(rp)
        if len(bn) >= 4:
            _add_kw(bn, min_len=4)

    return InitiativeEntry(
        initiative_id=init_id,
        initiative_name=init_name,
        owner=owner,
        project_id=project_id,
        project_name=project_name,
        agy_project_dir=agy_dir,
        canonical_workdir=workdir,
        amail_plan_id=plan_id,
        repo_paths=tuple(repo_paths),
        repo_basenames=tuple(basenames),
        path_prefixes=tuple(prefixes),
        relative_dir_tokens=tuple(rel_tokens),
        keyword_tokens=tuple(kw_tokens),
    )


def load_project_index(
    registry_path: Optional[Path | str] = None,
    projects_dir: Optional[Path | str] = None,
) -> ProjectIndex:
    """Load `registry.json` and join with `~/.gemini/config/projects/*.json`."""
    reg_path = Path(registry_path).expanduser() if registry_path is not None else DEFAULT_REGISTRY_PATH
    if not reg_path.is_file():
        return ProjectIndex()
    try:
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ProjectIndex()
    if not isinstance(reg, dict):
        return ProjectIndex()

    lab_root = _norm_path(str(reg.get("lab_root") or "/Users/marinus/Lab"))
    projects_by_folder = load_antigravity_projects(projects_dir)

    dup_by_id: Dict[str, List[str]] = {}
    for dup in reg.get("dev_duplicates") or []:
        if isinstance(dup, dict) and dup.get("canonical_id") and dup.get("path"):
            dup_by_id.setdefault(str(dup["canonical_id"]).strip(), []).append(str(dup["path"]))

    targets: List[InitiativeEntry] = []
    codex_guards: List[InitiativeEntry] = []

    for init in reg.get("initiatives") or []:
        if not isinstance(init, dict):
            continue
        init_id = str(init.get("id") or "").strip()
        owner = str(init.get("owner") or "").strip().lower()
        agy_dir = _norm_path(str(init.get("agy_project_dir") or ""))

        if owner == "codex" and not agy_dir:
            codex_guards.append(
                _build_entry(
                    init,
                    lab_root=lab_root,
                    project_id="",
                    project_name="",
                    duplicate_repo_paths=dup_by_id.get(init_id, ()),
                )
            )
            continue

        if not agy_dir:
            continue

        proj = projects_by_folder.get(agy_dir)
        if not proj:
            continue

        targets.append(
            _build_entry(
                init,
                lab_root=lab_root,
                project_id=proj["project_id"],
                project_name=proj["project_name"],
                duplicate_repo_paths=dup_by_id.get(init_id, ()),
            )
        )

    return ProjectIndex(targets=tuple(targets), codex_guards=tuple(codex_guards))


def _match_repo(
    msg_repo: str,
    entries: Sequence[InitiativeEntry],
) -> Tuple[List[InitiativeEntry], str]:
    cleaned = str(msg_repo or "").strip()
    if not cleaned:
        return [], ""

    # 2a. Exact/prefix path match when msg_repo looks like an absolute or ~ path
    if os.path.isabs(cleaned) or cleaned.startswith("~") or cleaned.startswith("file://"):
        norm_repo = _norm_path(cleaned)
        path_hits: List[InitiativeEntry] = []
        for entry in entries:
            candidates = list(entry.repo_paths)
            if entry.canonical_workdir:
                candidates.append(entry.canonical_workdir)
            if entry.agy_project_dir:
                candidates.append(entry.agy_project_dir)
            if any(
                norm_repo == cand or _is_path_within(norm_repo, cand)
                for cand in candidates
                if cand
            ):
                path_hits.append(entry)
        if path_hits:
            return path_hits, "repo_path"

    # 2b. Basename match
    bn = _norm_repo_basename(cleaned)
    if bn and bn not in _GENERIC_BASENAMES:
        bn_hits = [e for e in entries if bn in e.repo_basenames]
        if bn_hits:
            return bn_hits, "repo_name"

    return [], ""


def _match_touched_files(
    touched_files: Sequence[Any],
    entries: Sequence[InitiativeEntry],
) -> List[InitiativeEntry]:
    if not touched_files:
        return []
    matched_ids: Set[str] = set()
    hits: List[InitiativeEntry] = []
    for raw_fp in touched_files:
        fp = str(raw_fp or "").strip()
        if not fp:
            continue
        is_abs = os.path.isabs(fp) or fp.startswith("~") or fp.startswith("file://")
        norm_fp = _norm_path(fp) if is_abs else fp.lstrip("./")
        parts_cf = {p.casefold() for p in Path(norm_fp).parts if p and p not in ("/", ".")}

        for entry in entries:
            if entry.initiative_id in matched_ids:
                continue
            hit = False
            if is_abs:
                hit = any(_is_path_within(norm_fp, pref) for pref in entry.path_prefixes)
            if not hit and entry.relative_dir_tokens:
                hit = any(tok in parts_cf for tok in entry.relative_dir_tokens)
            if hit:
                matched_ids.add(entry.initiative_id)
                hits.append(entry)
    return hits


def _match_keywords(
    msg: Dict[str, Any],
    entries: Sequence[InitiativeEntry],
) -> List[InitiativeEntry]:
    haystack = " ".join(
        str(msg.get(k) or "") for k in ("subject", "body_preview", "body")
    ).casefold()
    if not haystack.strip():
        return []
    hits: List[InitiativeEntry] = []
    for entry in entries:
        if any(_token_matches_text(tok, haystack) for tok in entry.keyword_tokens):
            hits.append(entry)
    return hits


def _to_result(entry: InitiativeEntry, reason: str) -> Dict[str, str]:
    return {
        "project_id": entry.project_id,
        "project_name": entry.project_name,
        "initiative_id": entry.initiative_id,
        "initiative_name": entry.initiative_name,
        "agy_project_dir": entry.agy_project_dir,
        "reason": reason,
    }


def resolve_project(
    msg: Dict[str, Any],
    index: Optional[ProjectIndex] = None,
    *,
    registry_path: Optional[Path | str] = None,
    projects_dir: Optional[Path | str] = None,
) -> Optional[Dict[str, str]]:
    """Resolve an Agent Mail message to a unique Antigravity Project, or `None`.

    Deterministic priority:
    1. Exact `plan_id` match against `initiative.amail_plan_id` (disambiguated by
       tiers 2-4 if multiple initiatives share the same plan_id).
    2. `repo` path or basename match against `repos[].path`, `canonical_workdir`,
       or `agy_project_dir`.
    3. `touched_files` path prefix or relative directory token match.
    4. Unique `subject`/`body` keyword hit on initiative id, name, or specific
       repo/dir tokens.

    Returns `None` for codex-only initiatives, ambiguous multi-project matches,
    or unrelated messages so callers fall back safely to the default router.
    """
    idx = (
        index
        if index is not None
        else load_project_index(registry_path=registry_path, projects_dir=projects_dir)
    )
    if not idx.targets:
        return None

    all_entries: Tuple[InitiativeEntry, ...] = idx.targets + idx.codex_guards

    # Tier 1: plan_id
    plan_id = str(msg.get("plan_id") or "").strip().casefold()
    if plan_id:
        plan_hits = [e for e in all_entries if e.amail_plan_id.casefold() == plan_id]
        if len(plan_hits) == 1:
            hit = plan_hits[0]
            return None if hit.is_codex_only else _to_result(hit, "plan_id")
        if len(plan_hits) > 1:
            # Disambiguate strictly within the shared-plan candidates
            sub_repo, sub_reason = _match_repo(str(msg.get("repo") or ""), plan_hits)
            if len(sub_repo) == 1:
                hit = sub_repo[0]
                return None if hit.is_codex_only else _to_result(hit, f"plan_id+{sub_reason}")
            if len(sub_repo) > 1:
                return None

            sub_tf = _match_touched_files(msg.get("touched_files") or (), plan_hits)
            if len(sub_tf) == 1:
                hit = sub_tf[0]
                return None if hit.is_codex_only else _to_result(hit, "plan_id+touched_files")
            if len(sub_tf) > 1:
                return None

            sub_kw = _match_keywords(msg, plan_hits)
            if len(sub_kw) == 1:
                hit = sub_kw[0]
                return None if hit.is_codex_only else _to_result(hit, "plan_id+keyword")
            return None

    # Tier 2: repo
    repo_hits, repo_reason = _match_repo(str(msg.get("repo") or ""), all_entries)
    if repo_hits:
        if any(e.is_codex_only for e in repo_hits):
            return None
        if len(repo_hits) == 1:
            return _to_result(repo_hits[0], repo_reason)
        return None

    # Tier 3: touched_files
    tf_hits = _match_touched_files(msg.get("touched_files") or (), all_entries)
    if tf_hits:
        if any(e.is_codex_only for e in tf_hits):
            return None
        if len(tf_hits) == 1:
            return _to_result(tf_hits[0], "touched_files")
        return None

    # Tier 4: subject / body unique keyword hit
    kw_hits = _match_keywords(msg, all_entries)
    if kw_hits:
        if any(e.is_codex_only for e in kw_hits):
            return None
        if len(kw_hits) == 1:
            return _to_result(kw_hits[0], "keyword")
        return None

    return None


def build_create_conversation_payload(
    project_id: str,
    prompt: str,
    *,
    title: str = "",
    model: str = "",
    tags: Sequence[str] = ("agent-mail", "autopilot"),
) -> Dict[str, Any]:
    """Build the JSON request body for `ConversationService/CreateConversation`."""
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id must be non-empty")
    if pid in SIDECAR_PROJECT_IDS:
        raise ValueError(f"Refusing to create conversation in sidecar project {pid}")

    payload: Dict[str, Any] = {
        "projectId": pid,
        "prompt": [{"text": str(prompt)}],
    }
    clean_title = str(title or "").strip()
    if clean_title:
        payload["title"] = clean_title
    clean_tags = [str(t).strip() for t in tags if str(t).strip()]
    if clean_tags:
        payload["tags"] = clean_tags
    clean_model = str(model or "").strip()
    if clean_model:
        payload["model"] = clean_model
    return payload


def _resolve_ls_credentials(
    *,
    ls_address: Optional[str] = None,
    csrf_token: Optional[str] = None,
    discover_hubs: bool = True,
) -> Tuple[str, str]:
    addr = (
        ls_address
        if ls_address is not None
        else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    ).strip()
    token = (
        csrf_token
        if csrf_token is not None
        else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
    ).strip()
    if addr and token:
        return addr, token
    if discover_hubs:
        try:
            from . import agy_desktop

            hubs = list(agy_desktop._hubs())
            if len(hubs) == 1:
                return (
                    str(hubs[0].get("ANTIGRAVITY_LS_ADDRESS") or "").strip(),
                    str(hubs[0].get("ANTIGRAVITY_CSRF_TOKEN") or "").strip(),
                )
        except Exception:
            pass
    return "", ""


def create_conversation_in_project(
    project_id: str,
    prompt: str,
    *,
    title: str = "",
    model: str = "",
    tags: Sequence[str] = ("agent-mail", "autopilot"),
    ls_address: Optional[str] = None,
    csrf_token: Optional[str] = None,
    timeout_seconds: float = 15.0,
    discover_hubs: bool = True,
) -> Dict[str, Any]:
    """Create a new Antigravity conversation directly inside `project_id`."""
    try:
        payload = build_create_conversation_payload(
            project_id, prompt, title=title, model=model, tags=tags
        )
    except ValueError as exc:
        return {
            "ok": False,
            "returncode": 1,
            "status": "invalid",
            "conversation_id": "",
            "project_id": str(project_id or ""),
            "error": str(exc),
        }

    addr, token = _resolve_ls_credentials(
        ls_address=ls_address, csrf_token=csrf_token, discover_hubs=discover_hubs
    )
    if not addr or not token:
        return {
            "ok": False,
            "returncode": 1,
            "status": "unconfigured",
            "conversation_id": "",
            "project_id": payload["projectId"],
            "error": "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN unavailable",
        }

    base = addr if addr.startswith(("http://", "https://")) else f"http://{addr}"
    url = f"{base.rstrip('/')}/product.v1.ConversationService/CreateConversation"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return {
            "ok": False,
            "returncode": 1,
            "status": "http_error",
            "conversation_id": "",
            "project_id": payload["projectId"],
            "error": f"HTTP {exc.code}: {err_body[:200]}".strip(": "),
        }
    except Exception as exc:
        return {
            "ok": False,
            "returncode": 1,
            "status": "error",
            "conversation_id": "",
            "project_id": payload["projectId"],
            "error": str(exc),
        }

    conv = (
        data.get("conversation")
        if isinstance(data, dict) and isinstance(data.get("conversation"), dict)
        else data
    )
    conv_id = str(conv.get("id") or "").strip() if isinstance(conv, dict) else ""
    if not conv_id:
        return {
            "ok": False,
            "returncode": 1,
            "status": "error",
            "conversation_id": "",
            "project_id": payload["projectId"],
            "error": "CreateConversation returned no conversation.id",
        }
    return {
        "ok": True,
        "returncode": 0,
        "status": "created",
        "conversation_id": conv_id,
        "project_id": payload["projectId"],
        "error": "",
    }
