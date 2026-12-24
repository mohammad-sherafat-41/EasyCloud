"""Secret redaction utilities for logs, audit records, and diagnostic responses."""
import re
from typing import Any

REDACTED = "[REDACTED]"

SENSITIVE_KEY_PATTERNS = re.compile(
    r"(authorization|cookie|set-cookie|password|passwd|secret|token|api[-_]?key|private[-_]?key|credential|bearer|client[-_]?secret)",
    re.IGNORECASE,
)

PEM_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)

BEARER_PATTERN = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}")


def _redact_string(value: str) -> str:
    value = PEM_PATTERN.sub(REDACTED, value)
    value = BEARER_PATTERN.sub(lambda m: f"{m.group(1)} {REDACTED}", value)
    return value


def redact_secrets(data: Any, sensitive_paths: set[str] | list[str] | tuple[str, ...] | None = None, _prefix: str = "") -> Any:
    """Recursively redact sensitive keys, headers, tokens, private keys, and configured JSON paths."""
    paths = set(sensitive_paths or ())

    if isinstance(data, dict):
        result = {}
        for k, v in data.items():
            key_str = str(k)
            current_path = f"{_prefix}.{key_str}" if _prefix else key_str
            if current_path in paths or SENSITIVE_KEY_PATTERNS.search(key_str):
                result[k] = REDACTED
            else:
                result[k] = redact_secrets(v, paths, current_path)
        return result

    if isinstance(data, list):
        return [redact_secrets(item, paths, f"{_prefix}[]") for item in data]

    if isinstance(data, tuple):
        return tuple(redact_secrets(item, paths, f"{_prefix}[]") for item in data)

    if isinstance(data, str):
        return _redact_string(data)

    return data
