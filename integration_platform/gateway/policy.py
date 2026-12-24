"""Authorization, project-scope, destructive-approval, and rate-limit policies."""
import threading
import time
from collections import deque
from typing import Any

from integration_platform.adapters.base import AdapterError

ROLE_OPERATIONS = {
    "viewer": {"read"},
    "operator": {"read", "write"},
    "admin": {"read", "write", "destructive"},
}


class PolicyError(AdapterError):
    """Raised when an operation is denied by RBAC, tenant scope, or rate limit."""


def authorize_capability(
    actor: dict[str, Any] | None,
    capability: dict[str, Any],
    *,
    project_id: str | None = None,
    approval_granted: bool = False,
) -> None:
    if not actor or not actor.get("username") and not actor.get("id"):
        raise PolicyError("UNAUTHORIZED", "Authenticated actor is required")

    role = str(actor.get("role", "viewer")).lower()
    allowed_ops = ROLE_OPERATIONS.get(role, set())
    op_class = str(capability.get("operation", "read")).lower()

    if op_class not in allowed_ops:
        raise PolicyError(
            "FORBIDDEN",
            f"Role '{role}' is not permitted to invoke '{op_class}' capability '{capability.get('id')}'",
        )

    explicit_perms = actor.get("permissions")
    required_perm = capability.get("permission")
    if explicit_perms is not None and required_perm and role != "admin":
        if required_perm not in set(explicit_perms):
            raise PolicyError(
                "FORBIDDEN",
                f"Actor lacks required capability permission '{required_perm}'",
            )

    allowed_projects = actor.get("project_ids")
    if project_id and allowed_projects is not None and role != "admin":
        if project_id not in set(allowed_projects):
            raise PolicyError(
                "FORBIDDEN",
                f"Actor does not have access to project '{project_id}'",
            )

    if op_class == "destructive" and not approval_granted:
        raise PolicyError(
            "FORBIDDEN",
            f"Destructive capability '{capability.get('id')}' requires explicit policy approval",
        )


class SlidingWindowRateLimiter:
    """Thread-safe per-(actor, tool_id) sliding-window rate limiter."""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, actor_id: str, tool_id: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        key = (str(actor_id), str(tool_id))
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                raise PolicyError(
                    "RATE_LIMITED",
                    f"Rate limit exceeded for tool '{tool_id}'",
                    retryable=True,
                )
            q.append(now)
