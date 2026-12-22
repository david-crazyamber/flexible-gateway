import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import yaml

from flexgate import db
from flexgate.config import load_config, save_config
from flexgate.stats import StatsStore


def _write_legacy(directory: str, key: str = "sk-legacy-secret") -> str:
    path = os.path.join(directory, "config.yaml")
    data = {
        "config_version": 11,
        "providers": {
            "p1": {
                "base_url": "https://p1.example/anthropic",
                "api_keys": [key],
                "available_models": ["m1"],
            },
        },
        "routes": [{"pattern": ".*", "provider": "p1", "model": "m1"}],
    }
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False)
    return path


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = _write_legacy(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_legacy_yaml_imported_and_encrypted(self):
        backup = self.base + ".backup-20260101-000000"
        with open(backup, "w") as f:
            f.write("plaintext backup")
        cfg = load_config(self.base)
        self.assertEqual(cfg.providers["p1"].api_key, "sk-legacy-secret")
        self.assertTrue(os.path.exists(db.db_path(self.base)))
        self.assertFalse(os.path.exists(self.base))
        self.assertFalse(os.path.exists(backup))
        with open(db.db_path(self.base), "rb") as f:
            self.assertNotIn(b"sk-legacy-secret", f.read())
        cfg.providers["p1"].api_key = "sk-new-secret"
        save_config(cfg, self.base)
        with open(db.db_path(self.base), "rb") as f:
            self.assertNotIn(b"sk-new-secret", f.read())
        # stale YAML is ignored once the DB row exists
        with open(self.base, "w") as f:
            yaml.safe_dump({"providers": {}, "routes": []}, f)
        self.assertEqual(load_config(self.base).providers["p1"].api_key, "sk-new-secret")

    def test_wrong_master_key_rejected(self):
        load_config(self.base)
        with mock.patch.dict(os.environ, {"FLEXGATE_MASTER_KEY": "11" * 32}):
            with self.assertRaises(ValueError):
                db.load_raw(self.base)

    def test_legacy_stats_events_migrated(self):
        legacy = os.path.join(self.dir.name, "config.stats.db")
        conn = sqlite3.connect(legacy)
        conn.execute(
            "CREATE TABLE events (ts INTEGER NOT NULL, day TEXT NOT NULL, "
            "profile TEXT NOT NULL DEFAULT 'default', client_key TEXT NOT NULL DEFAULT '', "
            "pattern TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO events VALUES (1700000000, '2024-01-01', 'work', 'alice', "
            "'^claude-sonnet', 'm1', 7, 8)"
        )
        conn.commit()
        conn.close()
        store = StatsStore(db.db_path(self.base))
        try:
            entry = store.snapshot("work")["^claude-sonnet"]
            self.assertEqual(entry["all"]["requests"], 1)
            self.assertEqual(entry["all"]["input_tokens"], 7)
            self.assertEqual(store.key_totals("work")["all"][0]["key"], "alice")
        finally:
            store.close()
        self.assertFalse(os.path.exists(legacy))


if __name__ == "__main__":
    unittest.main()
