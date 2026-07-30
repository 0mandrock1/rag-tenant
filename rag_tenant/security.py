"""API key generation and hashing.

Keys look like `rt_<8 char prefix>_<43 char secret>`. The prefix is stored in
clear so an operator can tell two keys apart in a list; the whole string is
hashed with SHA-256 and only the digest is stored.

SHA-256 rather than bcrypt/argon2 is a considered choice, not a shortcut. Those
are for secrets a human chose, where the search space is small enough that the
work factor is what stands between an attacker and the plaintext. This secret
is 32 bytes from `secrets.token_urlsafe`; there is nothing to grind. Adding a
slow KDF would put tens of milliseconds on the front of every request and buy
nothing.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

KEY_NAMESPACE = "rt"
_PREFIX_BYTES = 6
_SECRET_BYTES = 32


def generate_api_key() -> tuple[str, str, str]:
    """Return `(full_key, key_prefix, key_hash)`.

    The full key is returned exactly once, at provisioning time. It is never
    stored and cannot be recovered.
    """
    prefix = secrets.token_urlsafe(_PREFIX_BYTES)[:8]
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    full = f"{KEY_NAMESPACE}_{prefix}_{secret}"
    return full, prefix, hash_api_key(full)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a, b)


def parse_bearer(header_value: str | None) -> str | None:
    """Extract the credential from an `Authorization: Bearer <key>` header."""
    if not header_value:
        return None
    parts = header_value.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    credential = parts[1].strip()
    return credential or None
