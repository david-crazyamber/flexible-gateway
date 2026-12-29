"""Stable references: profiles by id, API-key pointers by fingerprint, stats by id."""

import os
import sqlite3
import tempfile
import unittest

from flexgate import config_ui, db
from flexgate.config import parse_config_raw
from flexgate.profile import (
    active_profile,
    list_profiles,
    read_profile,
    rename_profile,
    save_profile,
    set_active,
    validate_name,
)


def _raw(provider: str = "p1", keys=("k1", "k2"), active_key=None) -> dict:
    return {
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            provider: {
                "base_url": f"https://{provider}.example/anthropic",
                "api_keys": list(keys),
                "available_models": ["m1"],
            }
        },
        "routes": [
            {
                "pattern": ".*",
                "provider": provider,
                "model": "m1",
                **({"active_key": active_key} if active_key is not None else {}),
            }
        ],
    }


class ProfileIdentityTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.dir.name, "config.yaml")

    def tearDown(self):
        self.dir.cleanup()

    def test_rename_keeps_every_attached_row(self):
        save_profile(self.base, "default", _raw())
        save_profile(self.base, "work", _raw())
        set_active(self.base, "work")
        db.set_pref(self.base, "work", "ui", {"tab": 1})
        db.set_draft(self.base, "work", "providers", {"p": {}})
        with db.connection(self.base) as conn:
            pid = conn.execute(
                "SELECT id FROM profiles WHERE name = 'work'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO events (ts, day, profile_id, client_key, pattern, "
                "model, input_tokens, output_tokens) VALUES (1, '2024-01-01', ?, "
                "'fp', '^x', 'm1', 1, 1)",
                (pid,),
            )
            conn.commit()

        rename_profile(self.base, "work", "office")

        self.assertIn("office", list_profiles(self.base))
        self.assertNotIn("work", list_profiles(self.base))
        self.assertEqual(active_profile(self.base), "office")
        self.assertEqual(read_profile(self.base, "office")["providers"].keys(), {"p1"})
        self.assertEqual(db.get_pref(self.base, "office", "ui"), {"tab": 1})
        self.assertEqual(db.get_draft(self.base, "office", "providers"), {"p": {}})
        with db.connection(self.base) as conn:
            rows = conn.execute(
                "SELECT p.name FROM events e JOIN profiles p ON p.id = e.profile_id"
            ).fetchall()
        self.assertEqual(rows, [("office",)])

    def test_rename_rejects_bad_or_taken_names(self):
        save_profile(self.base, "default", _raw())
        save_profile(self.base, "work", _raw())
        with self.assertRaises(FileExistsError):
            rename_profile(self.base, "work", "default")
        with self.assertRaises(ValueError):
            rename_profile(self.base, "work", "bad name!")
        with self.assertRaises(FileNotFoundError):
            rename_profile(self.base, "nope", "other")

    def test_default_is_an_ordinary_name(self):
        self.assertEqual(validate_name("default"), "default")
        save_profile(self.base, "default", _raw())
        rename_profile(self.base, "default", "home")
        self.assertEqual(list_profiles(self.base), ["home"])

    def test_old_schema_db_is_rejected_not_corrupted(self):
        path = db.db_path(self.base)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE profiles (name TEXT PRIMARY KEY, blob TEXT, updated_at INT)"
        )
        conn.commit()
        conn.close()
        with self.assertRaises(RuntimeError):
            db.save_raw(self.base, _raw(), "default")

    def test_backup_names_are_unique_per_second(self):
        save_profile(self.base, "default", _raw())
        first = config_ui._backup(self.base)
        second = config_ui._backup(self.base)
        self.assertNotEqual(first, second)
        self.assertNotIn("%f", os.path.basename(first))
        self.assertNotIn("%f", os.path.basename(second))


class ActiveKeyFingerprintTests(unittest.TestCase):
    def test_fingerprint_pointer_survives_key_reorder(self):
        from flexgate.config import _serialize_routes

        cfg = parse_config_raw(_raw(active_key=2), "<cfg>")  # legacy position → fingerprint
        serialized = _serialize_routes(cfg.routes)
        fp = cfg.providers["p1"].api_keys[1].fingerprint
        self.assertEqual(serialized[0]["active_key"], fp)

        # keys edited later (one inserted in front): the stored fingerprint still
        # points at the same account instead of shifting to another one
        raw = _raw()
        raw["routes"][0]["active_key"] = fp
        raw["providers"]["p1"]["api_keys"] = ["k0", "k1", "k2"]
        cfg2 = parse_config_raw(raw, "<cfg>")
        self.assertEqual(cfg2.routes[0].active_key, fp)
        self.assertEqual(cfg2.providers["p1"].api_keys[2].fingerprint, fp)

    def test_fingerprint_serializes_as_string(self):
        cfg = parse_config_raw(_raw(active_key="ab" * 8), "<cfg>")
        from flexgate.config import _serialize_routes

        self.assertEqual(_serialize_routes(cfg.routes)[0]["active_key"], "ab" * 8)



class ExportFormatTests(unittest.IsolatedAsyncioTestCase):
    async def _client(self, base: str):
        from flexgate.config import load_config
        from flexgate.server import create_app
        import httpx

        app = create_app(load_config(base), config_path=base, base_config_path=base)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )
        self.addAsyncCleanup(client.aclose)
        resp = await client.post(
            "/config/api/auth/setup", json={"password": "secret123"}
        )
        client.headers["authorization"] = "Bearer " + resp.json()["token"]
        return client

    async def test_export_carries_format_version_and_profile_id(self):
        import base64
        import json

        from flexgate.profile import decrypt_profile

        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "config.yaml")
            save_profile(base, "default", _raw())
            ui = {
                "palette_width": 320,
                "route_bg": {"color": "#13fbd5", "opacity": 30},
                "model_bg": {"color": "#4eb9ef", "opacity": 25},
                "canvas": {
                    "routes": [{"pattern": ".*", "x": 40, "y": 80}],
                    "models": [{"route": ".*", "provider": "p1", "model": "m1", "x": 360, "y": 80}],
                },
            }
            db.set_pref(base, "default", "ui", ui)
            client = await self._client(base)
            resp = await client.post(
                "/config/api/profiles/export",
                json={"name": "default", "password": "pw123"},
            )
            data = base64.b64decode(resp.json()["data_b64"])
            payload = decrypt_profile(data, "pw123")
            self.assertEqual(payload["format_version"], 3)
            self.assertEqual(payload["profile_id"], db.profile_id(base, "default"))
            self.assertEqual(payload["ui"], ui)

    async def test_import_preserves_id_and_legacy_export_still_works(self):
        import base64

        from flexgate.profile import encrypt_profile

        with tempfile.TemporaryDirectory() as da, tempfile.TemporaryDirectory() as dbenv:
            base_a = os.path.join(da, "config.yaml")
            save_profile(base_a, "default", _raw())
            save_profile(base_a, "work", _raw())
            ui = {
                "route_bg": {"color": "#13fbd5", "opacity": 30},
                "model_bg": {"color": "#4eb9ef", "opacity": 25},
                "canvas": {
                    "routes": [{"pattern": ".*", "x": 40, "y": 80}],
                    "models": [],
                },
            }
            db.set_pref(base_a, "work", "ui", ui)
            exported_id = db.profile_id(base_a, "work")
            client_a = await self._client(base_a)
            resp = await client_a.post(
                "/config/api/profiles/export",
                json={"name": "work", "password": "pw123"},
            )
            export_b64 = resp.json()["data_b64"]

            base_b = os.path.join(dbenv, "config.yaml")
            save_profile(base_b, "default", _raw("other"))
            client_b = await self._client(base_b)
            resp = await client_b.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": export_b64},
            )
            body = resp.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["name"], "work")
            self.assertEqual(body["id"], exported_id)
            self.assertEqual(db.get_pref(base_b, "work", "ui"), ui)

            # a legacy (v1) export has no format_version/profile_id and stores
            # active_key as a 1-based position; it still imports cleanly
            legacy = dict(_raw(active_key=2))
            legacy["profile_name"] = "oldone"
            legacy.pop("config_version", None)
            blob = base64.b64encode(encrypt_profile(legacy, "pw123")).decode("ascii")
            resp = await client_b.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": blob},
            )
            body = resp.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["name"], "oldone")
            imported = read_profile(base_b, "oldone")
            want = _raw()["providers"]["p1"]["api_keys"]
            cfg = parse_config_raw(imported, "<imported>")
            self.assertEqual(
                cfg.routes[0].active_key,
                cfg.providers["p1"].api_keys[want.index("k2")].fingerprint,
            )

    async def test_client_key_collision_across_profiles_is_rejected(self):
        import base64

        import httpx

        from flexgate.config import load_config
        from flexgate.profile import encrypt_profile, set_active
        from flexgate.server import create_app

        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "config.yaml")
            save_profile(base, "default", {**_raw(), "client_keys": ["sk-shared-1"]})
            save_profile(base, "work", _raw())
            client = await self._client(base)
            payload = dict(_raw())
            payload["profile_name"] = "work2"
            payload["client_keys"] = ["sk-shared-1"]
            blob = base64.b64encode(encrypt_profile(payload, "pw123")).decode("ascii")
            resp = await client.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": blob},
            )
            self.assertEqual(resp.status_code, 409)
            self.assertNotIn("work2", list_profiles(base))
            # overwriting the profile that owns the key is allowed
            resp = await client.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": blob, "name": "default", "overwrite": True},
            )
            self.assertTrue(resp.json()["ok"])
            # saving a key already used by another profile is rejected too
            set_active(base, "work")
            app = create_app(load_config(base), config_path=base, base_config_path=base)
            client2 = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            )
            self.addAsyncCleanup(client2.aclose)
            resp = await client2.post(
                "/config/api/auth/login", json={"password": "secret123"}
            )
            client2.headers["authorization"] = "Bearer " + resp.json()["token"]
            resp = await client2.post(
                "/config/api/client-keys",
                json={"client_keys": [{"key": "sk-shared-1", "name": "w"}]},
            )
            self.assertEqual(resp.status_code, 409)

    async def test_import_rejects_invalid_ui_preferences(self):
        import base64

        from flexgate.profile import encrypt_profile

        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "config.yaml")
            save_profile(base, "default", _raw())
            client = await self._client(base)
            bad = dict(_raw())
            bad["profile_name"] = "broken"
            bad["ui"] = {"route_bg": {"color": "red", "opacity": 30}}
            blob = base64.b64encode(encrypt_profile(bad, "pw123")).decode("ascii")
            resp = await client.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": blob},
            )
            self.assertEqual(resp.status_code, 400)
            self.assertNotIn("broken", list_profiles(base))


if __name__ == "__main__":
    unittest.main()
