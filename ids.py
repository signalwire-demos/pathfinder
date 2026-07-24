"""Job-ID hygiene for Pathfinder logs.

Pathfinder holds no PHI, so its handler traces log heard audio and decisions
verbatim (they ARE the debug value). The one exception is the job ID: a
dispatcher may encode a target or account reference into it, so logs carry a
short stable digest instead of the raw token, and inbound job IDs from the
query string are validated against a strict charset before use.
"""

from __future__ import annotations

import hashlib
import re

_JOB_ID_CHARSET = re.compile(r"[A-Za-z0-9_-]{1,64}")


def job_tag(value, label: str = "job") -> str:
    """Return a stable, log-safe tag for a job ID — never the raw value.

    Empty/None → '<label>:none'. Otherwise a 10-hex-char SHA-256 prefix, so
    one call's lines can be grepped together without exposing the token.
    """
    if not value:
        return f"{label}:none"
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:10]
    return f"{label}:{digest}"


def clean_job_id(raw) -> str:
    """Return a job ID from an untrusted query param, or '' if malformed.

    Accepts only a single token of letters, digits, underscore, and hyphen
    (1–64 chars); anything with path fragments, quotes, or whitespace is
    rejected outright rather than sanitized.
    """
    if not raw or not isinstance(raw, str):
        return ""
    m = _JOB_ID_CHARSET.fullmatch(raw.strip())
    return m.group(0) if m else ""
