import base64
import json
import os
import stat
import tempfile
import unittest

import httpx
import yaml

from flexgate.config import load_config
from flexgate import db
from flexgate.profile import (
    active_profile,
    decrypt_profile,
    effective_config_path,
    encrypt_profile,
    list_profiles,
    profile_path,
    read_profile,
    rename_profile,
    save_profile,
    set_active,
    validate_name,
)
from flexgate.server import create_app


def _write_config(directory: str, base_url: str = "https://p1.example/anthropic") -> str:
    path = os.path.join(directory, "config.yaml")
    data = {
        "config_version": 10,
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            "p1": {
                "base_url": base_url,
                "api_keys": ["k1"],
                "available_models": ["m1"],
            },
        },
        "routes": [{"pattern": "^claude-sonnet", "provider": "p1", "model": "m1"}],
    }
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False)
    return path


class NameValidationTests(unittest.TestCase):
    def test_valid_names(self):
        for name in ("david", "colleague-1", "A_B", "x" * 32):
            self.assertEqual(validate_name(name), name)

    def test_default_is_a_normal_name(self):
        self.assertEqual(validate_name("default"), "default")
    def test_bad_names(self):
        for name in ("", "has space", "../evil", "a" * 33, "中文", "a.b"):
            with self.assertRaises(ValueError):
                validate_name(name)


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = _write_config(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_no_marker_means_first_profile(self):
        save_profile(self.base, "default", {"providers": {}, "routes": []})
        self.assertEqual(active_profile(self.base), "default")
    def test_active_roundtrip(self):
        save_profile(self.base, "default", {"providers": {}, "routes": []})
        save_profile(self.base, "work", {"providers": {}, "routes": []})
        set_active(self.base, "work")
        self.assertEqual(active_profile(self.base), "work")
        set_active(self.base, None)
        self.assertEqual(active_profile(self.base), "default")
    def test_rename_keeps_active(self):
        save_profile(self.base, "default", {"providers": {}, "routes": []})
        save_profile(self.base, "work", {"providers": {}, "routes": []})
        set_active(self.base, "work")
        rename_profile(self.base, "work", "office")
        self.assertEqual(active_profile(self.base), "office")
    def test_database_and_key_are_0600(self):
        save_profile(self.base, "work", {"providers": {}, "routes": []})
        set_active(self.base, "work")
        self.assertEqual(
            stat.S_IMODE(os.stat(db.db_path(self.base)).st_mode), 0o600
        )
        self.assertEqual(
            stat.S_IMODE(os.stat(db.key_path(self.base)).st_mode), 0o600
        )

    def test_save_and_read_profile(self):
        save_profile(self.base, "work", {"providers": {}, "routes": []})
        got = read_profile(self.base, "work")
        self.assertEqual(got["providers"], {})
        self.assertIn("config_version", got)
class CryptoTests(unittest.TestCase):
    def setUp(self):
        self.raw = {
            "providers": {"p1": {"base_url": "https://x", "api_keys": ["sk-secret"]}},
            "routes": [{"pattern": ".*", "provider": "p1"}],
        }

    def test_roundtrip(self):
        data = encrypt_profile(self.raw, "pw123")
        self.assertTrue(data.startswith(b"FGPROF1"))
        got = decrypt_profile(data, "pw123")
        self.assertEqual(got["providers"]["p1"]["api_keys"], ["sk-secret"])

    def test_wrong_password_rejected(self):
        data = encrypt_profile(self.raw, "pw123")
        with self.assertRaises(ValueError):
            decrypt_profile(data, "wrong")

    def test_plain_yaml_accepted(self):
        blob = yaml.safe_dump(self.raw).encode()
        got = decrypt_profile(blob, "any")
        self.assertEqual(got["routes"][0]["provider"], "p1")

    def test_garbage_rejected(self):
        with self.assertRaises(ValueError):
            decrypt_profile(b"\x00\x01\x02not yaml", "pw")

    def test_truncated_export_rejected(self):
        data = encrypt_profile(self.raw, "pw123")[:20]
        with self.assertRaises(ValueError):
            decrypt_profile(data, "pw123")


class ProfileEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = _write_config(self.dir.name)
        self.app = create_app(
            load_config(self.base), config_path=self.base, base_config_path=self.base
        )
        self.app.state.admin_tokens.add("test-token")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver",
            headers={"authorization": "Bearer test-token"},
        )
        self.seen_urls = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen_urls.append(str(request.url))
            return httpx.Response(
                200, json={"id": "m", "usage": {"input_tokens": 1, "output_tokens": 1}}
            )

        self.mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.app.state.client = self.mock

    async def asyncTearDown(self):
        await self.mock.aclose()
        await self.client.aclose()
        self.dir.cleanup()

    async def test_list_shows_all_profiles(self):
        resp = await self.client.get("/config/api/profiles")
        body = resp.json()
        self.assertTrue(body["ok"])
        names = [p["name"] for p in body["profiles"]]
        self.assertIn("default", names)
        self.assertEqual(body["active"], "default")
    async def test_new_copies_current_config_and_switches(self):
        resp = await self.client.post("/config/api/profiles/new", json={"name": "work"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["active"], "work")
        self.assertEqual(self.app.state.profile, "work")
        self.assertTrue(self.app.state.config_path.endswith(os.path.join("profiles", "work.yaml")))
        self.assertEqual(active_profile(self.base), "work")

    async def test_switch_routes_to_profile_provider(self):
        await self.client.post("/config/api/profiles/new", json={"name": "work"})
        # make the profile visibly different, then hot-switch back to it
        raw = read_profile(self.base, "work")
        raw["providers"]["p1"]["base_url"] = "https://p2.example/anthropic"
        save_profile(self.base, "work", raw)
        resp = await self.client.post(
            "/config/api/profiles/switch", json={"name": "default"}
        )
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(self.app.state.profile, "default")
        resp = await self.client.post(
            "/config/api/profiles/switch", json={"name": "work"}
        )
        self.assertTrue(resp.json()["ok"])
        resp = await self.client.post(
            "/v1/messages",
            json={"model": "claude-sonnet-x", "max_tokens": 1, "stream": False},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("https://p2.example/", self.seen_urls[-1])
        # stats were recorded under the active profile
        snap = self.app.state.stats.snapshot("work")
        self.assertEqual(snap["^claude-sonnet"]["all"]["requests"], 1)
        self.assertEqual(self.app.state.stats.snapshot("default"), {})

    async def test_delete_active_falls_back_to_default(self):
        await self.client.post("/config/api/profiles/new", json={"name": "work"})
        resp = await self.client.post(
            "/config/api/profiles/delete", json={"name": "work"}
        )
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(resp.json()["active"], "default")
        self.assertEqual(self.app.state.profile, "default")
        self.assertNotIn("work", list_profiles(self.base))

    async def test_export_import_roundtrip(self):
        resp = await self.client.post(
            "/config/api/profiles/export",
            json={"name": "default", "password": "pw123"},
        )
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["filename"], "default.flexgate-profile")
        resp = await self.client.post(
            "/config/api/profiles/import",
            json={"name": "friend", "password": "pw123", "data_b64": body["data_b64"]},
        )
        got = resp.json()
        self.assertTrue(got["ok"])
        self.assertEqual(got["name"], "friend")
        self.assertFalse(got["active"])
        self.assertIsInstance(got["id"], int)

    async def test_export_plaintext_json_roundtrip(self):
        resp = await self.client.post(
            "/config/api/profiles/export", json={"name": "default"}
        )
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["filename"], "default.json")
        import json

        exported = json.loads(base64.b64decode(body["data_b64"]))
        self.assertEqual(exported["profile_name"], "default")
        for pw in ("", "anything"):
            resp = await self.client.post(
                "/config/api/profiles/import",
                json={"name": f"friend{pw}", "password": pw, "data_b64": body["data_b64"]},
            )
            self.assertTrue(resp.json()["ok"])

    async def test_import_wrong_password_rejected(self):
        resp = await self.client.post(
            "/config/api/profiles/export",
            json={"name": "default", "password": "pw123"},
        )
        data_b64 = resp.json()["data_b64"]
        resp = await self.client.post(
            "/config/api/profiles/import",
            json={"name": "friend", "password": "nope", "data_b64": data_b64},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("password", resp.json()["error"])

    async def test_import_requires_overwrite_for_existing_profile(self):
        resp = await self.client.post(
            "/config/api/profiles/export",
            json={"name": "default", "password": "pw123"},
        )
        data_b64 = resp.json()["data_b64"]
        # no name passed → the export's own name (default) is targeted, which
        # already exists and therefore needs an explicit overwrite
        resp = await self.client.post(
            "/config/api/profiles/import",
            json={"password": "pw123", "data_b64": data_b64},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.json()["exists"])
        self.assertEqual(resp.json()["name"], "default")
        resp = await self.client.post(
            "/config/api/profiles/import",
            json={"password": "pw123", "data_b64": data_b64, "overwrite": True},
        )
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(resp.json()["name"], "default")
        resp = await self.client.post(
            "/config/api/profiles/import",
            json={"name": "friend", "password": "pw123", "data_b64": data_b64},
        )
        self.assertTrue(resp.json()["ok"])
        resp = await self.client.post(
            "/config/api/profiles/import",
            json={"name": "friend", "password": "pw123", "data_b64": data_b64},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("already exists", resp.json()["error"])

    async def test_switch_unknown_profile_rejected(self):
        resp = await self.client.post(
            "/config/api/profiles/switch", json={"name": "ghost"}
        )
        self.assertEqual(resp.status_code, 400)

    async def test_page_mentions_profiles(self):
        resp = await self.client.get("/config")
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="profile-select"', resp.text)
        self.assertIn("/config/api/profiles/switch", resp.text)


if __name__ == "__main__":
    unittest.main()
