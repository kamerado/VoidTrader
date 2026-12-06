"""Generating and checking secrets. Secrets are long random strings, so a plain SHA-256
is enough to store them (no password-style slow hashing needed)."""

from __future__ import annotations

import hashlib
import hmac
import secrets

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def matches(secret: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_secret(secret), stored_hash)


def new_key_pair() -> tuple[str, str]:
    """(key id, secret): "VK" + 18 characters, like Alpaca's "PK…" ids; a 40-character secret."""
    key_id = "VK" + "".join(secrets.choice(_ALPHABET) for _ in range(18))
    return key_id, secrets.token_urlsafe(30)[:40]


def new_token() -> str:
    """Webhook URL token: 32 URL-safe characters."""
    return secrets.token_urlsafe(24)
