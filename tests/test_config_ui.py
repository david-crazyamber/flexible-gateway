import json
import os
import re
import tempfile
import unittest
from types import SimpleNamespace

import httpx
import yaml

from flexgate import db
from flexgate.config import (
    ApiKey,
    GatewayConfig,
    ProviderConfig,
    RouteConfig,
    RouteTarget,
    SchedulingConfig,
    load_config,
    save_config,
)
from flexgate.migrate import read_raw_config
from flexgate.proxy import _apply_pool_strategy, handle_pool_request
from flexgate.router import NoTargetAvailableError, resolve, resolve_pool_targets
from flexgate.server import create_app


def _write_config(directory: str, extra_route: dict | None = None) -> str:
    path = os.path.join(directory, "config.yaml")
    data = {
        "config_version": 10,
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            "p1": {
                "base_url": "https://p1.example/anthropic",
                "api_keys": ["k1"],
                "available_models": ["m1", "m2"],
            },
            "p2": {
                "base_url": "https://p2.example/anthropic",
                "api_keys": ["k2"],
                "available_models": ["m3"],
            },
        },
        "routes": [
            {
                "pattern": "^claude-sonnet",
                "targets": [
                    {"provider": "p1", "model": "m1"},
                    {"provider": "p2", "model": "m3", "disabled": True},
                ],
                "strategy": "failover",
            },
            extra_route or {"pattern": ".*", "provider": "p1", "model": "m1"},
        ],
    }
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False)
    return path


class SchemaTests(unittest.TestCase):
    def test_disabled_and_strategy_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = _write_config(d)
            cfg = load_config(path)
            pool = cfg.routes[0]
            self.assertEqual(pool.strategy, "failover")
            self.assertTrue(pool.targets[1].disabled)
            self.assertFalse(pool.targets[0].disabled)
            self.assertEqual(cfg.routes[1].strategy, "auto")
            save_config(cfg, path)
            raw = read_raw_config(path)
            self.assertEqual(raw["routes"][0]["strategy"], "failover")
            self.assertTrue(raw["routes"][0]["targets"][1]["disabled"])
            self.assertNotIn("strategy", raw["routes"][1])

    def test_disabled_provider_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.yaml")
            db.save_raw(path, {
                "config_version": 10,
                "providers": {"p1": {
                    "base_url": "https://p1.example",
                    "api_keys": ["k1"],
                    "available_models": ["m1"],
                    "disabled": True,
                }},
                "routes": [],
            })
            cfg = load_config(path)
            self.assertTrue(cfg.providers["p1"].disabled)
            save_config(cfg, path)
            self.assertTrue(read_raw_config(path)["providers"]["p1"]["disabled"])

    def test_invalid_strategy_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            path = _write_config(d, {"pattern": ".*", "provider": "p1", "strategy": "bogus"})
            with self.assertRaises(ValueError):
                load_config(path)


class DisabledTargetTests(unittest.TestCase):
    def _config(self):
        prov1 = ProviderConfig("p1", "https://p1.example", [ApiKey("k1")], ["m1"])
        prov2 = ProviderConfig("p2", "https://p2.example", [ApiKey("k2")], ["m3"])
        return GatewayConfig(providers={"p1": prov1, "p2": prov2})

    def test_disabled_target_is_skipped(self):
        cfg = self._config()
        route = RouteConfig(
            pattern=__import__("re").compile("^claude-sonnet"),
            provider_name="p1",
            targets=[
                RouteTarget("p1", "m1"),
                RouteTarget("p2", "m3", disabled=True),
            ],
        )
        targets = resolve_pool_targets(cfg, route)
        self.assertEqual([(p.name, m) for p, m, _ in targets], [("p1", "m1")])

    def test_all_targets_disabled_raises(self):
        cfg = self._config()
        route = RouteConfig(
            pattern=__import__("re").compile("^claude-sonnet"),
            provider_name="p1",
            targets=[RouteTarget("p1", "m1", disabled=True)],
        )
        with self.assertRaises(NoTargetAvailableError):
            resolve_pool_targets(cfg, route)

    def test_disabled_provider_target_is_skipped(self):
        cfg = self._config()
        cfg.providers["p1"].disabled = True
        route = RouteConfig(
            pattern=re.compile("^claude-sonnet"),
            provider_name="p1",
            targets=[RouteTarget("p1", "m1"), RouteTarget("p2", "m3")],
        )
        targets = resolve_pool_targets(cfg, route)
        self.assertEqual([(p.name, m) for p, m, _ in targets], [("p2", "m3")])

    def test_disabled_provider_single_route_raises(self):
        cfg = self._config()
        cfg.providers["p1"].disabled = True
        cfg.routes = [RouteConfig(pattern=re.compile(".*"), provider_name="p1", model="m1")]
        with self.assertRaises(NoTargetAvailableError):
            resolve(cfg, "claude-sonnet-4-6")


class StrategyOrderTests(unittest.TestCase):
    def _setup(self):
        provs = {
            name: ProviderConfig(name, f"https://{name}.example", [ApiKey(f"k-{name}")])
            for name in ("a", "b", "c")
        }
        cands = [
            SimpleNamespace(
                provider=provs[n], model=f"m-{n}", entry=ApiKey(f"k-{n}"),
                binding=(n, f"m-{n}", 0),
            )
            for n in ("a", "b", "c")
        ]

        class Scheduler:
            available = {"a": True, "b": True, "c": True}
            scores = {}

            def state_for(self, provider, entry):
                return None

            def _score_key(self, provider, entry, state, cfg):
                return (self.available[provider.name], 0, 1.0, 0.0)

            def auto_target_scores(self, targets):
                return {
                    (p.name, m): self.scores.get((p.name, m), 1.0)
                    for p, m, _w in targets
                }

        plan = SimpleNamespace(candidates=list(cands), reason="", is_new_prefix=False)
        targets = [(provs[n], f"m-{n}", 1.0) for n in ("a", "b", "c")]
        route = RouteConfig(pattern=__import__("re").compile("x"), provider_name="a", strategy="failover")
        return Scheduler(), plan, route, targets

    def test_failover_follows_config_order(self):
        sched, plan, route, targets = self._setup()
        plan.candidates = [plan.candidates[2], plan.candidates[0], plan.candidates[1]]
        _apply_pool_strategy(sched, None, plan, route, targets)
        self.assertEqual([c.provider.name for c in plan.candidates], ["a", "b", "c"])

    def test_round_robin_rotates_first_attempt(self):
        sched, plan, route, targets = self._setup()
        route.strategy = "round_robin"
        first = []
        for _ in range(3):
            p = SimpleNamespace(candidates=list(plan.candidates), reason="", is_new_prefix=False)
            _apply_pool_strategy(sched, None, p, route, targets)
            first.append(p.candidates[0].provider.name)
        self.assertEqual(sorted(first), ["a", "b", "c"])

    def test_round_robin_hits_every_target_despite_ranking(self):
        sched, plan, route, targets = self._setup()
        route.strategy = "round_robin"
        first = []
        for i in range(3):
            p = SimpleNamespace(
                candidates=[plan.candidates[(j + i) % 3] for j in range(3)],
                reason="", is_new_prefix=False,
            )
            _apply_pool_strategy(sched, None, p, route, targets)
            first.append(p.candidates[0].provider.name)
        self.assertEqual(sorted(first), ["a", "b", "c"])

    def test_auto_orders_by_balanced_score(self):
        sched, plan, route, targets = self._setup()
        route.strategy = "auto"
        sched.scores = {("a", "m-a"): 0.1, ("b", "m-b"): 0.5, ("c", "m-c"): 0.3}
        plan.candidates = [plan.candidates[1], plan.candidates[2], plan.candidates[0]]
        _apply_pool_strategy(sched, None, plan, route, targets)
        self.assertEqual([c.provider.name for c in plan.candidates], ["b", "c", "a"])

    def test_strategy_never_promotes_cooling_candidate(self):
        sched, plan, route, targets = self._setup()
        sched.available["c"] = False
        route.strategy = "round_robin"
        for _ in range(10):
            p = SimpleNamespace(candidates=list(plan.candidates), reason="", is_new_prefix=False)
            _apply_pool_strategy(sched, None, p, route, targets)
            self.assertNotEqual(p.candidates[0].provider.name, "c")
            self.assertEqual(p.candidates[-1].provider.name, "c")

    def test_bound_session_stays_first_for_all_strategies(self):
        for strat in ("round_robin", "failover", "auto"):
            sched, plan, route, targets = self._setup()
            route.strategy = strat
            plan.matched_binding = plan.candidates[1].binding
            _apply_pool_strategy(sched, None, plan, route, targets)
            self.assertEqual(plan.candidates[0].provider.name, "b")

    def test_unavailable_bound_target_reselects_via_strategy(self):
        sched, plan, route, targets = self._setup()
        route.strategy = "failover"
        plan.matched_binding = plan.candidates[1].binding
        sched.available = {"a": True, "b": False, "c": True}
        _apply_pool_strategy(sched, None, plan, route, targets)
        self.assertEqual(plan.candidates[0].provider.name, "a")


class PoolUnavailableTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_unavailable_fails_fast(self):
        prov = ProviderConfig("p", "https://p.example", [ApiKey("k")])
        route = RouteConfig(
            pattern=re.compile("^x$"),
            provider_name="p",
            targets=[RouteTarget("p", "m")],
            strategy="failover",
            scheduling=SchedulingConfig(enabled=True),
        )
        cand = SimpleNamespace(
            provider=prov, model="m", entry=prov.api_keys[0], key_index=0, label="p/m#1",
            binding=("p", "m", 0),
        )
        plan = SimpleNamespace(
            candidates=[cand], matched_binding=None, prefix_hashes=(),
            is_new_prefix=True, reason="pool-weak",
        )

        class FakeSched:
            def state_for(self, provider, entry):
                return None

            def _score_key(self, provider, entry, state, cfg):
                return (False, 0, 1.0, 0.0)

            async def ensure_pool_quotas(self, *args, **kwargs):
                pass

            def plan_pool_candidates(self, *args, **kwargs):
                return plan

        resp = await handle_pool_request(
            None, {"model": "x", "messages": []}, {}, [(prov, "m", 1.0)], route, FakeSched()
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("no available targets", json.loads(resp.body)["error"]["message"])


class ConfigUiEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = _write_config(self.dir.name)
        self.app = create_app(load_config(self.path), config_path=self.path)
        self.app.state.admin_tokens.add("test-token")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver",
            headers={"authorization": "Bearer test-token"},
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.dir.cleanup()

    def _draft(self, scope: str):
        return db.get_draft(self.path, "default", scope)

    def _edited_sections(self):
        return (
            {
                "p1": {
                    "base_url": "https://p1.example/anthropic",
                    "api_keys": ["k1"],
                    "available_models": ["m1", "m2"],
                },
                "p2": {
                    "base_url": "https://p2.example/anthropic",
                    "api_keys": ["k2"],
                    "available_models": ["m3"],
                },
                "p3": {
                    "base_url": "https://p3.example",
                    "api_keys": ["k3"],
                    "available_models": ["m9"],
                },
            },
            [
                {
                    "pattern": "^claude-sonnet",
                    "targets": [
                        {"provider": "p1", "model": "m1"},
                        {"provider": "p2", "model": "m3", "disabled": True},
                    ],
                    "strategy": "failover",
                },
                {
                    "pattern": ".*",
                    "targets": [
                        {"provider": "p3", "model": "m9"},
                        {"provider": "p1", "model": "m1", "disabled": True},
                    ],
                    "strategy": "round_robin",
                },
            ],
        )

    async def test_page_served(self):
        resp = await self.client.get("/config")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/config/api/apply", resp.text)
        self.assertIn('id="app-dialog"', resp.text)
        self.assertNotIn("alert(", resp.text)
        self.assertNotIn("confirm(", resp.text)

    async def test_draft_save_leaves_live_config_untouched(self):
        before = read_raw_config(self.path)
        providers, routes = self._edited_sections()
        saved = await self.client.post(
            "/config/api/draft", json={"providers": providers, "routes": routes}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(read_raw_config(self.path), before)
        self.assertEqual(self._draft("providers"), providers)
        self.assertEqual(self._draft("routes"), routes)

        load = await self.client.get("/config/api/load")
        payload = load.json()
        self.assertTrue(payload["has_draft"])
        self.assertEqual(payload["drafts"], {"providers": True, "routes": True})
        self.assertIn("p3", payload["config"]["providers"])
        self.assertEqual(payload["config"]["routes"][1]["strategy"], "round_robin")

    async def test_apply_writes_config_backup_and_clears_draft(self):
        providers, routes = self._edited_sections()
        resp = await self.client.post(
            "/config/api/apply", json={"providers": providers, "routes": routes}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"])
        self.assertTrue(
            os.path.exists(os.path.join(self.dir.name, resp.json()["backup"]))
        )
        self.assertIsNone(self._draft("providers"))
        self.assertIsNone(self._draft("routes"))

        cfg = load_config(self.path)
        self.assertIn("p3", cfg.providers)
        self.assertEqual(cfg.routes[1].strategy, "round_robin")
        self.assertTrue(cfg.routes[1].targets[1].disabled)
        self.assertFalse((await self.client.get("/config/api/load")).json()["has_draft"])

    async def test_scoped_save_and_apply_are_independent(self):
        providers, routes = self._edited_sections()
        saved = await self.client.post("/config/api/draft", json={"routes": routes})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIsNone(self._draft("providers"))
        self.assertEqual(self._draft("routes"), routes)

        applied = await self.client.post(
            "/config/api/apply", json={"scope": "providers", "providers": providers}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertIsNone(self._draft("providers"))
        self.assertEqual(self._draft("routes"), routes)
        self.assertIn("p3", load_config(self.path).providers)
        self.assertEqual(load_config(self.path).routes[1].pattern.pattern, ".*")

        applied = await self.client.post(
            "/config/api/apply", json={"scope": "routes", "routes": routes}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertIsNone(self._draft("providers"))
        self.assertIsNone(self._draft("routes"))
        cfg = load_config(self.path)
        self.assertIn("p3", cfg.providers)
        self.assertEqual(cfg.routes[1].strategy, "round_robin")

    async def test_apply_rejects_invalid_config_and_keeps_draft(self):
        before = read_raw_config(self.path)
        providers, routes = self._edited_sections()
        routes.append({"pattern": "^broken", "provider": "nope"})
        resp = await self.client.post(
            "/config/api/apply", json={"providers": providers, "routes": routes}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()["ok"])
        self.assertEqual(read_raw_config(self.path), before)
        self.assertEqual(self._draft("providers"), providers)
        self.assertEqual(self._draft("routes"), routes)

    async def test_discard_removes_draft(self):
        providers, routes = self._edited_sections()
        await self.client.post(
            "/config/api/draft", json={"providers": providers, "routes": routes}
        )
        resp = await self.client.post("/config/api/discard", json={"scope": "providers"})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self._draft("providers"))
        assert self._draft("routes") is not None
        cfg = (await self.client.get("/config/api/load")).json()["config"]
        self.assertNotIn("p3", cfg["providers"])
        self.assertEqual(cfg["routes"][1]["strategy"], "round_robin")

        resp = await self.client.post("/config/api/discard", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self._draft("providers"))
        self.assertIsNone(self._draft("routes"))
        self.assertNotIn("p3", (await self.client.get("/config/api/load")).json()["config"]["providers"])
        self.assertEqual(
            (await self.client.get("/config/api/load")).json()["config"]["routes"][1].get("strategy", "auto"),
            "auto",
        )

    async def test_ui_preferences_persist(self):
        initial = await self.client.get("/config/api/load")
        self.assertEqual(initial.json()["ui"], {})

        resp = await self.client.post("/config/api/ui", json={"palette_width": 420})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(db.get_pref(self.path, "default", "ui")["palette_width"], 420)
        loaded = await self.client.get("/config/api/load")
        self.assertEqual(loaded.json()["ui"]["palette_width"], 420)

        bad = await self.client.post("/config/api/ui", json={"palette_width": 50})
        self.assertEqual(bad.status_code, 400)
        loaded = await self.client.get("/config/api/load")
        self.assertEqual(loaded.json()["ui"]["palette_width"], 420)

        resp = await self.client.post("/config/api/ui", json={
            "route_bg": {"color": "#ABCDEF", "opacity": 30},
            "model_bg": {"color": "#facc15", "opacity": 45},
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        ui = (await self.client.get("/config/api/load")).json()["ui"]
        self.assertEqual(ui["route_bg"], {"color": "#abcdef", "opacity": 30})
        self.assertEqual(ui["model_bg"], {"color": "#facc15", "opacity": 45})

        for bad_bg in (
            {"route_bg": {"color": "red", "opacity": 30}},
            {"model_bg": {"color": "#facc15", "opacity": 150}},
            {"model_bg": {"color": "#facc15", "opacity": True}},
        ):
            bad = await self.client.post("/config/api/ui", json=bad_bg)
            self.assertEqual(bad.status_code, 400)
        ui = (await self.client.get("/config/api/load")).json()["ui"]
        self.assertEqual(ui["model_bg"], {"color": "#facc15", "opacity": 45})

        resp = await self.client.post("/config/api/ui", json={"canvas": {
            "routes": [{"pattern": "^a$", "x": 40, "y": 80}],
            "models": [{"route": "^a$", "provider": "p1", "model": "m1", "x": 360, "y": 80}],
        }})
        self.assertEqual(resp.status_code, 200, resp.text)
        ui = (await self.client.get("/config/api/load")).json()["ui"]
        self.assertEqual(ui["canvas"]["routes"][0], {"pattern": "^a$", "x": 40, "y": 80})
        for bad_canvas in (
            {"routes": "nope", "models": []},
            {"routes": [{"pattern": "^a$", "x": "1", "y": 2}], "models": []},
            {"routes": [], "models": [{"route": "^a$", "provider": "p1", "model": "m1", "x": 1}]},
        ):
            bad = await self.client.post("/config/api/ui", json={"canvas": bad_canvas})
            self.assertEqual(bad.status_code, 400)

    async def test_provider_test_reports_both_client_styles(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if "input" not in body:
                return httpx.Response(400, json={
                    "error": {"code": "MissingParameter", "message": "missing `input`"},
                })
            return httpx.Response(200, json={"id": "r1"})

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.app.state.client = mock_client
        try:
            resp = await self.client.post("/config/api/provider/test", json={
                "base_url": "https://ark.example/api/v3", "api_key": "k",
                "wire": "responses", "model": "doubao-lite", "client": True,
            })
            upstream_only = await self.client.post("/config/api/provider/test", json={
                "base_url": "https://ark.example/api/v3", "api_key": "k",
                "wire": "responses", "model": "doubao-lite",
            })
        finally:
            await mock_client.aclose()
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["client_ok"])
        self.assertFalse(data["client"]["messages"]["ok"])
        self.assertEqual(data["client"]["messages"]["status"], 400)
        self.assertTrue(data["client"]["responses"]["ok"])
        plain = upstream_only.json()
        self.assertTrue(plain["ok"])
        self.assertNotIn("client", plain)
        self.assertNotIn("client_ok", plain)

    async def test_post_requires_json_content_type(self):
        resp = await self.client.post(
            "/config/api/apply", content=b"x",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(resp.status_code, 415)


if __name__ == "__main__":
    unittest.main()
