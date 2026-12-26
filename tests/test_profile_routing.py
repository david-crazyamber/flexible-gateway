"""A client API key selects the profile that serves the request."""

import os
import tempfile
import unittest

import httpx

from flexgate import db
from flexgate.config import load_config
from flexgate.profile import save_profile
from flexgate.server import create_app


def _raw(provider: str, model: str, key: str) -> dict:
    return {
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            provider: {
                "base_url": f"https://{provider}.example/anthropic",
                "api_keys": [f"up-{provider}"],
                "available_models": [model],
            }
        },
        "routes": [
            {
                "pattern": ".*",
                "provider": provider,
                "model": model,
                "favor_name": model,
            }
        ],
        "client_keys": [{"key": key, "name": provider}],
    }


class ProfileRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.dir.name, "config.yaml")
        db.save_raw(self.base, _raw("pa", "ma", "key-default"))
        save_profile(self.base, "work", _raw("pb", "mb", "key-work"))
        self.app = create_app(
            load_config(self.base), config_path=self.base, base_config_path=self.base
        )
        self.seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen_urls.append(str(request.url))
            return httpx.Response(
                200, json={"id": "m", "usage": {"input_tokens": 1, "output_tokens": 1}}
            )

        self.mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.app.state.client = self.mock
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
        )

    async def asyncTearDown(self):
        await self.mock.aclose()
        await self.client.aclose()
        self.dir.cleanup()

    async def _messages(self, key: str | None) -> httpx.Response:
        headers = {"x-api-key": key} if key else {}
        return await self.client.post(
            "/v1/messages",
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=headers,
        )

    async def test_key_selects_its_profile_without_switching_active(self):
        # active profile is still "default"
        self.assertEqual(self.app.state.profile, "default")
        resp = await self._messages("key-work")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.seen_urls), 1)
        self.assertIn("pb.example", self.seen_urls[0])
        self.assertEqual(self.app.state.profile, "default")

        resp = await self._messages("key-default")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pa.example", self.seen_urls[1])

    async def test_models_lists_the_keys_own_profile(self):
        resp = await self.client.get("/v1/models", headers={"x-api-key": "key-work"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([m["id"] for m in resp.json()["data"]], ["mb"])
        resp = await self.client.get(
            "/v1/models", headers={"x-api-key": "key-default"}
        )
        self.assertEqual([m["id"] for m in resp.json()["data"]], ["ma"])

    async def test_stats_record_the_resolved_profile(self):
        resp = await self._messages("key-work")
        self.assertEqual(resp.status_code, 200)
        with db.connection(self.base) as conn:
            rows = conn.execute(
                "SELECT p.name FROM events e JOIN profiles p ON p.id = e.profile_id"
            ).fetchall()
        self.assertIn(("work",), rows)

    async def test_unknown_or_missing_key_falls_back_to_active_profile(self):
        resp = await self._messages("key-nope")
        self.assertEqual(resp.status_code, 401)
        resp = await self._messages(None)
        self.assertEqual(resp.status_code, 401)

    async def test_new_key_in_another_profile_is_picked_up(self):
        save_profile(
            self.base,
            "work",
            {**_raw("pb", "mb", "key-work"), "client_keys": [{"key": "key-work2"}]},
        )
        resp = await self._messages("key-work2")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pb.example", self.seen_urls[0])


class LegacyOpenAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_profile_without_keys_stays_open(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "config.yaml")
            raw = _raw("pa", "ma", "unused")
            del raw["client_keys"]
            db.save_raw(base, raw)
            app = create_app(
                load_config(base), config_path=base, base_config_path=base
            )
            seen: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                seen.append(str(request.url))
                return httpx.Response(
                    200,
                    json={"id": "m", "usage": {"input_tokens": 1, "output_tokens": 1}},
                )

            mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            app.state.client = mock
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    resp = await client.post(
                        "/v1/messages",
                        json={
                            "model": "claude-sonnet-4-6",
                            "max_tokens": 8,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("pa.example", seen[0])
            finally:
                await mock.aclose()
