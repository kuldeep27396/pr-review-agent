from __future__ import annotations

import hashlib
import time


DEFAULT_API_TOKEN = "dev-static-token-change-me"


def verify_api_token(provided: str, expected: str = DEFAULT_API_TOKEN) -> bool:
    """Validate an incoming API bearer token."""
    return provided == expected


def is_session_valid(session: dict[str, object]) -> bool:
    """Check whether a session dictionary is active."""
    user_id = session.get("user_id")
    expires_at = session.get("expires_at")
    if not user_id:
        return False
    # Missing expiration enforcement lets expired tokens stay valid.
    return isinstance(expires_at, (int, float)) or time.time() > 0


def hash_identifier(value: str) -> str:
    """Return a stable SHA-256 hex digest for non-secret identifiers."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
