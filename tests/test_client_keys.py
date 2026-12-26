import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
import yaml

from flexgate import cli
from flexgate import db
from flexgate.migrate import CURRENT_CONFIG_VERSION
from flexgate.config import (
    ApiKey,
    ClientKey,
    GatewayConfig,
    ProviderConfig,
    RouteConfig,
    RouteTarget,
    SchedulingConfig,
    load_config,
    save_config,
)
from flexgate.profile import list_profiles, profile_path, read_profile, save_profile
from flexgate.router import (
    ClientKeyForbiddenError,
    NoRouteMatchError,
    resolve,
    resolve_pool_targets,
)
from flexgate.scheduler import QuotaScheduler, extract_prefix_hashes
from flexgate.server import create_app


def _config_data(*, client_keys=None):
    data = {
        "config_version": 11,
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            "p1": {
                "base_url": "https://p1.example/anthropic",
                "api_keys": ["k1"],
                "available_models": ["m1"],
            },
            "p2": {
                "base_url": "https://p2.example/anthropic",
                "api_keys": ["k2"],
                "available_models": ["m2"],
            },
        },
        "routes": [
            {"pattern": "^claude-sonnet", "provider": "p1", "model": "m1"},
            {
                "pattern": "^claude-opus",
                "targets": [
                    {"provider": "p1", "model": "m1"},
                    {"provider": "p2", "model": "m2"},
                ],
            },
        ],
    }
    if client_keys is not None:
        data["client_keys"] = client_keys
    return data


def _write_config(directory: str, data: dict) -> str:
    path = os.path.join(directory, "config.yaml")
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False)
    return path


class ClientKeyConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def test_parse_and_roundtrip(self):
        path = _write_config(self.dir.name, _config_data(client_keys=[
            {"key": "fg-alice", "name": "alice", "models": ["^claude-sonnet"],
             "targets": ["p1", "p2/m2"]},
            "fg-open",
        ]))
        cfg = load_config(path)
        self.assertEqual(len(cfg.client_keys), 2)
        alice = cfg.client_keys[0]
        self.assertEqual(alice.name, "alice")
        self.assertEqual(alice.models, ["^claude-sonnet"])
        self.assertEqual(alice.targets, ["p1", "p2/m2"])
        self.assertTrue(alice.fingerprint)
        self.assertNotIn(alice.key, alice.fingerprint)
        self.assertEqual(cfg.client_keys[1].name, "")
        self.assertEqual(cfg.client_keys[1].label, f"key:{cfg.client_keys[1].fingerprint[:8]}")

        out = os.path.join(self.dir.name, "config.yaml")
        save_config(cfg, out)
        raw = db.load_raw(out)
        self.assertEqual(raw["config_version"], CURRENT_CONFIG_VERSION)
        self.assertEqual(raw["client_keys"][0]["name"], "alice")
        with open(db.db_path(out), "rb") as f:
            self.assertNotIn(b"fg-alice", f.read())
        reloaded = load_config(out)
        self.assertEqual([ck.key for ck in reloaded.client_keys], ["fg-alice", "fg-open"])

    def test_validation_rejects_bad_entries(self):
        cases = [
            [{"key": "dup"}, {"key": "dup"}],
            [{"key": "a", "name": "n"}, {"key": "b", "name": "n"}],
            [{"key": "a", "models": ["("]}],
            [{"key": "a", "targets": ["missing-provider"]}],
            [{"key": ""}],
        ]
        for i, client_keys in enumerate(cases):
            with self.subTest(i=i):
                path = _write_config(self.dir.name, _config_data(client_keys=client_keys))
                with self.assertRaises(ValueError):
                    load_config(path)


class ClientKeyRoutingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cfg = load_config(_write_config(self.dir.name, _config_data(client_keys=[
            {"key": "fg-alice", "name": "alice", "models": ["^claude-opus"],
             "targets": ["p2/m2"]},
            {"key": "fg-bob", "name": "bob", "targets": ["p1"]},
        ])))
        self.alice, self.bob = self.cfg.client_keys

    def tearDown(self):
        self.dir.cleanup()

    def test_model_allowlist_matches_normalized_alias(self):
        _, _, _, route = resolve(self.cfg, "opus", client_key=self.alice)
        targets = resolve_pool_targets(self.cfg, route, client_key=self.alice)
        self.assertEqual([(p.name, m) for p, m, _ in targets], [("p2", "m2")])
        with self.assertRaises(ClientKeyForbiddenError):
            resolve(self.cfg, "sonnet", client_key=self.alice)

    def test_target_allowlist_filters_pool_targets(self):
        prov, model, _, route = resolve(self.cfg, "claude-opus", client_key=self.alice)
        targets = resolve_pool_targets(self.cfg, route, client_key=self.alice)
        self.assertEqual([(p.name, m) for p, m, _ in targets], [("p2", "m2")])

    def test_single_route_target_restriction(self):
        prov, model, _, _ = resolve(self.cfg, "claude-sonnet", client_key=self.bob)
        self.assertEqual(prov.name, "p1")
        with self.assertRaises(ClientKeyForbiddenError):
            resolve(self.cfg, "claude-sonnet", client_key=self.alice)

    def test_unrestricted_key_keeps_existing_behavior(self):
        route = self.cfg.routes[0]
        self.assertEqual(len(resolve_pool_targets(self.cfg, self.cfg.routes[1])), 2)
        prov, model, _, _ = resolve(self.cfg, "claude-sonnet")
        self.assertEqual((prov.name, model), ("p1", "m1"))


class ClientKeyPrefixHashTests(unittest.TestCase):
    def test_seed_isolates_prefix_affinity(self):
        body = {"model": "claude-opus", "messages": [{"role": "user", "content": "hi"}]}
        self.assertNotEqual(
            extract_prefix_hashes(body, "anthropic", seed="client-a"),
            extract_prefix_hashes(body, "anthropic", seed="client-b"),
        )
        # Empty seed preserves the legacy chain.
        self.assertNotEqual(
            extract_prefix_hashes(body, "anthropic", seed="client-a"),
            extract_prefix_hashes(body, "anthropic"),
        )

        prov = ProviderConfig(
            "p1", "https://p1.example/anthropic", [ApiKey("k1")], ["m1"],
            scheduling=SchedulingConfig(enabled=True),
        )
        targets = [(prov, "m1", 1.0)]
        sched = QuotaScheduler(clock_mono=lambda: 1000.0, clock_wall=lambda: 1000.0)
        scope = "pool:^claude-opus"
        plan_a = sched.plan_pool_candidates(
            scope, targets, body, prov.scheduling, client_key_fp="fpA",
        )
        cand = plan_a.candidates[0]
        sched.record_pool_success(prov.scheduling, plan_a, cand, None)

        again_a = sched.plan_pool_candidates(
            scope, targets, body, prov.scheduling, client_key_fp="fpA",
        )
        other_b = sched.plan_pool_candidates(
            scope, targets, body, prov.scheduling, client_key_fp="fpB",
        )
        self.assertEqual(again_a.matched_binding, cand.binding)
        self.assertIsNone(other_b.matched_binding)
        self.assertTrue(other_b.is_new_prefix)


class ClientKeyServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = _write_config(self.dir.name, _config_data(client_keys=[
            {"key": "fg-alice", "name": "alice", "models": ["^claude-sonnet"]},
            {"key": "fg-bob", "name": "bob", "targets": ["p2"]},
        ]))
        self.app = create_app(load_config(self.path), config_path=self.path)
        self.seen_urls = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen_urls.append(str(request.url))
            return httpx.Response(
                200,
                json={
                    "id": "m",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 2, "output_tokens": 3},
                },
            )

        self.mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.app.state.client = self.mock
        self.app.state.admin_tokens.add("test-token")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver",
            headers={"authorization": "Bearer test-token"},
        )

    async def asyncTearDown(self):
        await self.mock.aclose()
        await self.client.aclose()
        self.dir.cleanup()

    async def test_missing_or_invalid_key_is_rejected(self):
        body = {"model": "claude-sonnet-x", "max_tokens": 1}
        resp = await self.client.post("/v1/messages", json=body)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["error"]["type"], "authentication_error")
        resp = await self.client.post(
            "/v1/messages", json=body, headers={"x-api-key": "wrong"}
        )
        self.assertEqual(resp.status_code, 401)
        resp = await self.client.post(
            "/v1/responses", json={"model": "claude-sonnet-x", "input": "hi"}
        )
        self.assertEqual(resp.status_code, 401)

    async def test_valid_key_via_x_api_key_or_bearer_and_model_restriction(self):
        body = {"model": "claude-sonnet-x", "max_tokens": 1}
        resp = await self.client.post(
            "/v1/messages", json=body, headers={"x-api-key": "fg-alice"}
        )
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.post(
            "/v1/messages", json=body, headers={"authorization": "Bearer fg-alice"}
        )
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.post(
            "/v1/messages", json={"model": "claude-opus-x", "max_tokens": 1},
            headers={"x-api-key": "fg-alice"},
        )
        self.assertEqual(resp.status_code, 403)

    async def test_target_restriction_filters_pool_routing(self):
        body = {"model": "claude-opus-x", "max_tokens": 1}
        resp = await self.client.post(
            "/v1/messages", json=body, headers={"x-api-key": "fg-bob"}
        )
        self.assertEqual(resp.status_code, 200)
        # The pool scheduler may probe p2's usage via /v1/messages first; every
        # request must stay on the client key's allowed target p2 and never p1.
        self.assertTrue(self.seen_urls)
        self.assertTrue(all(u.startswith("https://p2.example/") for u in self.seen_urls))

    async def test_stats_separate_by_client_key(self):
        body = {"model": "claude-sonnet-x", "max_tokens": 1}
        await self.client.post(
            "/v1/messages", json=body, headers={"x-api-key": "fg-alice"}
        )
        await self.client.post(
            "/v1/messages", json=body, headers={"x-api-key": "fg-alice"}
        )
        # the store keys rows by client-key fingerprint (stable across renames)
        snap = self.app.state.stats.snapshot("default")
        rows = snap["^claude-sonnet"]["all"]["keys"]
        total = [r for r in rows if r["requests"] == 2][0]
        self.assertTrue(total["key"])
        self.assertEqual(total["input_tokens"], 4)
        totals = self.app.state.stats.key_totals("default")["all"]
        self.assertEqual(totals[0]["key"], total["key"])
        self.assertEqual(totals[0]["requests"], 2)
        resp = await self.client.get("/config/api/stats")
        body = resp.json()
        self.assertEqual(body["keys"]["all"][0]["key"], "alice")

    async def test_config_ui_lists_and_saves_client_keys(self):
        resp = await self.client.get("/config/api/client-keys")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["profile"], "default")
        self.assertEqual([k["name"] for k in body["client_keys"]], ["alice", "bob"])

        new_keys = [
            {"key": "fg-carol", "name": "carol", "models": ["^claude-sonnet"], "targets": ["p2"]},
        ]
        resp = await self.client.post("/config/api/client-keys", json={"client_keys": new_keys})
        self.assertEqual(resp.status_code, 200, resp.text)
        loaded = load_config(self.path)
        self.assertEqual([k.name for k in loaded.client_keys], ["carol"])
        self.assertEqual(loaded.client_keys[0].targets, ["p2"])

        resp = await self.client.post(
            "/config/api/client-keys",
            json={"client_keys": [{"key": "bad", "targets": ["missing-provider"]}]},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual([k.name for k in load_config(self.path).client_keys], ["carol"])

    async def test_no_configured_keys_keeps_legacy_open_access(self):
        open_dir = os.path.join(self.dir.name, "open")
        os.makedirs(open_dir, exist_ok=True)
        path = _write_config(open_dir, _config_data())
        app = create_app(load_config(path), config_path=path)
        app.state.admin_tokens.add("test-token")
        app.state.client = self.mock
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )
        try:
            resp = await client.post(
                "/v1/messages", json={"model": "claude-sonnet-x", "max_tokens": 1}
            )
            self.assertEqual(resp.status_code, 200)
        finally:
            await client.aclose()


class ClientKeyCliTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def _run(self, argv):
        out = io.StringIO()
        with patch.object(sys, "argv", ["flexgate", "--config", argv[0], *argv[1:]]):
            with contextlib.redirect_stdout(out):
                cli.main()
        return out.getvalue()

    def test_add_list_remove_roundtrip(self):
        path = _write_config(self.dir.name, _config_data())
        out = self._run([
            path, "client-key", "add", "--name", "alice",
            "--model", "^claude-sonnet", "--target", "p1", "--json",
        ])
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["key"].startswith("fg-"))
        generated = payload["key"]
        cfg = load_config(path)
        self.assertEqual(cfg.client_keys[0].key, generated)
        self.assertEqual(cfg.client_keys[0].models, ["^claude-sonnet"])
        self.assertEqual(cfg.client_keys[0].targets, ["p1"])

        out = self._run([path, "client-key", "list", "--json"])
        listed = json.loads(out)["client_keys"]
        self.assertEqual(listed[0]["name"], "alice")
        self.assertNotEqual(listed[0]["key"], generated)
        self.assertIn("*", listed[0]["key"])

        out = self._run([path, "client-key", "remove", "alice", "--json"])
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(load_config(path).client_keys, [])

    def test_profile_scoped_key(self):
        path = _write_config(self.dir.name, _config_data())
        save_profile(path, "work", _config_data())
        out = self._run([
            path, "client-key", "add", "--profile", "work",
            "--name", "team", "--json",
        ])
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(read_profile(path, "work")["client_keys"][0]["name"], "team")
        self.assertNotIn("client_keys", db.load_raw(path))
        self.assertIn("work", list_profiles(path))


if __name__ == "__main__":
    unittest.main()
