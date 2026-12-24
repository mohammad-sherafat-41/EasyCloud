"""Server-side credential reference resolution (never exposed to browser clients)."""
import os
import time
from typing import Any, Callable

from integration_platform.adapters.base import AdapterError


class CredentialResolver:
    """Resolves opaque credentialRef identifiers to server-side auth headers."""

    def __init__(self):
        self._profiles: dict[str, dict[str, Any]] = {}

    def register_profile(
        self,
        credential_ref: str,
        *,
        headers_factory: Callable[[], dict[str, str]],
        expires_at: int | None = None,
    ) -> None:
        self._profiles[credential_ref] = {
            "headers_factory": headers_factory,
            "expires_at": expires_at,
        }

    def resolve_headers(self, credential_ref: str | None) -> dict[str, str]:
        if not credential_ref:
            return {}

        if credential_ref in self._profiles:
            profile = self._profiles[credential_ref]
            expires_at = profile.get("expires_at")
            if expires_at is not None and int(time.time()) >= int(expires_at):
                raise AdapterError("UNAUTHORIZED", f"Credential '{credential_ref}' has expired")
            return dict(profile["headers_factory"]() or {})

        if credential_ref.startswith("env:"):
            var_name = credential_ref.split(":", 1)[1].strip()
            value = os.environ.get(var_name, "")
            if not value:
                raise AdapterError("UNAUTHORIZED", f"Credential reference '{credential_ref}' is not configured")
            return {"Authorization": f"Bearer {value}"}

        raise AdapterError("UNAUTHORIZED", f"Unknown credential reference '{credential_ref}'")
