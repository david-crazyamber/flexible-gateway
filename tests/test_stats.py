import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import httpx
import yaml

from flexgate.config import load_config
from flexgate.proxy import handle_request
from flexgate.router import resolve
from flexgate.server import create_app
from flexgate.stats import StatsStore, load_stats, stats_path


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


def _usage_response(request: httpx.Request) -> httpx.Response:
    if b"fail" in request.content:
        return httpx.Response(500, json={"type": "error"})
    return httpx.Response(
        200,
        json={
            "id": "msg_1",
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 5,
                "cache_creation_input_tokens": 3,
                "output_tokens": 7,
            },
        },
    )


class StatsStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = load_stats(os.path.join(self.dir.name, "config.yaml"))

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def _insert(self, day: str, pattern: str = "^claude-sonnet", model: str = "m1", inp: int = 1, out: int = 2, ts: int = 0):
        self.store._conn.execute(
            "INSERT INTO events (ts, day, pattern, model, input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?)",
            (ts or 1_700_000_000, day, pattern, model, inp, out),
        )
        self.store._conn.commit()

    def test_record_and_snapshot(self):
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        self._insert(today)
        snap = self.store.snapshot()
        entry = snap["^claude-sonnet"]
        self.assertEqual(entry["all"]["requests"], 1)
        self.assertEqual(entry["all"]["input_tokens"], 1)
        self.assertEqual(entry["all"]["output_tokens"], 2)
        self.assertEqual(entry["today"]["requests"], 1)
        self.assertEqual(entry["today"]["models"][0]["model"], "m1")
        self.assertEqual(entry["week"]["requests"], 1)
        self.assertEqual(entry["month"]["requests"], 1)
        self.assertEqual(entry["today"]["days"][0]["day"], today)
        self.assertEqual(len(entry["week"]["days"]), now.isocalendar()[2])
        self.assertEqual(len(entry["month"]["days"]), now.day)

    def test_week_aggregates_iso_monday_to_today(self):
        now = datetime.now(timezone.utc)
        _, _, iso_day = now.isocalendar()
        monday = (now - timedelta(days=iso_day - 1)).strftime("%Y-%m-%d")
        before_week = (now - timedelta(days=iso_day + 6)).strftime("%Y-%m-%d")
        next_sunday = (now + timedelta(days=7 - iso_day)).strftime("%Y-%m-%d")
        self._insert(monday, inp=10, out=0)
        self._insert(next_sunday, inp=20, out=0)
        self._insert(before_week, inp=40, out=0)
        entry = self.store.snapshot()["^claude-sonnet"]
        self.assertEqual(entry["all"]["requests"], 3)
        self.assertEqual(entry["all"]["input_tokens"], 70)
        self.assertEqual(entry["week"]["requests"], 1)
        self.assertEqual(entry["week"]["input_tokens"], 10)

    def test_month_aggregates_calendar_month(self):
        now = datetime.now(timezone.utc)
        month_start = now.strftime("%Y-%m-01")
        prev_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m-%d")
        self._insert(month_start, inp=10, out=0)
        self._insert(prev_month, inp=40, out=0)
        entry = self.store.snapshot()["^claude-sonnet"]
        self.assertEqual(entry["month"]["requests"], 1)
        self.assertEqual(entry["month"]["input_tokens"], 10)
        self.assertEqual(entry["all"]["requests"], 2)

    def test_daily_breakdown_zero_filled(self):
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        self._insert(today, model="m1", inp=5, out=1)
        self._insert(today, model="m2", inp=9, out=2)
        days = self.store.snapshot()["^claude-sonnet"]["today"]["days"]
        self.assertEqual([m["model"] for m in days[0]["models"]], ["m2", "m1"])
        self.assertEqual(days[0]["models"][0]["input_tokens"], 9)
        # zero-filled date without events only appears when model exists in range
        if now.isocalendar()[2] > 1:
            week = self.store.snapshot()["^claude-sonnet"]["week"]["days"]
            self.assertTrue(any(all(m["requests"] == 0 for m in d["models"]) for d in week))

    def test_models_grouped_per_period(self):
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        self._insert(today, model="m1", inp=5, out=1)
        self._insert(today, model="m2", inp=9, out=2)
        self._insert(today, model="m2", inp=1, out=0)
        models = self.store.snapshot()["^claude-sonnet"]["today"]["models"]
        self.assertEqual(models[0]["model"], "m2")
        self.assertEqual(models[0]["requests"], 2)
        self.assertEqual(models[0]["input_tokens"], 10)
        self.assertEqual(models[1]["model"], "m1")

    def test_clear_empties_but_keeps_file(self):
        self._insert(datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self.store.clear()
        self.assertEqual(self.store.snapshot(), {})
        self.assertTrue(os.path.exists(self.store.path))

    def test_profile_isolation(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.store.record("^claude-sonnet", "m1", 1, 2, profile="default")
        self.store.record("^claude-sonnet", "m1", 5, 6, profile="other")
        self.assertEqual(self.store.snapshot("default")["^claude-sonnet"]["all"]["requests"], 1)
        self.assertEqual(self.store.snapshot("other")["^claude-sonnet"]["all"]["requests"], 1)
        self.assertEqual(self.store.snapshot("other")["^claude-sonnet"]["all"]["input_tokens"], 5)
        self.store.clear("other")
        self.assertEqual(self.store.snapshot("other"), {})
        self.assertEqual(self.store.snapshot("default")["^claude-sonnet"]["all"]["requests"], 1)

    def test_old_db_without_profile_column_migrates(self):
        import sqlite3

        self.store.close()
        os.remove(self.store.path)
        conn = sqlite3.connect(self.store.path)
        conn.execute(
            "CREATE TABLE events (ts INTEGER NOT NULL, day TEXT NOT NULL, pattern TEXT NOT NULL, "
            "model TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE INDEX idx_events_pattern_ts ON events(pattern, ts)"
        )
        conn.execute(
            "INSERT INTO events (ts, day, pattern, model, input_tokens, output_tokens) "
            "VALUES (1700000000, '2024-01-01', '^claude-sonnet', 'm1', 7, 8)"
        )
        conn.commit()
        conn.close()
        store = StatsStore(self.store.path)
        try:
            entry = store.snapshot()["^claude-sonnet"]
            self.assertEqual(entry["all"]["requests"], 1)
            self.assertEqual(entry["all"]["input_tokens"], 7)
            store.record("^claude-sonnet", "m1", 1, 1, profile="other")
            self.assertEqual(store.snapshot("other")["^claude-sonnet"]["all"]["requests"], 1)
        finally:
            store.close()

    def test_file_permissions_0600(self):
        mode = stat.S_IMODE(os.stat(self.store.path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_corrupt_db_rebuilt_empty(self):
        self.store.close()
        with open(self.store.path, "wb") as f:
            f.write(b"not a sqlite file at all")
        store = StatsStore(self.store.path)
        try:
            store.record("^x", "m", 1, 1)
            self.assertEqual(store.snapshot()["^x"]["all"]["requests"], 1)
        finally:
            store.close()


class HandleRequestRecordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        config = load_config(_write_config(self.dir.name))
        self.provider, self.override, _, self.route = resolve(config, "claude-sonnet-x")
        self.calls = []

    async def asyncTearDown(self):
        self.dir.cleanup()

    def _record(self, *args):
        self.calls.append(args)

    async def _call(self, body: dict):
        client = httpx.AsyncClient(transport=httpx.MockTransport(_usage_response))
        try:
            return await handle_request(
                client,
                json.dumps(body).encode(),
                body,
                {},
                self.provider,
                self.override,
                self.route,
                record=self._record,
            )
        finally:
            await client.aclose()

    async def test_json_success_records_usage(self):
        resp = await self._call({"model": "claude-sonnet-x", "stream": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.calls), 1)
        pattern, model, inp, out = self.calls[0]
        self.assertEqual(pattern, "^claude-sonnet")
        self.assertEqual(model, "m1")
        self.assertEqual(inp, 10 + 5 + 3)
        self.assertEqual(out, 7)

    async def test_upstream_error_not_recorded(self):
        resp = await self._call({"model": "claude-sonnet-x", "stream": False, "extra": "fail"})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(self.calls, [])

    async def test_stream_records_without_scheduler(self):
        sse = (
            'event: message_start\n'
            'data: {"type":"message_start","message":{"usage":{"input_tokens":4,'
            '"cache_read_input_tokens":1,"output_tokens":2}}}\n\n'
            'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        ).encode()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, content=sse, headers={"content-type": "text/event-stream"}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            body = {"model": "claude-sonnet-x", "stream": True, "max_tokens": 1}
            resp = await handle_request(
                client, json.dumps(body).encode(), body, {},
                self.provider, self.override, self.route, record=self._record,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(self.calls, [])
            async for _ in resp.body_iterator:
                pass
        finally:
            await client.aclose()
        self.assertEqual(len(self.calls), 1)
        pattern, model, inp, out = self.calls[0]
        self.assertEqual(pattern, "^claude-sonnet")
        self.assertEqual(inp, 5)
        self.assertEqual(out, 2)


class StatsEndpointTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_snapshot_empty_then_populated(self):
        resp = await self.client.get("/config/api/stats")
        self.assertEqual(resp.status_code, 200)
        routes = resp.json()["routes"]
        # configured route is listed even with zero recorded events
        entry = routes["^claude-sonnet"]
        self.assertEqual(entry["today"]["requests"], 0)
        self.assertEqual(len(entry["today"]["days"]), 1)
        self.app.state.stats.record("^claude-sonnet", "m1", 3, 4)
        resp = await self.client.get("/config/api/stats")
        entry = resp.json()["routes"]["^claude-sonnet"]
        self.assertEqual(entry["all"]["requests"], 1)
        self.assertEqual(entry["all"]["input_tokens"], 3)
        self.assertEqual(entry["all"]["output_tokens"], 4)
        self.assertEqual(entry["today"]["days"][0]["models"][0]["model"], "m1")
        self.assertEqual(entry["today"]["days"][0]["models"][0]["output_tokens"], 4)

    async def test_clear_requires_json_and_zeroes(self):
        self.app.state.stats.record("^claude-sonnet", "m1", 3, 4)
        resp = await self.client.post("/config/api/stats/clear", content=b"{}")
        self.assertEqual(resp.status_code, 415)
        resp = await self.client.post("/config/api/stats/clear", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["ok"], True)
        resp = await self.client.get("/config/api/stats")
        routes = resp.json()["routes"]
        self.assertEqual(routes["^claude-sonnet"]["all"]["requests"], 0)
        self.assertEqual(routes["^claude-sonnet"]["today"]["requests"], 0)

    async def test_page_mentions_stats(self):
        resp = await self.client.get("/config")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("清空统计", resp.text)
        self.assertIn("/config/api/stats", resp.text)
        self.assertIn('id="stats-dialog"', resp.text)
        self.assertIn('id="global-stats"', resp.text)

    async def test_snapshot_scoped_to_current_profile(self):
        self.app.state.stats.record("^claude-sonnet", "m1", 3, 4)
        self.app.state.stats.record("^claude-sonnet", "m1", 9, 9, profile="other")
        resp = await self.client.get("/config/api/stats")
        entry = resp.json()["routes"]["^claude-sonnet"]
        self.assertEqual(entry["all"]["requests"], 1)
        self.assertEqual(entry["all"]["input_tokens"], 3)
        self.app.state.profile = "other"
        try:
            resp = await self.client.get("/config/api/stats")
            entry = resp.json()["routes"]["^claude-sonnet"]
            self.assertEqual(entry["all"]["requests"], 1)
            self.assertEqual(entry["all"]["input_tokens"], 9)
        finally:
            self.app.state.profile = "default"

    async def test_clear_scoped_to_current_profile(self):
        self.app.state.stats.record("^claude-sonnet", "m1", 3, 4)
        self.app.state.stats.record("^claude-sonnet", "m1", 9, 9, profile="other")
        resp = await self.client.post("/config/api/stats/clear", json={})
        self.assertEqual(resp.status_code, 200)
        snap = self.app.state.stats.snapshot("other")
        self.assertEqual(snap["^claude-sonnet"]["all"]["requests"], 1)


class StatsPathTests(unittest.TestCase):
    def test_stats_path_next_to_config(self):
        self.assertTrue(stats_path("/tmp/x/config.yaml").endswith("config.stats.db"))
