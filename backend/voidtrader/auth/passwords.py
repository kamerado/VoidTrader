"""Password hashing with scrypt (Python's standard library, no extra dependency).

Stored as ``scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>`` so the cost can be raised later
without breaking existing hashes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

N, R, P = 2**15, 8, 1
_DKLEN = 32
_MAXMEM = 64 * 1024 * 1024
UNUSABLE = "!"

MIN_LENGTH = 10
MAX_LENGTH = 256
#: A few of the most common passwords, refused outright.
_COMMON = {
    "password12",
    "password123",
    "1234567890",
    "qwertyuiop",
    "letmein123",
    "iloveyou12",
    "administrator",
    "changeme123",
    "welcome123",
    "voidtrader",
    "voidtrader1",
}


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=_DKLEN, maxmem=_MAXMEM)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        want = base64.b64decode(dk)
        got = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(want),
            maxmem=_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


_DUMMY = hash_password(os.urandom(8).hex())


def burn_time() -> None:
    """Spend as long as a real check, so unknown usernames can't be told apart by timing."""
    verify_password("x", _DUMMY)


def password_problem(password: str, username: str | None = None) -> str | None:
    """Why a new password isn't acceptable (None: it is)."""
    if len(password) < MIN_LENGTH:
        return f"use at least {MIN_LENGTH} characters"
    if len(password) > MAX_LENGTH:
        return f"use at most {MAX_LENGTH} characters"
    low = password.lower()
    if low in _COMMON or len(set(password)) < 4:
        return "that password is too easy to guess"
    if username and username.lower() in low:
        return "the password must not contain your username"
    return None
