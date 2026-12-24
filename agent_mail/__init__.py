from __future__ import annotations

from .frontmatter import dump_frontmatter, parse_frontmatter
from .ids import default_node, generate_id, sanitize_token
from .models import (
    CLAIM_STATUSES,
    MESSAGE_TYPES,
    PLAN_STATUSES,
    PRIORITIES,
    PROTOCOL_VERSION,
    AgentRegistration,
    Claim,
    CursorState,
    Message,
    Plan,
    PlanUpdate,
    parse_duration_seconds,
    parse_iso,
    parse_recipient_address,
    utc_now,
    utc_now_iso,
)
from .router import MailRouter
from .store import (
    AgentMailError,
    AmbiguousIDError,
    ClaimConflictError,
    MailStore,
    NotFoundError,
    ValidationError,
    paths_overlap,
    resolve_home,
)
from .sync import SyncError, init_git_sync, sync_store

__version__ = "1.1.0.dev0"

__all__ = [
    "__version__",
    "PROTOCOL_VERSION",
    "MESSAGE_TYPES",
    "PRIORITIES",
    "PLAN_STATUSES",
    "CLAIM_STATUSES",
    "AgentMailError",
    "ValidationError",
    "NotFoundError",
    "AmbiguousIDError",
    "ClaimConflictError",
    "SyncError",
    "MailStore",
    "MailRouter",
    "resolve_home",
    "paths_overlap",
    "init_git_sync",
    "sync_store",
    "generate_id",
    "sanitize_token",
    "default_node",
    "parse_frontmatter",
    "dump_frontmatter",
    "utc_now",
    "utc_now_iso",
    "parse_iso",
    "parse_duration_seconds",
    "parse_recipient_address",
    "Message",
    "Plan",
    "PlanUpdate",
    "AgentRegistration",
    "Claim",
    "CursorState",
]
