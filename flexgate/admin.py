"""Admin password authentication for the config UI/API.

The password is stored only as a salted scrypt hash in the system database
(``meta`` table).  A successful login issues a random bearer token kept in
memory by the running gateway.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from flexgate import db

HASH_KEY = "admin_password_hash"
_SALT_LEN = 16


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


def is_configured(config_path: str) -> bool:
    return db.get_meta(config_path, HASH_KEY) is not None


def set_password(config_path: str, password: str) -> None:
    salt = os.urandom(_SALT_LEN)
    stored = "scrypt${}${}".format(
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(_hash(password, salt)).decode("ascii"),
    )
    db.set_meta(config_path, HASH_KEY, stored)


def verify_password(config_path: str, password: str) -> bool:
    stored = db.get_meta(config_path, HASH_KEY)
    if not stored:
        return False
    try:
        algo, salt_b64, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
    except Exception:
        return False
    return hmac.compare_digest(_hash(password, salt), expected)


def new_token() -> str:
    return secrets.token_urlsafe(32)
