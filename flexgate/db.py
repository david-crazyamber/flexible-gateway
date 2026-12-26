"""Central system database for Flexgate.

``flexgate.db`` lives next to the base config file and replaces the old
stats-only database and the loose YAML/JSON state files.  Config documents
(including provider/client API keys) are stored as AES-256-GCM encrypted
blobs; the master key lives in ``flexgate.key`` (0600, same directory) or in
``FLEXGATE_MASTER_KEY``.  The database and key file are runtime state and
must never be committed.
"""

from __future__ import annotations

import base64
import glob
import json
import os
import sqlite3
import time
from contextlib import contextmanager

DB_NAME = "flexgate.db"
KEY_NAME = "flexgate.key"
_ENVELOPE_PREFIX = "ENC1:"
_AAD = b"flexgate.db.v1"

FIRST_PROFILE_NAME = "default"
ACTIVE_PROFILE_KEY = "active_profile"
SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  blob TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS prefs (
  profile_id INTEGER NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (profile_id, key)
);
CREATE TABLE IF NOT EXISTS drafts (
  profile_id INTEGER NOT NULL,
  scope TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (profile_id, scope)
);
CREATE TABLE IF NOT EXISTS kv (
  namespace TEXT NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (namespace, key)
);
CREATE TABLE IF NOT EXISTS events (
  ts INTEGER NOT NULL,
  day TEXT NOT NULL,
  profile_id INTEGER NOT NULL,
  client_key TEXT NOT NULL DEFAULT '',
  pattern TEXT NOT NULL,
  model TEXT NOT NULL,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_profile_pattern_ts ON events(profile_id, pattern, ts);
"""
def split_config_path(config_path: str) -> tuple[str, str | None]:
    """Return (base_config_path, profile_name_or_None) for a config/profile path.

    A plain config path carries no profile name: callers resolve the active
    profile by id from the profiles table.
    """
    path = os.path.abspath(config_path)
    parent = os.path.dirname(path)
    if os.path.basename(parent) == "profiles" and path.endswith(".yaml"):
        base = os.path.join(os.path.dirname(parent), "config.yaml")
        return base, os.path.splitext(os.path.basename(path))[0]
    return path, None
def db_path(config_path: str) -> str:
    base, _profile = split_config_path(config_path)
    return os.path.join(os.path.dirname(base), DB_NAME)


def key_path(config_path: str) -> str:
    return os.path.join(os.path.dirname(db_path(config_path)), KEY_NAME)


def _parse_master_key(value: str) -> bytes:
    value = value.strip()
    try:
        raw = bytes.fromhex(value)
        if len(raw) == 32:
            return raw
    except ValueError:
        pass
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if len(raw) == 32:
            return raw
    except Exception:
        pass
    raise ValueError("FLEXGATE_MASTER_KEY must be 32 bytes (hex or base64)")


def master_key(config_path: str) -> bytes:
    env = os.environ.get("FLEXGATE_MASTER_KEY")
    if env:
        return _parse_master_key(env)
    path = key_path(config_path)
    try:
        with open(path, encoding="utf-8") as f:
            return _parse_master_key(f.read())
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = os.urandom(32)
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    tmp = f"{path}.tmp-{time.time_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(encoded + "\n")
    try:
        os.link(tmp, path)
    except FileExistsError:
        pass
    except OSError:
        try:
            os.replace(tmp, path)
        except OSError:
            pass
    try:
        os.remove(tmp)
    except OSError:
        pass
    with open(path, encoding="utf-8") as f:
        return _parse_master_key(f.read())


def encrypt_blob(data: bytes, key: bytes) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, data, _AAD)
    return _ENVELOPE_PREFIX + base64.b64encode(nonce + ct).decode("ascii")


def decrypt_blob(token: str, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not token.startswith(_ENVELOPE_PREFIX):
        raise ValueError("unsupported encrypted value format")
    try:
        raw = base64.b64decode(token[len(_ENVELOPE_PREFIX):], validate=True)
        nonce, ct = raw[:12], raw[12:]
        return AESGCM(key).decrypt(nonce, ct, _AAD)
    except Exception as exc:
        raise ValueError("cannot decrypt database value (wrong master key?)") from exc


def _open_file(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(profiles)").fetchall()]
        if cols and "id" not in cols:
            raise RuntimeError(
                "flexgate.db was written by an older flexgate (profiles keyed by "
                "name instead of id) and cannot be upgraded in place: export your "
                "profiles, then delete flexgate.db and flexgate.key next to the "
                "config path and import the profiles again."
            )
        conn.executescript(_SCHEMA)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.close()
        raise
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
    return conn
@contextmanager
def file_connection(path: str):
    """Open an arbitrary SQLite file; always closed on exit."""
    conn = _open_file(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def plain_connection(path: str):
    """Open an existing SQLite file as-is (no WAL/schema changes); always closed."""
    conn = sqlite3.connect(path, timeout=30)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def connection(config_path: str):
    """Open flexgate.db beside ``config_path``; always closed on exit."""
    with file_connection(db_path(config_path)) as conn:
        yield conn


def backup_db(source: str, dest: str) -> None:
    """Copy a live SQLite database via the backup API."""
    src = sqlite3.connect(source)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.chmod(dest, 0o600)


def _profile_id_by_name(conn: sqlite3.Connection, name: str) -> int | None:
    row = conn.execute("SELECT id FROM profiles WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None


def _active_name(conn: sqlite3.Connection) -> str | None:
    """Active profile name: the meta id if it still resolves, else the first profile."""
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (ACTIVE_PROFILE_KEY,)
    ).fetchone()
    if row is not None:
        try:
            pid = int(row[0])
        except (TypeError, ValueError):
            pid = None
        if pid is not None:
            hit = conn.execute(
                "SELECT name FROM profiles WHERE id = ?", (pid,)
            ).fetchone()
            if hit is not None:
                return hit[0]
    first = conn.execute("SELECT name FROM profiles ORDER BY id LIMIT 1").fetchone()
    return first[0] if first else None


def active_profile_name(base: str) -> str | None:
    with connection(base) as conn:
        return _active_name(conn)


def set_active_profile(base: str, name: str | None) -> None:
    """Point the active marker at ``name`` (stored by profile id, not by name)."""
    with connection(base) as conn:
        if name is None:
            conn.execute("DELETE FROM meta WHERE key = ?", (ACTIVE_PROFILE_KEY,))
        else:
            pid = _profile_id_by_name(conn, name)
            if pid is None:
                raise ValueError(f"profile {name!r} does not exist")
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (ACTIVE_PROFILE_KEY, str(pid)),
            )
        conn.commit()


def profile_id(config_path: str, name: str | None = None) -> int:
    """Id of the named profile (the active profile when name is empty); 0 if unknown."""
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        target = name or _active_name(conn)
        if not target:
            return 0
        row = conn.execute("SELECT id FROM profiles WHERE name = ?", (target,)).fetchone()
        return row[0] if row else 0


def load_raw(config_path: str, profile: str | None = None, *, create: bool = False) -> dict | None:
    base, inferred = split_config_path(config_path)
    name = profile or inferred
    with connection(base) as conn:
        if name is None:
            has_default = conn.execute(
                "SELECT 1 FROM profiles WHERE name = ?", (FIRST_PROFILE_NAME,)
            ).fetchone()
            if has_default is None and os.path.exists(base):
                name = FIRST_PROFILE_NAME
            else:
                name = _active_name(conn)
        if name is not None:
            row = conn.execute(
                "SELECT blob FROM profiles WHERE name = ?", (name,)
            ).fetchone()
            if row is not None:
                payload = decrypt_blob(row[0], master_key(base))
                raw = json.loads(payload.decode("utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"profile '{name}' is not a configuration mapping")
                return raw
    legacy = _legacy_path(base, name)
    if legacy and os.path.exists(legacy):
        import yaml

        with open(legacy, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
        if not isinstance(raw, dict):
            raise ValueError(f"Config file {legacy} must be a YAML mapping")
        save_raw(base, raw, name or FIRST_PROFILE_NAME)
        try:
            os.remove(legacy)
        except OSError:
            pass
        if name in (None, FIRST_PROFILE_NAME):
            directory = os.path.dirname(base)
            for pattern in ("config.yaml.backup-*", "config.yaml.bak-*"):
                for path in glob.glob(os.path.join(directory, pattern)):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        return raw
    return None


def exists(config_path: str, profile: str | None = None) -> bool:
    try:
        return load_raw(config_path, profile) is not None
    except Exception:
        return False


def _legacy_path(base: str, name: str | None) -> str | None:
    if name in (None, FIRST_PROFILE_NAME):
        return base
    return os.path.join(os.path.dirname(base), "profiles", f"{name}.yaml")


def save_raw(base: str, raw: dict, profile: str | None = None) -> str:
    base, inferred = split_config_path(base)
    name = profile or inferred
    key = master_key(base)
    payload = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = encrypt_blob(payload, key)
    with connection(base) as conn:
        if name is None:
            name = _active_name(conn) or FIRST_PROFILE_NAME
        conn.execute(
            "INSERT INTO profiles(name, blob, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET blob=excluded.blob, updated_at=excluded.updated_at",
            (name, blob, time.time_ns()),
        )
        conn.commit()
    return profile_virtual_path(base, name)


def rename_profile(base: str, old: str, new: str) -> str:
    """Rename a profile: one UPDATE, since every other row references its id."""
    with connection(base) as conn:
        row = conn.execute("SELECT id FROM profiles WHERE name = ?", (old,)).fetchone()
        if row is None:
            raise FileNotFoundError(f"profile {old!r} not found")
        if conn.execute("SELECT 1 FROM profiles WHERE name = ?", (new,)).fetchone():
            raise FileExistsError(f"profile {new!r} already exists")
        conn.execute(
            "UPDATE profiles SET name = ?, updated_at = ? WHERE id = ?",
            (new, time.time_ns(), row[0]),
        )
        conn.commit()
    return profile_virtual_path(base, new)


def adopt_profile_id(base: str, name: str, wanted: int) -> None:
    """Give a freshly imported profile the id it had in its export, if free."""
    if wanted <= 0:
        return
    with connection(base) as conn:
        if conn.execute("SELECT 1 FROM profiles WHERE id = ?", (wanted,)).fetchone():
            return
        conn.execute("UPDATE profiles SET id = ? WHERE name = ?", (wanted, name))
        conn.commit()


def delete_profile(base: str, name: str) -> None:
    with connection(base) as conn:
        row = conn.execute("SELECT id FROM profiles WHERE name = ?", (name,)).fetchone()
        if row is None:
            return
        pid = row[0]
        conn.execute("DELETE FROM profiles WHERE id = ?", (pid,))
        conn.execute("DELETE FROM prefs WHERE profile_id = ?", (pid,))
        conn.execute("DELETE FROM drafts WHERE profile_id = ?", (pid,))
        conn.execute("DELETE FROM events WHERE profile_id = ?", (pid,))
        active = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (ACTIVE_PROFILE_KEY,)
        ).fetchone()
        if active is not None and active[0] == str(pid):
            conn.execute("DELETE FROM meta WHERE key = ?", (ACTIVE_PROFILE_KEY,))
        conn.commit()


def profile_names(base: str) -> list[str]:
    _import_legacy_profiles(base)
    with connection(base) as conn:
        return sorted(r[0] for r in conn.execute("SELECT name FROM profiles").fetchall())


def profile_signature(base: str) -> tuple:
    """Cheap change detector for the stored profiles (ids, names, updated_at)."""
    _import_legacy_profiles(base)
    with connection(base) as conn:
        return tuple(
            conn.execute(
                "SELECT id, name, updated_at FROM profiles ORDER BY id"
            ).fetchall()
        )


def profile_virtual_path(base: str, name: str) -> str:
    base_abs = os.path.abspath(base)
    return os.path.join(os.path.dirname(base_abs), "profiles", f"{name}.yaml")


def _import_legacy_profiles(base: str) -> None:
    if os.path.exists(base) and not exists(base, FIRST_PROFILE_NAME):
        load_raw(base, FIRST_PROFILE_NAME)
    pdir = os.path.join(os.path.dirname(os.path.abspath(base)), "profiles")
    if os.path.isdir(pdir):
        for filename in sorted(os.listdir(pdir)):
            if not filename.endswith(".yaml"):
                continue
            name = filename[:-5]
            if not name or name == FIRST_PROFILE_NAME:
                continue
            if not exists(base, name):
                load_raw(base, name)
def get_meta(config_path: str, key: str) -> str | None:
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def set_meta(config_path: str, key: str, value: str | None) -> None:
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        if value is None:
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        conn.commit()


def get_pref(config_path: str, profile: str, key: str, default=None):
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        pid = _profile_id_by_name(conn, profile)
        if pid is None:
            return default
        row = conn.execute(
            "SELECT value FROM prefs WHERE profile_id = ? AND key = ?", (pid, key)
        ).fetchone()
        return json.loads(row[0]) if row else default


def set_pref(config_path: str, profile: str, key: str, value) -> None:
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        pid = _profile_id_by_name(conn, profile)
        if pid is None:
            return
        conn.execute(
            "INSERT INTO prefs(profile_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(profile_id, key) DO UPDATE SET value=excluded.value",
            (pid, key, json.dumps(value, ensure_ascii=False)),
        )
        conn.commit()


def get_draft(config_path: str, profile: str, scope: str):
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        pid = _profile_id_by_name(conn, profile)
        if pid is None:
            return None
        row = conn.execute(
            "SELECT value FROM drafts WHERE profile_id = ? AND scope = ?", (pid, scope)
        ).fetchone()
        return json.loads(row[0]) if row else None


def set_draft(config_path: str, profile: str, scope: str, value) -> None:
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        pid = _profile_id_by_name(conn, profile)
        if pid is None:
            return
        conn.execute(
            "INSERT INTO drafts(profile_id, scope, value) VALUES (?, ?, ?) "
            "ON CONFLICT(profile_id, scope) DO UPDATE SET value=excluded.value",
            (pid, scope, json.dumps(value, ensure_ascii=False)),
        )
        conn.commit()


def delete_draft(config_path: str, profile: str, scope: str) -> None:
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        pid = _profile_id_by_name(conn, profile)
        if pid is None:
            return
        if scope == "all":
            conn.execute("DELETE FROM drafts WHERE profile_id = ?", (pid,))
        else:
            conn.execute(
                "DELETE FROM drafts WHERE profile_id = ? AND scope = ?", (pid, scope)
            )
        conn.commit()
def get_kv(config_path: str, namespace: str, key: str, default=None):
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        row = conn.execute(
            "SELECT value FROM kv WHERE namespace = ? AND key = ?", (namespace, key)
        ).fetchone()
        return json.loads(row[0]) if row else default


def set_kv(config_path: str, namespace: str, key: str, value) -> None:
    base, _ = split_config_path(config_path)
    with connection(base) as conn:
        if value is None:
            conn.execute(
                "DELETE FROM kv WHERE namespace = ? AND key = ?", (namespace, key)
            )
        else:
            conn.execute(
                "INSERT INTO kv(namespace, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(namespace, key) DO UPDATE SET value=excluded.value",
                (namespace, key, json.dumps(value, ensure_ascii=False)),
            )
        conn.commit()


def db_mtime(config_path: str) -> float | None:
    path = db_path(config_path)
    values = []
    for candidate in (path, path + "-wal"):
        try:
            values.append(os.path.getmtime(candidate))
        except OSError:
            pass
    return max(values) if values else None
