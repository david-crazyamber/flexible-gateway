"""First-run bootstrap: an empty data directory must start serving."""

import os
import sqlite3
import tempfile
import unittest

import httpx

from flexgate import db
from flexgate.config import load_config
from flexgate.main import bootstrap_config
from flexgate.profile import read_profile
from flexgate.server import create_app


def _tables(path: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        conn.close()


class BootstrapTests(unittest.TestCase):
    def test_first_start_creates_default_config_db_and_key(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "data", "config.yaml")  # parent dir missing too
            effective, profile = bootstrap_config(base)
            self.assertEqual(
                (effective, profile), (db.profile_virtual_path(base, "default"), "default")
            )

            cfg = load_config(base)
            self.assertIn("minimax", cfg.providers)
            self.assertGreater(len(cfg.routes), 0)

            self.assertTrue(os.path.exists(db.db_path(base)))
            self.assertTrue(os.path.exists(db.key_path(base)))
            self.assertLessEqual(
                {"profiles", "meta", "prefs", "drafts", "kv", "events"},
                _tables(db.db_path(base)),
            )

    def test_existing_config_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "config.yaml")
            bootstrap_config(base)
            raw = db.load_raw(base)
            raw["server"]["port"] = 9999
            db.save_raw(base, raw)

            bootstrap_config(base)
            self.assertEqual(load_config(base).server.port, 9999)


class FreshMachineImportTests(unittest.IsolatedAsyncioTestCase):
    async def _client(self, base: str) -> httpx.AsyncClient:
        app = create_app(
            load_config(base), config_path=base, base_config_path=base
        )
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )
        self.addAsyncCleanup(client.aclose)
        return app, client

    async def _setup_admin(self, client: httpx.AsyncClient) -> None:
        status = (await client.get("/config/api/auth/status")).json()
        self.assertFalse(status["configured"])
        resp = await client.post(
            "/config/api/auth/setup", json={"password": "secret123"}
        )
        self.assertEqual(resp.status_code, 200)
        client.headers["authorization"] = "Bearer " + resp.json()["token"]

    async def test_export_default_from_a_imports_into_fresh_b(self):
        with tempfile.TemporaryDirectory() as da, tempfile.TemporaryDirectory() as db_dir:
            base_a = os.path.join(da, "data", "config.yaml")
            bootstrap_config(base_a)
            raw = db.load_raw(base_a)
            raw["providers"]["minimax"]["api_keys"] = [{"key": "sk-mine", "note": "mine"}]
            db.save_raw(base_a, raw)

            _app_a, client_a = await self._client(base_a)
            await self._setup_admin(client_a)
            resp = await client_a.post(
                "/config/api/profiles/export",
                json={"name": "default", "password": "pw123"},
            )
            data_b64 = resp.json()["data_b64"]

            base_b = os.path.join(db_dir, "data", "config.yaml")
            bootstrap_config(base_b)
            app_b, client_b = await self._client(base_b)
            await self._setup_admin(client_b)

            # exporting the built-in profile and importing it on a fresh
            # machine targets the same name → needs an explicit overwrite
            resp = await client_b.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": data_b64},
            )
            self.assertEqual(resp.status_code, 409)
            self.assertTrue(resp.json()["exists"])
            self.assertEqual(resp.json()["name"], "default")

            resp = await client_b.post(
                "/config/api/profiles/import",
                json={"password": "pw123", "data_b64": data_b64, "overwrite": True},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["ok"])
            self.assertTrue(resp.json()["active"])

            imported = read_profile(base_b, "default")
            self.assertEqual(
                imported["providers"]["minimax"]["api_keys"],
                [{"key": "sk-mine", "note": "mine"}],
            )
            # the active profile is hot-reloaded, no restart needed
            self.assertEqual(
                app_b.state.config.providers["minimax"].api_keys[0].key, "sk-mine"
            )

            # importing under another name stays non-destructive and inactive
            resp = await client_b.post(
                "/config/api/profiles/import",
                json={
                    "name": "work",
                    "password": "pw123",
                    "data_b64": data_b64,
                },
            )
            self.assertTrue(resp.json()["ok"])
            self.assertFalse(resp.json()["active"])
