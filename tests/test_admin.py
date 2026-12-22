import os
import tempfile
import unittest

import httpx
import yaml

from flexgate import db
from flexgate.config import load_config
from flexgate.server import create_app


def _write_config(directory: str) -> str:
    path = os.path.join(directory, "config.yaml")
    data = {
        "config_version": 10,
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            "p1": {
                "base_url": "https://p1.example/anthropic",
                "api_keys": ["k1"],
                "available_models": ["m1"],
            },
        },
        "routes": [{"pattern": "^claude-sonnet", "provider": "p1", "model": "m1"}],
    }
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False)
    return path


class AdminAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = _write_config(self.dir.name)
        self.app = create_app(load_config(self.path), config_path=self.path)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.dir.cleanup()

    async def test_config_api_requires_admin_token(self):
        resp = await self.client.get("/config/api/client-keys")
        self.assertEqual(resp.status_code, 401)
        resp = await self.client.get("/config/api/load")
        self.assertEqual(resp.status_code, 401)

    async def test_setup_login_and_token_flow(self):
        resp = await self.client.get("/config/api/auth/status")
        body = resp.json()
        self.assertFalse(body["configured"])
        self.assertFalse(body["authed"])

        resp = await self.client.post(
            "/config/api/auth/setup", json={"password": "secret123"}
        )
        self.assertEqual(resp.status_code, 200)
        token = resp.json()["token"]
        self.assertTrue(token)

        stored = db.get_meta(self.path, "admin_password_hash")
        self.assertNotIn("secret123", stored)

        resp = await self.client.get("/config/api/auth/status")
        self.assertTrue(resp.json()["configured"])
        self.assertFalse(resp.json()["authed"])

        headers = {"authorization": f"Bearer {token}"}
        resp = await self.client.get("/config/api/client-keys", headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])

        resp = await self.client.post(
            "/config/api/auth/setup", json={"password": "another123"}
        )
        self.assertEqual(resp.status_code, 409)

        resp = await self.client.post(
            "/config/api/auth/login", json={"password": "wrong"}
        )
        self.assertEqual(resp.status_code, 401)

        resp = await self.client.post(
            "/config/api/auth/login", json={"password": "secret123"}
        )
        self.assertEqual(resp.status_code, 200)
        token2 = resp.json()["token"]

        resp = await self.client.post(
            "/config/api/auth/logout", headers={"authorization": f"Bearer {token2}"}
        )
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get(
            "/config/api/client-keys", headers={"authorization": f"Bearer {token2}"}
        )
        self.assertEqual(resp.status_code, 401)


if __name__ == "__main__":
    unittest.main()
