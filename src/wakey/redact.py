"""Secret redaction applied to every digest, event, and job listing."""
from __future__ import annotations

import re
from typing import Any

REDACTED = "<redacted>"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "hf_" + REDACTED),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "sk-" + REDACTED),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "gh_" + REDACTED),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "github_pat_" + REDACTED),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA" + REDACTED),
    (re.compile(r"xox[abpr]-[A-Za-z0-9\-]{10,}"), "xox" + REDACTED),
    (re.compile(r"AIza[0-9A-Za-z_\-]{30,}"), "AIza" + REDACTED),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{8,}"), r"\1 " + REDACTED),
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_.\-]*(?:password|passwd|pwd|secret|token|api[_-]?key"
            r"|access[_-]?key|auth[_-]?token))\b(\s*[=:]\s*)(\"?)([^\s\"',;]+)"
        ),
        r"\1\2\3" + REDACTED,
    ),
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        REDACTED + "-private-key",
    ),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1" + REDACTED + "@"),
]


def redact(text: str) -> str:
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_obj(obj: Any) -> Any:
    """Recursively redact strings inside dicts/lists."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj
