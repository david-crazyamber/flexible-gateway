"""Named profiles: alternate provider/route sets next to the main config.

``default`` is the virtual profile that maps to the main ``config.yaml``
(itself, so edits there stay live); named profiles are real YAML files in a
``profiles/`` directory beside the base config, so config/stats/db/drafts all
stay in one place.  ``active`` is a marker file with the active name — the
running gateway re-reads it on the config watcher tick (hot switch) and
``flexgate run`` resolves it at startup (switch survives restarts).

Exported profiles are a single binary ``.flexgate-profile`` file:
``FGPROF1`` + scrypt salt(16) + AES-GCM nonce(12) + ciphertext of the
profile's YAML.  Import accepts that format (password required) or plain
YAML as-is.
"""

from __future__ import annotations

import os
import re
import time

DEFAULT = "default"
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

MAGIC = b"FGPROF1"
_SALT_LEN = 16
_NONCE_LEN = 12
_SCRYPT_N = 2 ** 15


def validate_name(name: str) -> str:
    """Raise ValueError for an unusable profile name; return it otherwise."""
    if not name or not _NAME_RE.match(name):
        raise ValueError(
            f"invalid profile name {name!r} (1-32 letters/digits/_/-, no 'default')"
        )
    if name.lower() == DEFAULT:
        raise ValueError("'default' is the built-in profile name; pick another")
    return name


def profiles_dir(base_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(base_path)), "profiles")


def profile_path(base_path: str, name: str) -> str:
    return os.path.join(profiles_dir(base_path), f"{validate_name(name)}.yaml")


def active_profile(base_path: str) -> str | None:
    from flexgate import db

    name = db.get_meta(base_path, "active_profile")
    marker = os.path.join(profiles_dir(base_path), "active")
    migrated = False
    if not name:
        try:
            with open(marker, encoding="utf-8") as f:
                name = f.read().strip()
                migrated = bool(name)
        except FileNotFoundError:
            name = None
    if name and name != DEFAULT and db.load_raw(base_path, name) is not None:
        if migrated:
            db.set_meta(base_path, "active_profile", name)
        try:
            os.remove(marker)
        except OSError:
            pass
        return name
    return None


def set_active(base_path: str, name: str | None) -> None:
    """Persist the active profile: None/'default' → main config, else named."""
    from flexgate import db

    if name and name != DEFAULT:
        validate_name(name)
        db.set_meta(base_path, "active_profile", name)
    else:
        db.set_meta(base_path, "active_profile", None)
    try:
        os.remove(os.path.join(profiles_dir(base_path), "active"))
    except FileNotFoundError:
        pass


def effective_config_path(base_path: str) -> tuple[str, str]:
    """(path to load, profile name) for the current active profile."""
    name = active_profile(base_path)
    if name:
        return profile_path(base_path, name), name
    return base_path, DEFAULT


def save_profile(base_path: str, name: str, raw: dict) -> str:
    """Store a profile (full config dict) in the encrypted system database.

    ``name`` is a named profile or the built-in ``default`` profile; creating a
    *new* profile called ``default`` stays rejected by the ``validate_name``
    callers (``flexgate config_ui.profiles_new``).
    """
    from flexgate import db

    if name != DEFAULT:
        validate_name(name)
    raw["config_version"] = _current_config_version()
    return db.save_raw(base_path, raw, name)


def read_profile(base_path: str, name: str) -> dict:
    from flexgate import db

    raw = db.load_raw(base_path, name)
    if raw is None:
        raise FileNotFoundError(f"profile '{name}' not found")
    return raw


def list_profiles(base_path: str) -> list[str]:
    from flexgate import db

    return db.profile_names(base_path)


def _current_config_version() -> int:
    from flexgate.migrate import CURRENT_CONFIG_VERSION

    return CURRENT_CONFIG_VERSION


def encrypt_profile(raw: dict, password: str) -> bytes:
    """YAML-dump the profile dict and seal it with scrypt + AES-GCM."""
    import os as _os
    import yaml

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    payload = yaml.safe_dump(raw, allow_unicode=True).encode("utf-8")
    salt = _os.urandom(_SALT_LEN)
    nonce = _os.urandom(_NONCE_LEN)
    key = _derive_key(password, salt)
    ct = AESGCM(key).encrypt(nonce, payload, MAGIC)
    return MAGIC + salt + nonce + ct


def decrypt_profile(data: bytes, password: str) -> dict:
    """Open an exported file: encrypted (magic header) or plain YAML.

    Raises ValueError on bad input or a wrong password.
    """
    import yaml

    if data.startswith(MAGIC):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        if len(data) < len(MAGIC) + _SALT_LEN + _NONCE_LEN + 16:
            raise ValueError("truncated export file")
        salt = data[len(MAGIC):len(MAGIC) + _SALT_LEN]
        nonce = data[len(MAGIC) + _SALT_LEN:len(MAGIC) + _SALT_LEN + _NONCE_LEN]
        ct = data[len(MAGIC) + _SALT_LEN + _NONCE_LEN:]
        try:
            payload = AESGCM(_derive_key(password, salt)).decrypt(nonce, ct, MAGIC)
        except Exception as exc:
            raise ValueError("wrong password or corrupt export file") from exc
        data = payload
    try:
        raw = yaml.safe_load(data)
    except Exception as exc:
        raise ValueError(f"not a readable YAML profile: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("profile file must be a YAML mapping")
    return raw


def _derive_key(password: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(length=32, salt=salt, n=_SCRYPT_N, r=8, p=1).derive(
        password.encode("utf-8")
    )
